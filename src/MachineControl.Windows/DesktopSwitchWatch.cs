using System.Runtime.InteropServices;
using Forms = System.Windows.Forms;

namespace MachineControl.Windows;

/// Windows reports each input-desktop switch (UAC, lock) on an owned thread
/// that otherwise sleeps.
internal sealed class DesktopSwitchWatch : IDisposable
{
    private readonly Thread _thread;
    private readonly ManualResetEventSlim _started = new();
    private readonly DesktopLoopLatch _loop = new();
    private volatile bool _watching;
    /// False means that switches must be polled for.
    internal bool Watching => _watching;

    internal DesktopSwitchWatch(Action switched)
    {
        _thread = new Thread(() =>
        {
            var hook = IntPtr.Zero;
            Callback callback = (_, _, _, _, _, _, _) => switched();
            try
            {
                using var dispatcher = new Forms.Control();
                dispatcher.CreateControl();
                _ = dispatcher.Handle;
                if (!_loop.Open(action => dispatcher.BeginInvoke(action))) return;
                // EVENT_SYSTEM_DESKTOPSWITCH, delivered to this thread's queue.
                hook = SetWinEventHook(0x20, 0x20, IntPtr.Zero, callback, 0, 0, 0);
                _watching = hook != IntPtr.Zero;
                _started.Set();
                if (_watching) Forms.Application.Run();
            }
            finally
            {
                _watching = false;
                _loop.Ended();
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
        _loop.Close(Forms.Application.ExitThread);
        _thread.Join(TimeSpan.FromSeconds(3));
    }

    private delegate void Callback(IntPtr hook, uint type, IntPtr window, int item, int child, uint thread, uint at);
    [DllImport("user32.dll")]
    private static extern IntPtr SetWinEventHook(uint first, uint last, IntPtr module, Callback callback, uint process, uint thread, uint flags);
    [DllImport("user32.dll")]
    private static extern bool UnhookWinEvent(IntPtr hook);
}
