using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Nodes;
using MachineControl.Windows;

/// The resident checks fast only while something uses it, wakes at once, and
/// never admits from an idle observation. Real loops; the clock is supplied.
internal static class DesktopIdleFixtures
{
    /// An idle wait far longer than any assertion here allows.
    private static readonly TimeSpan Long = TimeSpan.FromSeconds(30);
    private static readonly TimeSpan Prompt = TimeSpan.FromSeconds(10);
    private const int PastLinger = 11;

    internal static async Task RunAsync()
    {
        // Independent, so their real waits overlap.
        await Task.WhenAll(Task.Run(PaceAsync), Task.Run(MonitorAsync), Task.Run(StuckMonitorAsync),
            Task.Run(FailedBuildAsync), Task.Run(PolicyExitAsync), Task.Run(Connection), Task.Run(RetryAsync));
        Hooks();
        await AdmissionAsync();
        ProtectedQuiet();
        NoticePace();
        UacEpoch();
        Console.WriteLine("Windows idle polling, wake and admission contracts passed");
    }

    private static DesktopPace Pace(TestTime clock) => new(clock, TimeSpan.FromMilliseconds(5), Long);

    private static async Task PaceAsync()
    {
        var clock = new TestTime(); var pace = Pace(clock); var active = 0;
        pace.BecameActive += () => active++;
        Require(pace.Polling, "Startup counts as use");
        clock.Advance(9); Require(pace.Settle(), "The linger keeps checks fast");
        clock.Advance(1); Require(!pace.Settle() && !pace.Polling, "Ten seconds after the last use the checks slow down");
        pace.Wake(); await pace.WaitAsync(default).WaitAsync(Prompt);
        Require(!pace.Polling && active == 0, "A single check is not a use");
        pace.KeepFast(); pace.KeepFast();
        Require(pace.Polling && active == 1, "Turning active is reported once");
        clock.Advance(PastLinger); pace.KeepFast();
        Require(pace.Settle(), "A use at the end of the fast period is not missed");
        // A use between the loop's decision and its wait must end that wait.
        clock.Advance(PastLinger); await pace.WaitAsync(default); pace.Settle(); pace.KeepFast();
        await pace.WaitAsync(default).WaitAsync(Prompt);
    }

    private static async Task MonitorAsync()
    {
        var clock = new TestTime(); var pace = Pace(clock);
        int checks = 0, builds = 0; var inUse = true; var lastCheckFast = true;
        var monitor = new DesktopMonitor(pace, () => new JsonObject { ["build"] = ++builds }, _ => { }, clock);
        using var stop = new CancellationTokenSource();
        var loop = monitor.RunAsync(() => true, () => { lastCheckFast = pace.Polling; Interlocked.Increment(ref checks); },
            () => Volatile.Read(ref inUse), stop.Token);
        async Task Idle()
        {
            Volatile.Write(ref inUse, false);
            // The loop may still count the use it saw before that.
            await Until(() => { clock.Advance(PastLinger); return !pace.Polling; }, "An unused loop turns idle");
            await Settled(() => Volatile.Read(ref checks), "An idle loop stops checking");
            Require(!lastCheckFast, "The last check already sees the idle state, so in-use observers stop");
        }
        var before = checks;
        clock.Advance(10 * PastLinger);
        await Until(() => checks > before + 5, "Checks stay fast during a task of any length");
        Require(pace.Polling, "An unfinished task counts as use");
        await Idle();

        before = checks; clock.Advance(60);
        var waited = Stopwatch.StartNew();
        var state = await monitor.ReadAsync(false, default);
        Require(waited.Elapsed < Prompt && state["stateAgeMs"]!.GetValue<long>() < 3000, "A healthy idle loop answers a status poll with a current state");
        Require(state["build"]!.GetValue<int>() == builds && checks > before, "The loop itself renewed it, after a check");
        Require(!pace.Polling && !state["polling"]!.GetValue<bool>(), "A status poll is not a use");
        await Settled(() => Volatile.Read(ref checks), "A status poll does not restart fast checks");
        before = builds;
        _ = await monitor.ReadAsync(false, default);
        Require(builds == before, "A current state is not built again");

        before = checks; pace.KeepFast();
        await Until(() => checks > before + 3, "A request or event wakes the loop at once and keeps it fast");
        Require((await monitor.ReadAsync(false, default))["polling"]!.GetValue<bool>(), "The supervisor sees the resident in use");
        await Idle();
        // Work that began without reporting itself is still found by a check.
        Volatile.Write(ref inUse, true); pace.Wake();
        await Until(() => pace.Polling, "An idle check that finds work turns fast");
        await Idle();
        stop.Cancel();
        try { await loop; } catch (OperationCanceledException) { }
    }

