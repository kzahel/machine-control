using System.Runtime.InteropServices;
using Forms = System.Windows.Forms;

namespace MachineControl.Windows;

/// Windows reports each input-desktop switch (UAC, lock) on an owned thread
/// that otherwise sleeps. The callback receives the switch's own tick count.
internal sealed class DesktopSwitchWatch : IDisposable
{
    private readonly Thread _thread;
    private readonly ManualResetEventSlim _started = new();
    private Forms.Control? _dispatcher;
    private volatile bool _watching;
    /// False means that switches must be polled for.
    internal bool Watching => _watching;

    internal DesktopSwitchWatch(Action<uint> switched)
    {
        _thread = new Thread(() =>
        {
            var hook = IntPtr.Zero;
            Callback callback = (_, _, _, _, _, _, at) => switched(at);
            try
            {
                using var dispatcher = new Forms.Control();
                dispatcher.CreateControl();
                _ = dispatcher.Handle;
                _dispatcher = dispatcher;
                // EVENT_SYSTEM_DESKTOPSWITCH, delivered to this thread's queue.
                hook = SetWinEventHook(0x20, 0x20, IntPtr.Zero, callback, 0, 0, 0);
                _watching = hook != IntPtr.Zero;
                _started.Set();
                if (_watching) Forms.Application.Run();
            }
            finally
            {
                _watching = false;
                if (hook != IntPtr.Zero) UnhookWinEvent(hook);
                GC.KeepAlive(callback);
                _started.Set();
            }
        })
        { IsBackground = true, Name = "MachineControlDesktopSwitch" };
        _thread.SetApartmentState(ApartmentState.STA);
        _thread.Start();
        _started.Wait(TimeSpan.FromSeconds(3));
    }

    public void Dispose()
    {
        try { _dispatcher?.BeginInvoke(Forms.Application.ExitThread); }
        catch (InvalidOperationException) { }
        _thread.Join(TimeSpan.FromSeconds(3));
    }

    private delegate void Callback(IntPtr hook, uint type, IntPtr window, int item, int child, uint thread, uint at);
    [DllImport("user32.dll")]
    private static extern IntPtr SetWinEventHook(uint first, uint last, IntPtr module, Callback callback, uint process, uint thread, uint flags);
    [DllImport("user32.dll")]
    private static extern bool UnhookWinEvent(IntPtr hook);
}
