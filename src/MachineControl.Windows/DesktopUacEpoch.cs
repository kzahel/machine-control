namespace MachineControl.Windows;

/// Changes whenever the input desktop switches, so that references from before
/// a switch are stale even when the same desktop has returned since.
internal sealed class DesktopUacEpoch
{
    private readonly object _gate = new();
    private string _desktop = "";
    private string _epoch = Guid.NewGuid().ToString("n");
    internal string Current { get { lock (_gate) return _epoch; } }

    internal string Observe(string desktop)
    {
        lock (_gate)
        {
            if (desktop != _desktop) { _desktop = desktop; _epoch = Guid.NewGuid().ToString("n"); }
            return _epoch;
        }
    }

    /// Every switch that Windows reports counts, whatever its time stamp. One
    /// reported late can refuse a request that began just after it. That request
    /// had no effect yet and may be repeated; a missed switch would not be safe.
    internal void Switched()
    {
        lock (_gate) _epoch = Guid.NewGuid().ToString("n");
    }

    /// Permits one effect. `guard` asks another process and takes time, so what
    /// was true before it must still be true after it.
    internal string? Check(string epoch, Func<string?> observe, Func<string?> guard)
    {
        string? Changed() => observe() ?? (Current != epoch ? "desktop_changed" : null);
        return Changed() ?? guard() ?? Changed();
    }
}
