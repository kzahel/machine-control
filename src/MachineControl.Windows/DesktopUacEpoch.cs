namespace MachineControl.Windows;

/// Changes whenever the input desktop switches, so that references from before
/// a switch are stale even when the same desktop has returned since.
internal sealed class DesktopUacEpoch
{
    private readonly object _gate = new();
    private string _desktop = "";
    private string _epoch = Guid.NewGuid().ToString("n");
    private uint? _changedAt;
    internal string Current { get { lock (_gate) return _epoch; } }

    /// `now` is the tick count from after the desktop name was read.
    internal string Observe(string desktop, uint now)
    {
        lock (_gate)
        {
            if (desktop != _desktop) { _desktop = desktop; _changedAt = now; _epoch = Guid.NewGuid().ToString("n"); }
            return _epoch;
        }
    }

    /// A switch reported by Windows. One that `Observe` already covered must
    /// not refuse a request that began after it. Tick counts wrap.
    internal void Switched(uint at)
    {
        lock (_gate)
        {
            if (_changedAt is { } changed && unchecked((int)(at - changed)) <= 0) return;
            _changedAt = at; _epoch = Guid.NewGuid().ToString("n");
        }
    }
}
