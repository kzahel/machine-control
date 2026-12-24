namespace MachineControl.Windows;

/// Decides when the global input hooks exist: only while the resident is in
/// use. One owned thread calls `Step`, which alone installs and removes them.
internal sealed class DesktopInputHooks(Func<bool> install, Action remove, TimeProvider? time = null)
{
    internal static readonly TimeSpan StartLimit = TimeSpan.FromSeconds(1);
    private readonly TimeProvider _time = time ?? TimeProvider.System;
    private readonly object _gate = new();
    private readonly ManualResetEventSlim _settled = new(true);
    private bool _wanted, _installed, _failed, _abandoned;
    private long _wantedAt, _pulse;
    /// Counts starts, so that a slow installation answers only the start that
    /// asked for it.
    private long _start;
    // Used only by the owned thread: when, and for which start, it installed.
    private long? _renewed;
    private long _renewedFor;

    /// Returns whether the owned thread must run `Step` now.
    internal bool Want(bool wanted)
    {
        lock (_gate)
        {
            if (_wanted == wanted || _abandoned) return false;
            _wanted = wanted;
            if (wanted) { ++_start; _wantedAt = _time.GetTimestamp(); _settled.Reset(); }
            return true;
        }
    }

    /// Returns whether to call again while in use. Otherwise the thread sleeps.
    internal bool Step()
    {
        while (true)
        {
            long start;
            lock (_gate)
            {
                start = _wanted && !_abandoned ? _start : 0;
                if (start == 0) _installed = false;
            }
            if (start == 0)
            {
                if (_renewed is not null) remove();
                _renewed = null;
                return false;
            }
            bool? installed = null;
            // Windows can silently remove a timed-out low-level hook, so renew them.
            if (_renewed is not { } renewed || _renewedFor != start || _time.GetElapsedTime(renewed) >= TimeSpan.FromSeconds(1))
            {
                _renewed = _time.GetTimestamp(); _renewedFor = start;
                installed = install();
            }
            lock (_gate)
            {
                // Stopped or started again meanwhile: this result is not for that.
                if (_start != start || !_wanted || _abandoned) continue;
                if (installed is { } works) { _installed = works; _failed = !works; }
                _pulse = _time.GetTimestamp(); _settled.Set();
                return true;
            }
        }
    }

    /// The owned thread is gone; the hooks can never be healthy again.
    internal void Abandon()
    {
        lock (_gate) { _abandoned = true; _installed = false; _failed = true; _settled.Set(); }
    }

    /// Admission uses only this. Off, starting, failed and stalled are all false.
    internal bool Healthy
    {
        get { lock (_gate) return _wanted && _installed && _settled.IsSet && _time.GetElapsedTime(_pulse).TotalSeconds < 2; }
    }

    /// Off because nothing is in use, or only just starting. Not a fault.
    internal bool Resting
    {
        get { lock (_gate) return !_abandoned && (!_wanted || !_settled.IsSet && _time.GetElapsedTime(_wantedAt) < StartLimit); }
    }
    internal bool Sleeping { get { lock (_gate) return !_wanted; } }

    /// For people only: resting hooks are fine unless their last start failed.
    internal bool DisplayedReady(bool admitted)
    {
        if (!Resting) return admitted;
        lock (_gate) return !_failed;
    }

    /// Never call this with the admission lock held.
    internal void AwaitStart() => _settled.Wait(StartLimit);
}