    private static async Task StuckMonitorAsync()
    {
        var clock = new TestTime(); var pace = Pace(clock); var stuck = false; var stall = 0;
        using var release = new ManualResetEventSlim();
        var monitor = new DesktopMonitor(pace, () => new JsonObject(), _ => { }, clock);
        using var stop = new CancellationTokenSource();
        var loop = Task.Run(() => monitor.RunAsync(() => true, () =>
        {
            Thread.Sleep(Interlocked.Exchange(ref stall, 0));
            if (Volatile.Read(ref stuck)) release.Wait();
        }, () => false, stop.Token));
        await Until(() => { clock.Advance(PastLinger); return !pace.Polling; }, "Idle before the fault");
        _ = await monitor.ReadAsync(false, default);
        clock.Advance(10);
        Interlocked.Exchange(ref stall, 900);
        var state = await monitor.ReadAsync(false, default);
        Require(state["stateAgeMs"]!.GetValue<long>() < 3000, "A healthy idle loop is not reported old after a brief stall");
        Volatile.Write(ref stuck, true);
        clock.Advance(31);
        var waited = Stopwatch.StartNew();
        state = await monitor.ReadAsync(false, default);
        Require(state["stateAgeMs"]!.GetValue<long>() > 30_000, "A stuck loop keeps its true age, so the supervisor restarts it");
        Require(waited.Elapsed < Prompt, "A status poll waits only briefly for a stuck loop");
        release.Set(); stop.Cancel();
        try { await loop; } catch (OperationCanceledException) { }
    }

    private static async Task FailedBuildAsync()
    {
        var clock = new TestTime(); var pace = Pace(clock); var fail = false; var failures = 0;
        var monitor = new DesktopMonitor(pace, () => Volatile.Read(ref fail) ? throw new IOException() : new JsonObject(),
            _ => Interlocked.Increment(ref failures), clock);
        using var stop = new CancellationTokenSource();
        var loop = monitor.RunAsync(() => true, () => { }, () => false, stop.Token);
        await Until(() => { clock.Advance(PastLinger); return !pace.Polling; }, "Idle before the fault");
        _ = await monitor.ReadAsync(false, default);
        Volatile.Write(ref fail, true); clock.Advance(31);
        Require((await monitor.ReadAsync(false, default))["stateAgeMs"]!.GetValue<long>() > 30_000 && failures > 0, "A failed build never looks current");
        stop.Cancel();
        try { await loop; } catch (OperationCanceledException) { }
    }

    private static async Task PolicyExitAsync()
    {
        var clock = new TestTime(); var pace = Pace(clock); var alive = true;
        var monitor = new DesktopMonitor(pace, () => new JsonObject(), _ => { }, clock);
        var loop = monitor.RunAsync(() => Volatile.Read(ref alive), () => { }, () => false, default);
        await Until(() => { clock.Advance(PastLinger); return !pace.Polling; }, "Idle before the policy exits");
        Volatile.Write(ref alive, false); pace.KeepFast();
        await loop.WaitAsync(Prompt);
    }

    private static void Hooks()
    {
        var clock = new TestTime(); int installs = 0, removals = 0; var works = true;
        var hooks = new DesktopInputHooks(() => { installs++; return works; }, () => removals++, clock);
        Require(!hooks.Step() && installs == 0, "Nothing is installed before use");
        Require(!hooks.Healthy && hooks.Resting && hooks.DisplayedReady(false), "Hooks that are off admit nothing and show no fault");
        Require(hooks.Want(true) && !hooks.Healthy && hooks.Resting, "Starting hooks admit nothing yet");
        Require(hooks.Step() && installs == 1 && hooks.Healthy && !hooks.Resting, "Use installs them");
        clock.Advance(1); hooks.Step(); Require(installs == 2, "They are renewed each second in use");
        clock.Advance(2); Require(!hooks.Healthy, "A thread that stops answering is unhealthy");
        hooks.Step(); Require(hooks.Healthy, "It recovers with the thread");
        Require(hooks.Want(false) && !hooks.Healthy, "Turning idle closes admission before removal");
        Require(!hooks.Step() && removals == 1, "Turning idle removes them and stops the timer");
        for (var i = 0; i < 100; i++) { clock.Advance(10); Require(!hooks.Want(false) && !hooks.Step(), "Idle checks leave the thread asleep"); }
        Require(installs == 3 && removals == 1, "Nothing is installed while idle");
        works = false; hooks.Want(true); hooks.Step();
        Require(!hooks.Healthy && !hooks.Resting && !hooks.DisplayedReady(false), "Hooks that cannot start are a visible fault");
        hooks.Want(false); hooks.Step(); Require(!hooks.DisplayedReady(true), "The fault stays visible while idle");
        works = true; hooks.Want(true); hooks.Step(); Require(hooks.Healthy, "The next use tries again");
        hooks.Want(false); hooks.Step(); hooks.Want(true);
        clock.Advance(1); Require(!hooks.Resting && !hooks.DisplayedReady(false), "A start that hangs becomes a fault");
        hooks.Abandon(); hooks.AwaitStart();
        Require(!hooks.Healthy && !hooks.Resting, "A lost thread is never healthy");
    }

