using System.Runtime.InteropServices;
using System.Windows.Forms;

namespace MachineControl.Windows;

internal sealed class DesktopStopShortcut : IDisposable
{
    private readonly Thread _thread;
    private readonly TaskCompletionSource<bool> _ready = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private StopWindow? _window;
    internal bool Available => _ready.Task.IsCompletedSuccessfully && _ready.Task.Result;
    internal long WindowHandle => _window?.Handle.ToInt64() ?? 0;
    /// Asks Windows to report lock, unlock and console switches to this window.
    /// It can refuse during early startup, so an idle check tries again.
    internal void WatchSession() => _window?.WatchSession();
    internal DesktopStopShortcut(DesktopGrants broker)
    {
        _thread = new Thread(() =>
        {
            using var window = new StopWindow(broker);
            _window = window;
            _ready.TrySetResult(window.Registered);
            Application.Run();
        })
        { IsBackground = true, Name = "MachineControlEmergencyStop" };
        _thread.SetApartmentState(ApartmentState.STA);
        _thread.Start();
        _ready.Task.Wait(TimeSpan.FromSeconds(5));
    }
    public void Dispose()
    {
        if (_window is { } window) PostMessage(window.Handle, 0x0010, IntPtr.Zero, IntPtr.Zero);
        _thread.Join(TimeSpan.FromSeconds(5));
    }
    private sealed class StopWindow : NativeWindow, IDisposable
    {
        private readonly DesktopGrants _broker;
        internal bool Registered { get; }
        private readonly object _watching = new();
        private bool _watched, _closed;
        internal StopWindow(DesktopGrants broker)
        {
            _broker = broker;
            CreateHandle(new CreateParams { Caption = "Machine Control Stop", Parent = new IntPtr(-3) });
            // Ctrl+Alt+Shift+Period, repeat suppressed. This native thread
            // remains responsive independently of the WebView/operator IPC.
            Registered = RegisterHotKey(Handle, 1, 0x4000 | 1 | 2 | 4, 0xBE);
            WatchSession();
        }
        internal void WatchSession()
        {
            // 0 is NOTIFY_FOR_THIS_SESSION.
            lock (_watching) if (!_watched && !_closed) _watched = WTSRegisterSessionNotification(Handle, 0);
        }
        protected override void WndProc(ref Message message)
        {
            if (message.Msg is 0x0312 or 0x8001) _broker.Stop("stopped_by_person");
            // WM_WTSSESSION_CHANGE. The state may settle just after this, so
            // check fast for a while rather than once.
            if (message.Msg == 0x02B1) _broker.Pace.KeepFast();
            if (message.Msg == 0x0010) Application.ExitThread();
            base.WndProc(ref message);
        }
        public void Dispose()
        {
            lock (_watching) { _closed = true; if (_watched) WTSUnRegisterSessionNotification(Handle); }
            if (Registered) UnregisterHotKey(Handle, 1);
            DestroyHandle();
        }
    }
    [DllImport("user32.dll")]
    private static extern bool RegisterHotKey(IntPtr hwnd, int id, uint modifiers, uint key);
    [DllImport("user32.dll")]
    private static extern bool UnregisterHotKey(IntPtr hwnd, int id);
    [DllImport("wtsapi32.dll")]
    private static extern bool WTSRegisterSessionNotification(IntPtr hwnd, uint flags);
    [DllImport("wtsapi32.dll")]
    private static extern bool WTSUnRegisterSessionNotification(IntPtr hwnd);
    [DllImport("user32.dll")]
    private static extern bool PostMessage(IntPtr hwnd, uint message, IntPtr wParam, IntPtr lParam);
}
