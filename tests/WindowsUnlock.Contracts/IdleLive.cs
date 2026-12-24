using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using MachineControl.Windows;

/// Idle behavior against real Windows events: input hooks, desktop switches and
/// session notifications. Run it in a dedicated appliance's signed-in session.
/// It ends by locking that session.
internal static class IdleLive
{
    internal static async Task RunAsync()
    {
        void Check(bool value, string name)
        {
            if (!value) throw new Exception(name);
            Console.WriteLine(name);
        }
        RuntimeProfile.ConfigureUser("idle-conformance");
        using var stop = new CancellationTokenSource(TimeSpan.FromMinutes(3));
        var grants = new DesktopGrants();
        using var relay = new BrowserRelay(grants);
        DesktopSafety.RefreshAvailability(grants);
        using var monitor = new DesktopActivityMonitor(grants);
        using var presentation = new DesktopNativePresentation(grants);
        using var shortcut = new DesktopStopShortcut(grants);
        grants.ObserveConsole = () => DesktopSafety.RefreshAvailability(grants);
        var checks = 0;
        var policySeen = false;
        var published = new DesktopMonitor(grants.Pace, () => new JsonObject(), error => Console.WriteLine(error));
        var loop = Task.Run(() => published.RunAsync(() => (policySeen |= relay.PolicyAvailable) == relay.PolicyAvailable, () =>
        {
            Interlocked.Increment(ref checks);
            if (!grants.Pace.Polling) shortcut.WatchSession();
            DesktopSafety.RefreshAvailability(grants);
            grants.Refresh();
            relay.SynchronizeSafety();
        }, () => grants.Admission.HasRequests, stop.Token));
        var switched = 0;
        using var switches = new DesktopSwitchWatch(() => Interlocked.Increment(ref switched));

        async Task<double> Until(Func<bool> condition, double seconds, string what)
        {
            var clock = Stopwatch.StartNew();
            while (!condition())
            {
                if (clock.Elapsed.TotalSeconds > seconds) throw new TimeoutException(what);
                await Task.Delay(10);
            }
            return clock.Elapsed.TotalMilliseconds;
        }
        async Task<(double Cpu, int Checks)> Measure(double seconds)
        {
            using var self = Process.GetCurrentProcess();
            var before = self.TotalProcessorTime;
            var count = Volatile.Read(ref checks);
            await Task.Delay(TimeSpan.FromSeconds(seconds));
            self.Refresh();
            return ((self.TotalProcessorTime - before).TotalSeconds / seconds * 100, Volatile.Read(ref checks) - count);
        }

        var started = await Until(() => Volatile.Read(ref checks) >= 3, 30, "The checks never started");
        Console.WriteLine($"Policy process and first checks ready after {started:F0} ms");
        grants.Enter();
        var busy = await Measure(4);
        Check(monitor.Healthy && busy.Checks >= 10, $"In use: hooks healthy, {busy.Checks} checks in 4 s, {busy.Cpu:F2}% of one core");
        var keys = monitor.InjectedKeyboard;
        var moves = monitor.InjectedMouse;
        Press(); Move(); await Task.Delay(300);
        Check(monitor.InjectedKeyboard > keys, "In use: the keyboard hook sees input");
        Check(monitor.InjectedMouse > moves, "In use: the mouse hook sees input");
        await Until(() => monitor.Sleeping, 13, "The hooks never stopped");
        await Task.Delay(500);
        keys = monitor.InjectedKeyboard; moves = monitor.InjectedMouse;
        Press(); Move(); await Task.Delay(300);
        Check(monitor.InjectedKeyboard == keys, "Idle: Windows no longer calls the keyboard hook");
        Check(monitor.InjectedMouse == moves, "Idle: Windows no longer calls the mouse hook");
        var idle = await Measure(9);
        Check(idle.Checks <= 1 && !grants.Pace.Polling, $"Idle: {idle.Checks} checks in 9 s, {idle.Cpu:F2}% of one core");
        var state = await published.ReadAsync(false, stop.Token);
        Check(state["stateAgeMs"]!.GetValue<long>() <= 3000 && !grants.Pace.Polling, $"Idle: state age {state["stateAgeMs"]} ms, and reading it is not a use");

        grants.ConfigureSurface("desktop", "automatic", 0, "until_stopped");
        var clock = Stopwatch.StartNew();
        grants.Enter();
        var entered = clock.Elapsed.TotalMilliseconds;
        Check(monitor.Healthy, $"A request from idle has healthy hooks after {entered:F0} ms");
        Press(); Move(); await Task.Delay(200);
        Check(monitor.InjectedKeyboard > keys && monitor.InjectedMouse > moves, "In use: both hooks see input again");
        var offer = JsonSerializer.SerializeToElement(grants.Admission.Submit("fixture", "idle", ["desktop"], 60, 30, "Idle acceptance"), Contract.Json);
        var opening = offer.GetProperty("state").GetString();
        Check(opening == "announcing", "A request from idle opens with its notice, not refused or held back: " + opening);
        Check(grants.Admission.HasRequests, "An unfinished request counts as use");
        grants.Admission.Cancel("fixture", offer.GetProperty("intentId").GetString()!);
        await Until(() => !grants.Admission.HasRequests, 3, "The cancelled request still counts as use");
        await Until(() => monitor.Sleeping, 13, "The hooks never stopped after the request");
        Console.WriteLine("The hooks stop again after the request ends");

        Check(switches.Watching, "Windows accepts the desktop switch watch");
        var original = OpenInputDesktop(0, false, 0x0100);
        var other = CreateDesktop("mc-idle-live", IntPtr.Zero, IntPtr.Zero, 0, 0x10000000, IntPtr.Zero);
        try
        {
            Check(SwitchDesktop(other), "Switched to another desktop");
            var reported = await Until(() => Volatile.Read(ref switched) != 0, 2, "No desktop switch event");
            Console.WriteLine($"Desktop switch reported within {reported:F0} ms");
        }
        finally { SwitchDesktop(original); CloseDesktop(other); CloseDesktop(original); }

        await Until(() => !grants.Pace.Polling, 13, "Not idle before the lock");
        await Task.Delay(300);
        Volatile.Write(ref switched, 0);
        Check(LockWorkStation(), "Lock requested");
        var locked = await Until(() => SessionStateInspector.IsLocked((uint)RuntimeProfile.SessionId) == true, 10, "The session did not lock");
        var woke = await Until(() => grants.Pace.Polling, 2, "The lock did not wake the idle resident");
        await Until(() => Volatile.Read(ref switched) != 0, 3, "The lock's desktop switch was not reported");
        Console.WriteLine($"Locked after {locked:F0} ms; the idle resident woke {woke:F0} ms later");
        await Until(() => monitor.Sleeping, 14, "Not idle again after the lock");
        Console.WriteLine("Idle again while locked");
        stop.Cancel();
        try { await loop; } catch (OperationCanceledException) { }
        Console.WriteLine("Windows idle live checks passed");
    }

    /// F24, which nothing in a stock session handles.
    private static void Press() { keybd_event(0x87, 0, 0, UIntPtr.Zero); keybd_event(0x87, 0, 2, UIntPtr.Zero); }
    [DllImport("user32.dll")] private static extern void keybd_event(byte key, byte scan, uint flags, UIntPtr extra);
    /// One step away and back.
    private static void Move() { mouse_event(1, 1, 1, 0, UIntPtr.Zero); mouse_event(1, -1, -1, 0, UIntPtr.Zero); }
    [DllImport("user32.dll")] private static extern void mouse_event(uint flags, int x, int y, int data, UIntPtr extra);
    [DllImport("user32.dll", SetLastError = true)] private static extern bool LockWorkStation();
    [DllImport("user32.dll", SetLastError = true)] private static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateDesktop(string name, IntPtr device, IntPtr mode, uint flags, uint access, IntPtr security);
    [DllImport("user32.dll", SetLastError = true)] private static extern bool SwitchDesktop(IntPtr desktop);
    [DllImport("user32.dll")] private static extern bool CloseDesktop(IntPtr desktop);
}