    /// The native monitor's wiring, with supplied facts and hooks.
    private sealed class Resident
    {
        internal readonly TestTime Clock = new();
        internal readonly DesktopGrants Grants;
        internal readonly DesktopInputHooks Hooks;
        internal bool Locked, Installs = true;
        internal double? Idle = 100;
        internal int Observed;
        internal Resident()
        {
            Clock.Advance(1000);
            Grants = TestBrowserProjection.Create(Clock);
            Hooks = new DesktopInputHooks(() => Installs, () => { }, Clock);
            Grants.Admission.RefreshAvailability = () =>
            {
                var active = Grants.Admission.HasActiveDesktopSession;
                if (Hooks.Want(Grants.Pace.Polling || active)) _ = Task.Run(() => { lock (Hooks) Hooks.Step(); }); // One thread owns it.
                Grants.Activity.Tick(Hooks.Healthy, Locked, Idle, active, Hooks.Resting);
            };
            Grants.AwaitInput = Hooks.AwaitStart;
            Grants.DisplayedInputReady = Hooks.DisplayedReady;
            Grants.ObserveConsole = () => { Observed++; Grants.SetReady(!Locked, Locked, "fixture-console"); };
            Grants.Enter();
            Grants.ConfigureSurface("desktop", "automatic", 0, "until_stopped");
        }
        internal async Task GoIdle()
        {
            Clock.Advance(PastLinger);
            Require(!Grants.Pace.Settle(), "Nothing keeps the resident in use");
            Grants.Refresh();
            Require(Hooks.Sleeping, "An idle resident has no input hooks");
            await Until(() => !Hooks.Healthy, "Hooks removed");
        }
        internal JsonObject Shown => JsonSerializer.SerializeToNode(Grants.State(), Contract.Json)!["admission"]!.AsObject();
        internal bool PolicyInput => ((JsonObject)Grants.Admission.Status())["humanInputReady"]!.GetValue<bool>();
        internal Task<JsonObject> Open(string id) => AdmissionChannelFixtures.OpenOnce(Grants, new JsonObject
        {
            ["operation"] = "control.open",
            ["schema"] = AccessAdmission.Schema,
            ["requestId"] = id,
            ["reason"] = "fixture",
            ["durationSeconds"] = 60,
            ["waitSeconds"] = 60,
            ["surfaces"] = new JsonArray("desktop")
        });
    }

