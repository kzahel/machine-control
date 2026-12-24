using System.Diagnostics;
using System.Runtime.InteropServices;
using Forms = System.Windows.Forms;

namespace MachineControl.Windows;

/// Pass-through Default-desktop input hooks, installed only while the resident
/// is in use: Windows calls them for all input, so idle ones would cost power on
/// every pointer motion. The SYSTEM covered guardian owns suppression and
/// relock. No hook callback waits on admission/provider locks.
internal sealed class DesktopActivityMonitor : IDisposable
{
    private readonly DesktopGrants _grants;
    private readonly Thread _thread;
    private readonly DesktopInputHooks _hooks;
    private IntPtr _keyboard, _mouse;
    private Hook? _keyCallback, _mouseCallback;
    private Forms.Control? _dispatcher;
    private long _physical;
    private long _injectedKeyboard;
    private long _injectedMouse;
    private int _stopping;
    private uint? _idleEvent;
    private long _idleChanged;
    private readonly TaskCompletionSource<bool> _ready = new(TaskCreationOptions.RunContinuationsAsynchronously);

    internal DesktopActivityMonitor(DesktopGrants grants)
    {
        _grants = grants;
        _hooks = new DesktopInputHooks(Install, Remove);
        _thread = new Thread(Run) { IsBackground = true, Name = "Machine Control local activity" };
        _thread.SetApartmentState(ApartmentState.STA);
        _thread.Start();
        _ready.Task.Wait(TimeSpan.FromSeconds(5));
        grants.Admission.RefreshAvailability = Refresh;
        grants.AwaitInput = _hooks.AwaitStart;
        grants.DisplayedInputReady = _hooks.DisplayedReady;
    }

    /// Always runs under the admission lock, so starting and stopping the hooks
    /// is ordered with every admission decision.
    internal void Refresh()
    {
        var activeDesktop = _grants.Admission.HasActiveDesktopSession;
        if (_hooks.Want(_grants.Pace.Polling || activeDesktop)) Post(Step);
        var same = NativeMethods.WTSGetActiveConsoleSessionId() == (uint)RuntimeProfile.SessionId;
        var locked = same ? SessionStateInspector.IsLocked((uint)RuntimeProfile.SessionId) : null;
        var physical = Volatile.Read(ref _physical);
        if (physical != 0) _grants.Activity.ObservePhysical((double)physical / Stopwatch.Frequency);
        // Also while the hooks are off: a quiet locked session is measured from
        // the last change seen here, never from a possibly backdated timestamp.
        _grants.Activity.Tick(Healthy, locked, IdleSeconds(), activeDesktop, _hooks.Resting);
    }

    internal bool Healthy => _hooks.Healthy;
    internal bool Sleeping => _hooks.Sleeping;
    internal long InjectedKeyboard => Volatile.Read(ref _injectedKeyboard);
    internal long InjectedMouse => Volatile.Read(ref _injectedMouse);
    internal object State => new
    {
        supported = true,
        healthy = Healthy,
        sleeping = Sleeping,
        protectedQuietSeconds = DesktopActivityPolicy.QuietSeconds,
        movementInterrupts = false,
        deliberateInput = "key_down_button_down_scroll",
        physicalClassification = "win32_low_level_injection_flags",
        lockedQuiet = "conservative_session_last_input",
        unknownBlocksAdmission = true
    };

    private Action? _step;
    private void Step() => _step?.Invoke();
    private void Post(Action action)
    {
        try { _dispatcher?.BeginInvoke(action); }
        catch (InvalidOperationException) { } // The thread ended; the hooks report unhealthy.
    }

    private bool Install()
    {
        // Install replacements before removing the old hooks. Callbacks only
        // record timestamps and always pass input.
        var keyboard = SetWindowsHookEx(13, _keyCallback!, GetModuleHandle(null), 0);
        var mouse = SetWindowsHookEx(14, _mouseCallback!, GetModuleHandle(null), 0);
        Remove();
        _keyboard = keyboard; _mouse = mouse;
        return keyboard != IntPtr.Zero && mouse != IntPtr.Zero;
    }

