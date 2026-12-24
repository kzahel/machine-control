using System.Text.Json.Nodes;

namespace MachineControl.Windows;

/// The resident's safety loop and the status snapshot it publishes. A status
/// poll reads the snapshot, so a slow policy process cannot hold it up for long.
internal sealed class DesktopMonitor(DesktopPace pace, Func<JsonObject> build, Action<Exception> failed, TimeProvider? time = null)
{
    private sealed record Snapshot(JsonObject State, long At);
    internal static readonly TimeSpan PublishInterval = TimeSpan.FromSeconds(1);
    /// Older than a busy loop ever leaves it: the loop is idle, or stuck.
    internal static readonly TimeSpan CurrentFor = TimeSpan.FromMilliseconds(1500);
    /// Shorter than the half second an operator command waits behind a poll.
    internal static readonly TimeSpan Patience = TimeSpan.FromMilliseconds(400);
    /// The desktop app ignores a state older than three seconds, so one that has
    /// slept longer is worth waiting for through a brief stall of the machine.
    internal static readonly TimeSpan TooOld = TimeSpan.FromMilliseconds(2500);
    internal static readonly TimeSpan LongPatience = TimeSpan.FromSeconds(2);
    private readonly TimeProvider _time = time ?? TimeProvider.System;
    private readonly long _started = (time ?? TimeProvider.System).GetTimestamp();
    private Snapshot? _snapshot;
    private long _requested;
    /// The last request that a build has answered, even by failing.
    private long _answered = -1;
    private long? _built;

    /// Runs until `alive` is false. Any exception ends the resident.
    internal async Task RunAsync(Func<bool> alive, Action check, Func<bool> inUse, CancellationToken stop)
    {
        while (!stop.IsCancellationRequested)
        {
            if (!alive()) return;
            // A command waiting for its effect is published before housekeeping.
            if (pace.Polling) Publish(due: false);
            check();
            if (inUse()) pace.KeepFast();
            var before = pace.Polling;
            var fast = pace.Settle();
            // The fast period ends here. Check again, so that what runs only
            // in use stops now rather than at the next slow check.
            if (before && !fast) check();
            Publish(due: !fast || _built is not { } built || _time.GetElapsedTime(built) >= PublishInterval);
            await pace.WaitAsync(stop);
        }
    }

    private void Publish(bool due)
    {
        var sequence = Volatile.Read(ref _requested);
        if (sequence == Volatile.Read(ref _answered) && !due) return;
        _built = _time.GetTimestamp();
        // On failure, keep the previous state and its age, which reaches the
        // supervisor; it restarts a resident that stops publishing.
        try { Volatile.Write(ref _snapshot, new Snapshot(build(), _time.GetTimestamp())); }
        catch (Exception error) { failed(error); }
        Volatile.Write(ref _answered, sequence);
    }

    /// Asks the loop itself for a new snapshot and waits a bounded time for it.
    internal async Task RefreshAsync(TimeSpan patience, CancellationToken stop)
    {
        var needed = Interlocked.Increment(ref _requested);
        pace.Wake();
        var started = System.Diagnostics.Stopwatch.StartNew();
        while (Volatile.Read(ref _answered) < needed && started.Elapsed < patience)
            await Task.Delay(20, stop);
    }

    /// The state and its true age. An idle loop is asked for a current one, so
    /// only a loop that does not answer leaves an old age. Until the first build
    /// there is only that age, counted from the start, and `unpublished`: a poll
    /// that built one here would hide a loop which never got that far. `fresh`
    /// (update and restore flows) does build here, and may wait for the policy.
    internal async Task<JsonObject> ReadAsync(bool fresh, CancellationToken stop)
    {
        TimeSpan Age() => _time.GetElapsedTime(Volatile.Read(ref _snapshot)?.At ?? _started);
        if (!fresh && (Volatile.Read(ref _snapshot) is null || Age() >= CurrentFor))
            await RefreshAsync(Volatile.Read(ref _snapshot) is null || Age() + Patience < TooOld ? Patience : LongPatience, stop);
        JsonObject state;
        if (fresh) { state = build(); state["stateAgeMs"] = 0; }
        else
        {
            var current = Volatile.Read(ref _snapshot);
            state = current?.State.DeepClone().AsObject() ?? new JsonObject { ["unpublished"] = true };
            state["stateAgeMs"] = (long)_time.GetElapsedTime(current?.At ?? _started).TotalMilliseconds;
        }
        state["polling"] = pace.Polling;
        return state;
    }
}