    private static async Task AdmissionAsync()
    {
        var resident = new Resident(); var grants = resident.Grants;
        await resident.GoIdle();
        Require(!resident.PolicyInput, "The policy admits nothing without running hooks");
        Require(resident.Shown["humanInputReady"]!.GetValue<bool>() && grants.Admission.Blocks("desktop").Length == 0, "Settings shows no fault while idle");
        // Reaching the policy without `Enter` cannot be admitted.
        var unchecked_ = JsonSerializer.SerializeToNode(grants.Admission.Submit("direct", "direct", ["desktop"], 60, 60, "fixture"), Contract.Json)!;
        Require(unchecked_["state"]!.GetValue<string>() == "paused" && unchecked_["blockingReasons"]!.ToJsonString().Contains("activity_unknown"), "An idle observation admits nothing");
        grants.Admission.Cancel("direct", unchecked_["intentId"]!.GetValue<string>());

        var observed = resident.Observed; var active = 0;
        grants.Pace.BecameActive += () => active++;
        var opened = await resident.Open("ready");
        Require(opened["data"]!["state"]!.GetValue<string>() == "offered", "The first request from idle is offered once its hooks run");
        Require(resident.Observed > observed && active == 1 && grants.Pace.Polling && !resident.Hooks.Sleeping, "It checked the console and made the resident active");

        await resident.GoIdle();
        resident.Locked = true; // Unnoticed by the idle resident.
        opened = await resident.Open("locked");
        Require(opened["errorCode"]?.GetValue<string>() == "prepared_console_required" && grants.ConsoleLocked, "A lock while idle is seen before the next request is served");
        resident.Locked = false;

        await resident.GoIdle();
        resident.Installs = false;
        opened = await resident.Open("broken");
        Require(opened["data"]!["state"]!.GetValue<string>() == "paused" && opened["data"]!["blockingReasons"]!.ToJsonString().Contains("activity_unknown"), "Hooks that cannot start keep admission closed");
        Require(!resident.Shown["humanInputReady"]!.GetValue<bool>(), "That fault is shown");
        resident.Installs = true;

        await resident.GoIdle();
        var started = Stopwatch.StartNew(); var stops = grants.Stops;
        grants.Stop("stopped_by_person");
        Require(started.Elapsed < Prompt && grants.Stops == stops + 1 && grants.Pace.Polling, "Stop wakes an idle resident so that it is shown");
        grants.Admission.RefreshAvailability = null;

        var changes = 0; var seen = TestBrowserProjection.Create(); seen.SetReady(true);
        seen.ConfigureSurface("desktop", "automatic", 300, "timed");
        seen.Admission.RequestsChanged += () => changes++;
        for (var i = 0; i < 5; i++) seen.Refresh();
        _ = seen.State(); Require(changes == 0 && !seen.Admission.HasRequests, "Nothing wakes the notice while no task exists");
        var task = JsonSerializer.SerializeToNode(seen.Admission.Submit("a", "a", ["desktop"], 60, 60, "fixture"), Contract.Json)!;
        Require(changes == 1, "A new task wakes the notice at once");
        _ = seen.State(); _ = seen.State(); Require(changes == 1 && seen.Admission.HasRequests, "An unchanged task does not wake it again");
        seen.Admission.Cancel("a", task["intentId"]!.GetValue<string>()); _ = seen.State();
        Require(changes > 1 && !seen.Admission.HasRequests, "An ended task wakes it and no longer counts as use");
    }

    private static void Connection()
    {
        var clock = new TestTime(); var grants = TestBrowserProjection.Create(clock);
        grants.ObserveConsole = () => grants.SetReady(true, false, "fixture-console");
        grants.Enter(); grants.ConfigureSurface("desktop", "automatic", 0, "until_stopped");
        var task = JsonSerializer.SerializeToNode(grants.Admission.Submit("kept", "kept", ["desktop"], 60, 60, "fixture"), Contract.Json)!;
        grants.Refresh(); _ = grants.State();
        Require(grants.Admission.HasRequests, "An unfinished task is in use");
        grants.Admission.Cancel("kept", task["intentId"]!.GetValue<string>()); _ = grants.State();
        clock.Advance(PastLinger);
        Require(!grants.Admission.HasRequests && !grants.Pace.Settle(), "An owner left connected after its task does not keep checks fast");
    }

    private static void ProtectedQuiet()
    {
        var clock = new TestTime(); clock.Advance(1000);
        var grants = TestBrowserProjection.Create(clock); grants.SetReady(true);
        var policy = grants.Activity;
        bool Block(string reason) => grants.Admission.Blocks("desktop").Contains(reason);
        policy.Tick(true, false, 100);
        policy.CoveredTakeover();
        policy.Tick(true, true, 0);
        clock.Advance(31); policy.Tick(false, true, 5, resting: true);
        Require(Block("physical_takeover"), "Recent session input keeps a takeover while the hooks are off");
        clock.Advance(10); policy.Tick(false, null, 40, resting: true);
        Require(Block("physical_takeover"), "An unknown lock state never clears a takeover");
        policy.Tick(false, true, 40);
        Require(Block("physical_takeover"), "Failed hooks never clear a takeover");
        policy.Tick(false, true, 40, resting: true);
        Require(!Block("physical_takeover") && !Block("activity_unknown"), "A quiet locked session clears it without waking the hooks");
        policy.CoveredTakeover(); policy.Tick(true, true, 0); policy.Tick(false, false, 40, resting: true);
        Require(Block("local_use_episode"), "Unlocking after a takeover is local use, also while the hooks are off");
        // Input that the sleeping hooks missed counts from the session's own record.
        policy.ResumeFromOperator(); policy.CoveredTakeover(); policy.Tick(true, true, 0);
        clock.Advance(100); policy.Tick(false, true, 3, resting: true); policy.Tick(true, true, 3);
        clock.Advance(20); policy.Tick(true, true, 60);
        Require(Block("physical_takeover"), "Quiet is measured from input seen on waking");
        clock.Advance(10); policy.Tick(true, true, 60);
        Require(!Block("physical_takeover"), "Quiet since then clears it");
    }

