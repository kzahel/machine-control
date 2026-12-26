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
            Task.Run(FailedBuildAsync), Task.Run(FirstBuildAsync), Task.Run(PolicyExitAsync), Task.Run(Connection), Task.Run(RetryAsync),
            Task.Run(RestoreAsync), Task.Run(OvertakenAsync), Task.Run(ReductionsAsync), Task.Run(RenewalAsync));
        Hooks();
        StaleInstall();
        await AdmissionAsync();
        await LockDuringStartAsync();
        Observations();
        ProtectedQuiet();
        NoticePace();
        UacEpoch();
        Latch();
        Relock();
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

    /// A loop that never got as far as its first state.
    private static async Task FirstBuildAsync()
    {
        var clock = new TestTime(); var pace = Pace(clock); var builds = 0;
        using var release = new ManualResetEventSlim();
        var monitor = new DesktopMonitor(pace, () => { Interlocked.Increment(ref builds); return new JsonObject { ["built"] = true }; }, _ => { }, clock);
        using var stop = new CancellationTokenSource();
        var loop = Task.Run(() => monitor.RunAsync(() => { release.Wait(); return true; }, () => { }, () => false, stop.Token));
        clock.Advance(7);
        var waited = Stopwatch.StartNew();
        var state = await monitor.ReadAsync(false, default);
        Require(builds == 0 && state["unpublished"]!.GetValue<bool>() && !state.ContainsKey("built"), "A status poll never builds the first state itself");
        Require(state["stateAgeMs"]!.GetValue<long>() == 7000 && waited.Elapsed < Prompt, "Until then its age counts from the start");
        clock.Advance(24);
        Require((await monitor.ReadAsync(false, default))["stateAgeMs"]!.GetValue<long>() > 30_000, "A loop stuck since the start is restarted like any other");
        release.Set();
        await Until(() => Volatile.Read(ref builds) > 0, "The loop builds it");
        state = await monitor.ReadAsync(false, default);
        Require(state["built"]!.GetValue<bool>() && !state.ContainsKey("unpublished") && state["stateAgeMs"]!.GetValue<long>() == 0, "The first published state is current");
        stop.Cancel();
        try { await loop; } catch (OperationCanceledException) { }

        var failing = new DesktopMonitor(pace, () => throw new IOException(), _ => { }, clock);
        using var end = new CancellationTokenSource();
        loop = Task.Run(() => failing.RunAsync(() => true, () => { }, () => false, end.Token));
        clock.Advance(31);
        state = await failing.ReadAsync(false, default);
        Require(state["unpublished"]!.GetValue<bool>() && state["stateAgeMs"]!.GetValue<long>() > 30_000, "Builds that always fail publish nothing");
        end.Cancel();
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

    /// An installation still running when its use ended and another began.
    private static void StaleInstall()
    {
        var clock = new TestTime(); int installs = 0, removals = 0; DesktopInputHooks? hooks = null; var signalled = true;
        hooks = new DesktopInputHooks(() =>
        {
            if (++installs == 1) { hooks!.Want(false); hooks.Want(true); return true; }
            // The second start is still unanswered here.
            var waited = Stopwatch.StartNew(); hooks!.AwaitStart();
            signalled = hooks.Healthy || waited.Elapsed < DesktopInputHooks.StartLimit / 2;
            return false;
        }, () => removals++, clock);
        hooks.Want(true); hooks.Step();
        Require(installs == 2 && !signalled, "An older installation never answers a newer start");
        Require(!hooks.Healthy && !hooks.Resting, "The newer start reports its own failure");
        hooks = new DesktopInputHooks(() => { installs++; hooks!.Want(false); return true; }, () => removals++, clock);
        hooks.Want(true);
        Require(!hooks.Step() && removals == 1 && !hooks.Healthy, "Hooks installed after the use ended are removed at once");
    }

    /// The native monitor's wiring, with supplied facts and hooks.
    private sealed class Resident
    {
        internal readonly TestTime Clock = new();
        internal readonly DesktopGrants Grants;
        internal readonly DesktopInputHooks Hooks;
        internal volatile bool Locked, Elsewhere, Installs = true;
        /// Runs inside the installation, which a request is then waiting for.
        internal volatile Action? DuringStart;
        internal readonly DesktopOperator Operator;
        internal double? Idle = 100;
        internal int Observed;
        internal Resident()
        {
            Clock.Advance(1000);
            Grants = TestBrowserProjection.Create(Clock);
            Hooks = new DesktopInputHooks(() => { DuringStart?.Invoke(); return Installs; }, () => { }, Clock);
            Operator = new DesktopOperator(Grants);
            Grants.Admission.RefreshAvailability = () =>
            {
                var active = Grants.Admission.HasActiveDesktopSession;
                if (Hooks.Want(Grants.Pace.Polling || active)) _ = Task.Run(() => { lock (Hooks) Hooks.Step(); }); // One thread owns it.
                Grants.Activity.Tick(Hooks.Healthy, Locked, Idle, active, Hooks.Resting);
            };
            Grants.AwaitInput = Hooks.AwaitStart;
            Grants.DisplayedInputReady = Hooks.DisplayedReady;
            Grants.ObserveConsole = () => { Observed++; Grants.SetReady(!Locked && !Elsewhere, Locked, Elsewhere ? null : "fixture-console", Elsewhere); };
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
        /// As the operator's channel runs a command.
        internal void Command(string json)
        {
            var command = JsonNode.Parse(json)!.AsObject();
            var ticket = Operator.Begin(command);
            Require(Operator.Run(command, ticket) is not null, "Known command");
        }
        internal string Mode => Grants.Admission.Surface("desktop")["mode"]!.GetValue<string>();
        internal JsonObject Shown => JsonSerializer.SerializeToNode(Grants.State(), Contract.Json)!["admission"]!.AsObject();
        internal bool PolicyInput => ((JsonObject)Grants.Admission.Status())["humanInputReady"]!.GetValue<bool>();
        internal Task<JsonObject> Open(string id) => AdmissionChannelFixtures.OpenOnce(Grants, Opening(id));
        internal JsonObject Opening(string id) => new()
        {
            ["operation"] = "control.open",
            ["schema"] = AccessAdmission.Schema,
            ["requestId"] = id,
            ["reason"] = "fixture",
            ["durationSeconds"] = 60,
            ["waitSeconds"] = 60,
            ["surfaces"] = new JsonArray("desktop")
        };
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

    private const string Enable = "{\"method\":\"surface.configure\",\"surface\":\"desktop\",\"mode\":\"automatic\",\"lifetime\":\"until_stopped\"}";
    private const string Off = "{\"method\":\"surface.configure\",\"surface\":\"desktop\",\"mode\":\"off\"}";

    private static void Refused(Action action, string message)
    {
        try { action(); } catch (InvalidOperationException error) when (error.Message.Contains("meantime")) { return; }
        throw new Exception(message);
    }

    /// The console locks while a request from idle waits for the hooks.
    private static async Task LockDuringStartAsync()
    {
        var resident = new Resident(); var grants = resident.Grants;
        await resident.GoIdle();
        var ready = false;
        resident.DuringStart = () => { ready = grants.ConsoleReady; resident.Locked = true; };
        var opened = await resident.Open("locks");
        Require(ready, "The console was unlocked when the request arrived");
        Require(opened["errorCode"]?.GetValue<string>() == "prepared_console_required" && !grants.Admission.HasRequests, "A lock while the hooks start is seen when control.open decides");

        resident.DuringStart = null; resident.Locked = false; await resident.GoIdle();
        resident.DuringStart = () => resident.Locked = true;
        try { resident.Command(Enable); throw new Exception("Enabled on a locked console"); }
        catch (InvalidOperationException error) when (error.Message.Contains("unlocked desktop")) { }
    }

    /// The console changes while the guardian extends a prepared owner's task.
    private static async Task RenewalAsync()
    {
        foreach (var leaves in new[] { false, true })
        {
            var resident = new Resident(); var grants = resident.Grants;
            grants.PrepareConsole(true); grants.ConfigureSurface("desktop", "automatic", 0, "until_stopped");
            resident.Locked = true; grants.Observe();
            var guardian = new ChangingGuardian(() => resident.Elsewhere = leaves);
            using var client = new System.IO.Pipes.AnonymousPipeServerStream(System.IO.Pipes.PipeDirection.Out);
            using var input = new System.IO.Pipes.AnonymousPipeClientStream(System.IO.Pipes.PipeDirection.In, client.ClientSafePipeHandle);
            using var output = new System.IO.Pipes.AnonymousPipeServerStream(System.IO.Pipes.PipeDirection.Out);
            using var replies = new StreamReader(new System.IO.Pipes.AnonymousPipeClientStream(System.IO.Pipes.PipeDirection.In, output.ClientSafePipeHandle));
            using var requests = new StreamWriter(client) { AutoFlush = true };
            using var stop = new CancellationTokenSource(TimeSpan.FromSeconds(30));
            var opening = resident.Opening("renews"); opening["preparedConsole"] = true;
            var channel = Task.Run(() => AdmissionChannel.RunAsync(output, new StreamReader(input), opening, grants,
                (request, _, _) => Task.FromResult(new Result { Operation = request.Operation, RequestId = request.RequestId! }), stop.Token, preparedRenewal: guardian));
            async Task<JsonObject> Reply() => JsonNode.Parse(await replies.ReadLineAsync(stop.Token) ?? "")!.AsObject();
            var offer = (await Reply())["data"]!;
            await requests.WriteLineAsync(new JsonObject { ["operation"] = "control.accept", ["requestId"] = "accept", ["offerGeneration"] = offer["offerGeneration"]!.DeepClone() }.ToJsonString());
            var active = (await Reply())["data"]!;
            await requests.WriteLineAsync(new JsonObject
            {
                ["operation"] = "control.renew",
                ["requestId"] = "renew",
                ["sessionId"] = active["sessionId"]!.DeepClone(),
                ["resourceGenerations"] = active["resourceGenerations"]!.DeepClone(),
                ["durationSeconds"] = 60
            }.ToJsonString());
            var renewed = await Reply();
            Require(guardian.Offers == 1, "The guardian acknowledged the extension");
            Require(renewed["accepted"]!.GetValue<bool>() == !leaves, "Renewal commits on the same console and refuses once another session holds it");
            requests.Close();
            await channel.WaitAsync(Prompt);
        }
    }

    private sealed class ChangingGuardian(Action change) : IPreparedRenewal
    {
        internal int Offers;
        public bool Supported(string owner) => true;
        public Task<bool> ExtendAsync(string owner, int seconds, CancellationToken cancellation) { Offers++; change(); return Task.FromResult(true); }
    }

    /// Stop and other withdrawals while an enable waits for the hooks, or is
    /// still on its way from the desktop app.
    private static async Task OvertakenAsync()
    {
        foreach (var (withdraw, what) in new (Action<Resident>, string)[]
        {
            (resident => resident.Grants.Stop("stopped_by_person"), "Stop"),
            (resident => resident.Grants.Pause(), "A pause"),
            (resident => resident.Grants.ConfigureSurface("desktop", "off", 0, "until_stopped"), "Turning a surface off")
        })
        {
            var resident = new Resident(); await resident.GoIdle();
            // The withdrawal comes from another thread, as the shortcut's does.
            resident.DuringStart = () => { resident.DuringStart = null; Task.Run(() => withdraw(resident)).Wait(); };
            Refused(() => resident.Command(Enable.Replace("automatic", "ask")), what + " overtaking an enable must refuse it");
            Require(resident.Mode is "off" or "automatic", what + " is not undone by the overtaken enable");
            if (what == "Stop") Require(resident.Mode == "off" && resident.Grants.Admission.StartupAccessChoices().Count == 0, "Stop stays in effect");
            resident.Command(Enable.Replace("automatic", "ask"));
            Require(resident.Mode == "ask", "The next command is not refused");
        }

        var late = new Resident();
        string Issued(long at) => Enable.Replace("}", ",\"issuedAt\":" + at + "}");
        late.Clock.Advance(5); var before = late.Clock.GetTimestamp();
        late.Clock.Advance(1); late.Grants.Stop("stopped_by_person");
        Refused(() => late.Command(Issued(before)), "An enable given before Stop but received after it must be refused");
        Require(late.Mode == "off", "It enabled nothing");
        late.Clock.Advance(1); late.Command(Issued(late.Clock.GetTimestamp()));
        Require(late.Mode == "automatic", "One given after Stop is applied");

        // The command can itself be what starts the resident.
        var fresh = new Resident(); fresh.Clock.Advance(5); before = fresh.Clock.GetTimestamp(); fresh.Clock.Advance(1);
        fresh.Grants.PrepareConsole(true, loading: true); fresh.Grants.ConfigureBrowserWhileLocked(false, loading: true);
        fresh.Command(Issued(before));
        Require(fresh.Mode == "automatic" && fresh.Grants.PreparedConsole, "Loading saved choices withdraws nothing");

        var seen = late.Grants.Withdrawals;
        late.Command("{\"method\":\"resume\"}"); late.Command("{\"method\":\"control_notice\",\"noticeSeconds\":5}"); late.Grants.ActivityPause("physical_takeover");
        Require(late.Grants.Withdrawals == seen, "Only a withdrawal refuses commands");
    }

    private static async Task ReductionsAsync()
    {
        var resident = new Resident(); var grants = resident.Grants;
        var path = Path.Combine(Path.GetTempPath(), "mc-startup-" + Guid.NewGuid().ToString("n") + ".json");
        grants.Admission.InitializeStartupAccess(path);
        var task = JsonSerializer.SerializeToNode(grants.Admission.Submit("owner", "owner", ["desktop"], 60, 60, "fixture"), Contract.Json)!;
        var id = task["intentId"]!.GetValue<string>();
        resident.DuringStart = () => Thread.Sleep(50);
        foreach (var command in new[]
        {
            "{\"method\":\"pause_request\",\"intentId\":\"" + id + "\"}", "{\"method\":\"cancel_control\",\"intentId\":\"" + id + "\"}",
            "{\"method\":\"pause\"}", "{\"method\":\"pause_surface\",\"surface\":\"desktop\"}", "{\"method\":\"defer_control\"}",
            "{\"method\":\"access_startup\",\"enabled\":false}", Off, "{\"method\":\"stop\"}", "{\"method\":\"quit\"}"
        })
        {
            resident.Clock.Advance(PastLinger); grants.Pace.Settle(); grants.Refresh();
            var waits = 0; var observed = resident.Observed; var withdrawn = grants.Withdrawals;
            grants.AwaitInput = () => waits++;
            resident.Command(command);
            Require(waits == 0 && resident.Observed == observed, "A command that only reduces access waits for no check: " + command);
            Require(grants.Withdrawals > withdrawn, "It refuses an enable already on its way: " + command);
            Require(grants.Pace.Polling, "It then wakes the checks, so that its effect is shown: " + command);
        }
        Require(resident.Mode == "off", "The last commands took effect");
        foreach (var command in new[] { "locked_use", "browser_while_locked", "uac.enable", "access_startup" })
        {
            Require(DesktopOperator.Reduces(JsonNode.Parse("{\"method\":\"" + command + "\",\"enabled\":false}")!.AsObject()), command + " off is a reduction");
            Require(!DesktopOperator.Reduces(JsonNode.Parse("{\"method\":\"" + command + "\",\"enabled\":true}")!.AsObject()), command + " on is not");
        }
        var started = 0; grants.AwaitInput = () => started++;
        resident.Command(Enable);
        Require(started == 1 && resident.Mode == "automatic", "Enabling access still waits for the hooks");
        await resident.GoIdle();
        File.Delete(path);
    }

    /// The safety loop reads the console without the lock and can be overtaken.
    private static void Observations()
    {
        var grants = TestBrowserProjection.Create();
        var older = grants.BeginObservation(); // The loop starts to read an unlocked console.
        grants.ObserveConsole = () => grants.SetReady(false, true, "fixture-console", observation: grants.BeginObservation());
        Require(grants.Decide(() => grants.ConsoleLocked), "A decision uses its own reading");
        grants.SetReady(true, false, "fixture-console", observation: older);
        Require(grants.ConsoleLocked, "An older reading published later does not replace it");
        grants.SetReady(true, false, "fixture-console", observation: grants.BeginObservation());
        Require(grants.ConsoleReady, "A newer one does");
    }

    /// Saved Browser access after a restart, before Chrome has connected.
    private static async Task RestoreAsync()
    {
        var path = Path.Combine(Path.GetTempPath(), "mc-startup-" + Guid.NewGuid().ToString("n") + ".json");
        try
        {
            var clock = new TestTime(); clock.Advance(1000);
            var first = TestBrowserProjection.Create(clock); first.Admission.InitializeStartupAccess(path);
            first.SetReady(true, consoleIdentity: "fixture-console"); first.ConfigureStartupAccess(true);
            var profile = ((TestBrowserProjection)first.BrowserPolicy!).Connect();
            first.ConfigureSurface("browser", "automatic", 0, "until_stopped", [profile]);
            first.Stop("operator_quit");

            var grants = TestBrowserProjection.Create(clock); var projection = (TestBrowserProjection)grants.BrowserPolicy!;
            projection.RequiresProfile = true; grants.Admission.InitializeStartupAccess(path);
            var locked = false; int attempts = 0, active = 0;
            grants.ObserveConsole = () => grants.SetReady(!locked, locked, "fixture-console");
            var restore = new DesktopStartupRestore(grants); var operators = new DesktopOperator(grants);
            grants.Pace.BecameActive += () => active++;
            // One poll of the desktop app: a refusal is an attempt.
            bool Poll()
            {
                var command = JsonNode.Parse("{\"method\":\"access_startup_restore\",\"surface\":\"browser\"}")!.AsObject();
                try { return restore.Try("browser", operators.Begin(command)); }
                catch (InvalidOperationException) { attempts++; return false; }
            }
            Require(!Poll() && attempts == 1, "Without its profile the saved choice cannot be restored");
            clock.Advance(PastLinger);
            Require(!grants.Pace.Settle(), "A refused restore is not a use");
            for (var i = 0; i < 20; i++) { clock.Advance(1); Require(!Poll(), "Nothing to restore yet"); restore.Look(); }
            Require(attempts == 1 && active == 0 && !grants.Pace.Settle(), "Repeated polls neither retry nor wake the resident");

            locked = true; Require(!Poll() && attempts == 2 && !Poll() && attempts == 2, "A changed console allows one more attempt");
            locked = false; Require(!Poll() && attempts == 3, "So does its return");

            // Chrome connects while everything sleeps. Only the policy's own
            // report of the profile wakes the real loop.
            var loop = new DesktopMonitor(grants.Pace, () => new JsonObject(), _ => { }, clock);
            using var stop = new CancellationTokenSource();
            var checks = 0;
            var running = Task.Run(() => loop.RunAsync(() => true, () => { grants.Observe(); restore.Look(); Interlocked.Increment(ref checks); }, () => false, stop.Token));
            await Until(() => Volatile.Read(ref checks) > 0, "The monitor runs its initial check before sleeping");
            await Settled(() => Volatile.Read(ref checks), "The resident sleeps while the restore waits");
            Require(!grants.Pace.Polling, "Idle before Chrome connects");
            var woken = Stopwatch.StartNew();
            Require(projection.Connect() == profile, "The same profile connects");
            await Until(() => Volatile.Read(ref active) == 1, "A late Chrome connection wakes the resident, which tells the desktop app");
            Require(woken.Elapsed < DesktopPace.IdleInterval / 2, "It does so at once, not at the next slow check");
            Require(Poll() && attempts == 3 && grants.Admission.Enabled("browser"), "The next poll restores Browser access");
            Require(!Poll() && attempts == 3, "It is restored once");
            stop.Cancel();
            try { await running; } catch (OperationCanceledException) { }

            // A person's Stop beats a restore that was already on its way.
            var stopped = TestBrowserProjection.Create(clock); stopped.Admission.InitializeStartupAccess(path);
            stopped.ObserveConsole = () => stopped.SetReady(true, false, "fixture-console");
            var ticket = stopped.Ticket(); stopped.PauseSurface("desktop", "operator_deferral", 60);
            Refused(() => new DesktopStartupRestore(stopped).Try("browser", ticket), "An overtaken restore is refused");
        }
        finally { File.Delete(path); }
    }

    private static void Latch()
    {
        // Disposal while the thread is still starting.
        var latch = new DesktopLoopLatch(); int posted = 0, subscribed = 0, unsubscribed = 0, ended = 0;
        latch.Post(() => posted++); latch.Close(() => ended++);
        Require(!latch.Open(action => action(), () => subscribed++), "A start that disposal overtook never enters its loop");
        latch.Ended(() => unsubscribed++);
        Require(posted == 0 && subscribed == 0 && ended == 0 && unsubscribed == 1, "It subscribes to nothing and still cleans up");
        // Disposal between opening and running the loop, and after it.
        latch = new DesktopLoopLatch(); var queue = new Queue<Action>();
        Require(latch.Open(queue.Enqueue, () => subscribed++) && subscribed == 1, "An owned loop opens once");
        latch.Post(() => posted++); latch.Close(() => ended++);
        while (queue.TryDequeue(out var action)) action();
        Require(posted == 1 && ended == 1, "The end waits in the loop's own queue, so a loop that starts later still ends");
        latch.Ended(); latch.Post(() => posted++); latch.Close(() => ended++);
        Require(queue.Count == 0 && posted == 1, "Nothing is posted to an ended loop");
        latch = new DesktopLoopLatch(); latch.Open(_ => throw new ObjectDisposedException("window"));
        latch.Post(() => { }); latch.Close(() => { });

        // Real threads, with disposal at any point of the start.
        for (var i = 0; i < 200; i++)
        {
            var racing = new DesktopLoopLatch(); using var work = new System.Collections.Concurrent.BlockingCollection<Action>();
            var subscriptions = 0;
            var thread = new Thread(() =>
            {
                try
                {
                    Thread.SpinWait(i * 20);
                    if (!racing.Open(work.Add, () => subscriptions++)) return;
                    foreach (var action in work.GetConsumingEnumerable()) action();
                }
                finally { racing.Ended(() => subscriptions = 0); }
            })
            { IsBackground = true };
            thread.Start(); Thread.SpinWait((200 - i) * 20);
            racing.Close(work.CompleteAdding);
            Require(thread.Join(Prompt) && subscriptions == 0, "No disposal leaves a loop or a subscription behind");
        }
    }

    private static void Relock()
    {
        var clock = new TestTime(); var looks = 0; var gone = false;
        bool Gone() { looks++; return gone; }
        var relock = new CoveredRelock(clock);
        Require(!relock.Over(true, true, false, Gone) && relock.Over(true, true, true, Gone) && !relock.Lost, "The service's report and a lock end the lease");
        Require(new CoveredRelock(clock).Over(false, false, true, Gone) && looks == 0, "So does a lock if the service never started");
        relock = new CoveredRelock(clock);
        for (var i = 0; i < 5; i++) Require(!relock.Over(false, true, false, Gone), "An unlocked desktop never ends it");
        Require(looks == 0, "Processes are not listed before a lock");
        for (var i = 0; i < 5; i++) relock.Over(false, true, true, Gone);
        Require(looks == 1, "They are listed at most once a second");
        clock.Advance(3600); Require(!relock.Over(false, true, true, Gone), "A running guardian holds the lease");
        gone = true; clock.Advance(1); Require(!relock.Over(false, true, true, Gone), "Its exit still leaves time for the report");
        clock.Advance(19); Require(!relock.Over(false, true, true, Gone), "Until the grace period has passed");
        clock.Advance(1); Require(relock.Over(false, true, false, Gone) && relock.Lost, "Then the lease ends, even if a person has unlocked since");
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
        var first = epoch.Observe("Default");
        Require(epoch.Observe("Default") == first, "An unchanged desktop keeps references across an idle period");
        epoch.Switched(); epoch.Switched();
        var returned = epoch.Observe("Default");
        Require(returned != first, "A switch away and back between idle checks invalidates references");
        var prompt = epoch.Observe("Winlogon");
        Require(prompt != returned, "An observed switch invalidates references");
        // Reported in the same tick as that observation, or 25 days and more
        // after it, which a signed 32-bit tick difference took for the past.
        // No report carries a time any more, so none can be dropped for it.
        var seen = new HashSet<string> { first, returned, prompt };
        for (var i = 0; i < 3; i++) { epoch.Switched(); Require(seen.Add(epoch.Current), "Every reported switch invalidates references"); }

        var current = epoch.Current; string? desktop = null; var asked = 0;
        Require(epoch.Check(current, () => desktop, () => { asked++; return null; }) is null && asked == 1, "An unchanged desktop permits the effect");
        Require(epoch.Check(current, () => desktop, () => "surface_disabled") == "surface_disabled", "The guard's refusal is kept");
        Require(epoch.Check(current, () => desktop, () => { desktop = "desktop_changed"; return null; }) == "desktop_changed", "A desktop that changed during the guard's answer refuses");
        desktop = null;
        Require(epoch.Check(current, () => desktop, () => { epoch.Switched(); return null; }) == "desktop_changed", "So does one that has already returned");
        Require(epoch.Check(current, () => desktop, () => { asked++; return null; }) == "desktop_changed" && asked == 1, "A stale reference is refused without asking");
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
