namespace MachineControl.Windows;

/// Decides when an ending covered lease is over. Normally the unlock service
/// reports that its guardian relocked the desktop. If that report is lost, the
/// guardian's own exit and an observed lock take its place, after a delay in
/// which the report could still arrive. A guardian outlives a crashed service
/// and exits only once it has seen the lock.
internal sealed class CoveredRelock(TimeProvider? time = null)
{
    /// Longer than the service waits for its guardian before reporting.
    internal static readonly TimeSpan Grace = TimeSpan.FromSeconds(20);
    private static readonly TimeSpan LookInterval = TimeSpan.FromSeconds(1);
    private readonly TimeProvider _time = time ?? TimeProvider.System;
    private long? _relockedAt, _lookedAt;

    /// Whether the lease ended without its report.
    internal bool Lost { get; private set; }

    /// `guardianGone` lists processes, so it runs at most once a second and only
    /// after a lock. An ending lease refuses the service's next question, so a
    /// guardian that was never reported can no longer unlock anything.
    internal bool Over(bool complete, bool serviceStarted, bool locked, Func<bool> guardianGone)
    {
        if (locked && (complete || !serviceStarted)) return true;
        // Kept once seen: a person may unlock the console again after that.
        if (_relockedAt is { } relocked) return Lost = _time.GetElapsedTime(relocked) >= Grace;
        if (!locked || _lookedAt is { } looked && _time.GetElapsedTime(looked) < LookInterval) return false;
        _lookedAt = _time.GetTimestamp();
        if (guardianGone()) _relockedAt = _lookedAt;
        return false;
    }
}