    private static void NoticePace()
    {
        double Next(double? countdown, double cooldown = 0, double? yield = null) => DesktopNoticePace.Next(countdown, cooldown, yield).TotalSeconds;
        Require(Next(null) == 10, "Without a countdown the notice thread only looks every ten seconds");
        var remaining = 10.0; var ticks = 0;
        while (remaining > 0) { remaining -= Next(remaining); ticks++; }
        Require(ticks <= 12, "A visible countdown updates once a second");
        Require(Next(null, yield: 3) == 3 && Next(null, cooldown: 4) == 4 && Next(null, cooldown: 60) == 10, "A visible yield and its cooldown end on time");
        Require(Next(null, yield: -1) > 0 && Next(0) > 0, "A late update never spins");
    }

    private static void UacEpoch()
    {
        var epoch = new DesktopUacEpoch();
        var first = epoch.Observe("Default", 100);
        Require(epoch.Observe("Default", 90_000) == first, "An unchanged desktop keeps references across an idle period");
        epoch.Switched(90_010); epoch.Switched(90_020);
        var returned = epoch.Observe("Default", 90_100);
        Require(returned != first, "A switch away and back between idle checks invalidates references");
        var prompt = epoch.Observe("Winlogon", 90_200);
        Require(prompt != returned, "An observed switch invalidates references");
        epoch.Switched(90_190);
        Require(epoch.Current == prompt, "A late report of a switch already seen does not refuse the new request");
        epoch.Switched(90_300); Require(epoch.Current != prompt, "A later switch does");
        var wrapped = new DesktopUacEpoch(); var before = wrapped.Observe("Default", uint.MaxValue - 5);
        wrapped.Switched(10); Require(wrapped.Current != before, "Tick counts may wrap");
    }

    private static async Task RetryAsync()
    {
        var waits = new List<TimeSpan>(); var attempts = 0;
        Task Wait(TimeSpan delay, CancellationToken cancellation) { cancellation.ThrowIfCancellationRequested(); waits.Add(delay); return Task.CompletedTask; }
        Task<int> Run(Func<int> attempt, CancellationToken cancellation = default) => BoundedRetry.RunAsync(attempt, error => error is IOException, cancellation, Wait);
        try { await Run(() => { attempts++; throw new IOException("taken"); }); throw new Exception("Expected the last error"); }
        catch (IOException) { }
        Require(attempts == BoundedRetry.Attempts && waits.Count == attempts - 1, "Retries are limited");
        Require(waits[0] == BoundedRetry.First && waits[1] == 2 * waits[0] && waits[^1] == BoundedRetry.Longest && waits.SequenceEqual(waits.Order()), "Retry delays grow to a limit");
        attempts = 0; Require(await Run(() => ++attempts < 3 ? throw new IOException() : 7) == 7 && attempts == 3, "A later attempt succeeds");
        attempts = 0;
        try { await Run(() => { attempts++; throw new InvalidDataException(); }); throw new Exception("Expected refusal"); } catch (InvalidDataException) { }
        Require(attempts == 1, "Other errors are not retried");
        using var stop = new CancellationTokenSource(); attempts = 0;
        try { await Run(() => { attempts++; stop.Cancel(); throw new IOException(); }, stop.Token); throw new Exception("Expected cancellation"); } catch (OperationCanceledException) { }
        Require(attempts == 1, "Stopping ends the retries");
    }

    private static async Task Until(Func<bool> condition, string message)
    {
        var waited = Stopwatch.StartNew();
        while (!condition()) { Require(waited.Elapsed < Prompt, message); await Task.Delay(5); }
    }

    /// A fast loop would check about fifty times in this window.
    private static async Task Settled(Func<int> count, string message)
    {
        await Task.Delay(50);
        var before = count(); await Task.Delay(250);
        Require(count() == before, message);
    }
    private static void Require(bool value, string message) { if (!value) throw new Exception(message); }
}