    private void Remove()
    {
        if (_keyboard != IntPtr.Zero) UnhookWindowsHookEx(_keyboard);
        if (_mouse != IntPtr.Zero) UnhookWindowsHookEx(_mouse);
        _keyboard = _mouse = IntPtr.Zero;
    }

    private void Run()
    {
        Hook Callback(bool keys) => (code, message, data) =>
        {
            if (code >= 0)
            {
                if (DesktopActivityPolicy.Physical(keys, Marshal.ReadInt32(data, keys ? 8 : 12)))
                {
                    // Ignore motion and releases, including the release after
                    // Start now. Keep the hook callback free of policy locks.
                    var kind = message.ToInt64();
                    if (DesktopActivityPolicy.Deliberate(keys, kind))
                        Interlocked.Exchange(ref _physical, Stopwatch.GetTimestamp());
                }
                else if (keys) Interlocked.Increment(ref _injectedKeyboard);
                else Interlocked.Increment(ref _injectedMouse);
            }
            return CallNextHookEx(IntPtr.Zero, code, message, data);
        };
        _keyCallback = Callback(true); _mouseCallback = Callback(false);
        using var context = new Forms.ApplicationContext();
        using var timer = new Forms.Timer { Interval = 200 };
        try
        {
            using var dispatcher = new Forms.Control();
            dispatcher.CreateControl();
            _ = dispatcher.Handle;
            _step = () =>
            {
                if (Volatile.Read(ref _stopping) != 0) { context.ExitThread(); return; }
                // While in use this repeats, renewing the hooks and proving that
                // this thread still pumps messages. Otherwise the thread sleeps.
                timer.Enabled = _hooks.Step();
            };
            timer.Tick += (_, _) => Step();
            _dispatcher = dispatcher;
            _ready.TrySetResult(true);
            Forms.Application.Run(context);
        }
        catch (Exception) { _ready.TrySetResult(false); }
        finally
        {
            _hooks.Abandon();
            Remove();
        }
    }

    private double? IdleSeconds()
    {
        var info = new LastInput { Size = (uint)Marshal.SizeOf<LastInput>() };
        if (!GetLastInputInfo(ref info)) return null;
        // DWORD wrap is intentional; half-range ambiguity or a future event
        // tick cannot establish quiet. SendInput can supply nonmonotonic ticks.
        var elapsed = unchecked((uint)Environment.TickCount - info.Time);
        if (elapsed > int.MaxValue) return null;
        if (_idleEvent is null) _idleChanged = Stopwatch.GetTimestamp() - (long)(elapsed / 1000.0 * Stopwatch.Frequency);
        else if (_idleEvent != info.Time) _idleChanged = Stopwatch.GetTimestamp();
        _idleEvent = info.Time;
        // A newly observed event may carry a backdated synthetic timestamp.
        // Its arrival still resets the conservative locked-screen quiet timer.
        return Math.Min(elapsed / 1000.0, Stopwatch.GetElapsedTime(_idleChanged).TotalSeconds);
    }

    public void Dispose()
    {
        _grants.Admission.RefreshAvailability = null;
        _grants.AwaitInput = null; _grants.DisplayedInputReady = null;
        Volatile.Write(ref _stopping, 1);
        Post(Step);
        _thread.Join(TimeSpan.FromSeconds(3));
    }
    private delegate IntPtr Hook(int code, IntPtr message, IntPtr data);
    [StructLayout(LayoutKind.Sequential)] private struct LastInput { internal uint Size, Time; }
    [DllImport("user32.dll")] private static extern bool GetLastInputInfo(ref LastInput info);
    [DllImport("user32.dll", SetLastError = true)] private static extern IntPtr SetWindowsHookEx(int type, Hook callback, IntPtr module, uint thread);
    [DllImport("user32.dll")] private static extern bool UnhookWindowsHookEx(IntPtr hook);
    [DllImport("user32.dll")] private static extern IntPtr CallNextHookEx(IntPtr hook, int code, IntPtr message, IntPtr data);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] private static extern IntPtr GetModuleHandle(string? name);
}
