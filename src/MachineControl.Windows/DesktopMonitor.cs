using System.Text.Json.Nodes;

namespace MachineControl.Windows;

/// The resident's safety loop and the status snapshot it publishes. A status
/// poll reads the snapshot, so a slow policy process cannot hold it up for long.
internal sealed class DesktopMonitor(DesktopPace pace, Func<JsonObject> build, Action<Exception> failed, TimeProvider? time = null)
{
    private sealed record Snapshot(JsonObject State, long At, long Sequence);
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
    private Snapshot? _snapshot;
    private long _requested;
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
        if (sequence == (Volatile.Read(ref _snapshot)?.Sequence ?? -1) && !due) return;
        _built = _time.GetTimestamp();
        try { Volatile.Write(ref _snapshot, new Snapshot(build(), _time.GetTimestamp(), sequence)); }
        catch (Exception error)
        {
            // Keep the previous state and its age, which reaches the
            // supervisor; it restarts a resident that stops publishing.
            // Commands waiting for this sequence no longer wait.
            if (Volatile.Read(ref _snapshot) is { } previous)
                Volatile.Write(ref _snapshot, previous with { Sequence = sequence });
            failed(error);
        }
    }

    /// Asks the loop itself for a new snapshot and waits a bounded time for it.
    internal async Task RefreshAsync(TimeSpan patience, CancellationToken stop)
    {
        var needed = Interlocked.Increment(ref _requested);
        pace.Wake();
        var started = System.Diagnostics.Stopwatch.StartNew();
        while ((Volatile.Read(ref _snapshot)?.Sequence ?? -1) < needed && started.Elapsed < patience)
            await Task.Delay(20, stop);
    }

    /// The state and its true age. An idle loop is asked for a current one, so
    /// only a loop that does not answer leaves an old age. `fresh` (update and
    /// restore flows) builds here instead, and may wait for the policy process.
    internal async Task<JsonObject> ReadAsync(bool fresh, CancellationToken stop)
    {
        if (!fresh && Volatile.Read(ref _snapshot) is { } known && _time.GetElapsedTime(known.At) >= CurrentFor)
            await RefreshAsync(_time.GetElapsedTime(known.At) + Patience < TooOld ? Patience : LongPatience, stop);
        var current = fresh ? null : Volatile.Read(ref _snapshot);
        var state = current is null ? build() : current.State.DeepClone().AsObject();
        state["stateAgeMs"] = current is null ? 0 : (long)_time.GetElapsedTime(current.At).TotalMilliseconds;
        state["polling"] = pace.Polling;
        return state;
    }
}
