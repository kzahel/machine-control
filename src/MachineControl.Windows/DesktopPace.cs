namespace MachineControl.Windows;

/// Two speeds for one repeated safety check. A request, an operator command or
/// a console event makes it fast. Ten seconds after the last use it slows down
/// and then only looks in case an event was missed. This never decides whether
/// something is safe: every request still runs the checks before it is served.
internal sealed class DesktopPace(TimeProvider? time = null, TimeSpan? fast = null, TimeSpan? idle = null)
{
    internal static readonly TimeSpan Linger = TimeSpan.FromSeconds(10);
    internal static readonly TimeSpan IdleInterval = TimeSpan.FromSeconds(10);
    private readonly TimeProvider _time = time ?? TimeProvider.System;
    private readonly TimeSpan _fast = fast ?? TimeSpan.FromMilliseconds(200);
    private readonly TimeSpan _idle = idle ?? IdleInterval;
    private readonly object _gate = new();
    private readonly SemaphoreSlim _wake = new(0, 1);
    private long _used = (time ?? TimeProvider.System).GetTimestamp();
    private bool _sleeping;

    /// Runs when the checks turn fast, on the caller's thread. Must not block.
    internal event Action? BecameActive;

    /// Only the loop itself ends this, in `Settle`, so that a use which begins
    /// just as the fast period ends can never be missed.
    internal bool Polling { get { lock (_gate) return !_sleeping; } }

    internal void KeepFast()
    {
        lock (_gate)
        {
            _used = _time.GetTimestamp();
            if (!_sleeping) return;
            _sleeping = false;
        }
        Wake();
        BecameActive?.Invoke();
    }

    /// Check once now. This is not a use and does not prolong the fast period.
    internal void Wake()
    {
        try { _wake.Release(); } catch (SemaphoreFullException) { }
    }

    /// Called by the loop after each check. Returns whether it stays fast.
    internal bool Settle()
    {
        lock (_gate)
        {
            if (_time.GetElapsedTime(_used) >= Linger) _sleeping = true;
            return !_sleeping;
        }
    }

    /// A wake from before this call still ends the wait at once.
    internal Task WaitAsync(CancellationToken stop) => _wake.WaitAsync(Polling ? _fast : _idle, stop);
}

/// When the native notice thread must look again if nothing wakes it.
internal static class DesktopNoticePace
{
    internal static TimeSpan Next(double? countdownSeconds, double cooldownSeconds, double? yieldSeconds)
    {
        var next = DesktopPace.IdleInterval.TotalSeconds;
        // Just after the shown second changes, so once per second.
        if (countdownSeconds is { } countdown) next = Math.Min(next, countdown > 0 ? countdown % 1 + 0.02 : 1);
        if (yieldSeconds is { } yield) next = Math.Min(next, yield);
        if (cooldownSeconds > 0) next = Math.Min(next, cooldownSeconds);
        return TimeSpan.FromSeconds(Math.Max(next, 0.05));
    }
}
