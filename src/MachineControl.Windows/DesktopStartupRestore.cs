namespace MachineControl.Windows;

/// Saved access that waits for its console or its Chrome profile after a
/// restart. The desktop app asks for it at every poll. A refused attempt is
/// repeated only once something it depends on has changed, so that waiting for
/// a profile which never connects does not keep the resident awake.
internal sealed class DesktopStartupRestore(DesktopGrants broker)
{
    /// What was true at each surface's last refused attempt.
    private readonly Dictionary<string, string> _refused = new(StringComparer.Ordinal);

    /// False if nothing was restored and nothing has changed. Only a restored
    /// surface counts as a use.
    internal bool Try(string surface, GrantTicket ticket)
    {
        lock (broker.Gate)
        {
            broker.Observe();
            var facts = broker.StartupFacts(surface);
            if (_refused.TryGetValue(surface, out var before) && before == facts) return false;
            broker.RequireCurrent(ticket);
            try
            {
                if (!broker.RestoreStartupAccess(surface)) return false;
                _refused.Remove(surface);
            }
            catch (Exception error)
            {
                // A momentarily full policy queue is no fact that can change.
                if (error.Message != "browser_runtime_busy") _refused[surface] = facts;
                throw;
            }
        }
        broker.Pace.KeepFast();
        return true;
    }

    /// Part of each safety check, which a lock, unlock or connecting profile
    /// wakes. Turning active makes the desktop app poll, and so try again.
    internal void Look()
    {
        lock (broker.Gate)
        {
            if (_refused.Count == 0 || !broker.Admission.Bound) return;
            var retry = false;
            foreach (var (surface, before) in _refused.ToArray())
            {
                if (before == broker.StartupFacts(surface)) continue;
                _refused.Remove(surface);
                retry |= broker.StartupChoice(surface) is not null;
            }
            if (!retry) return;
        }
        broker.Pace.KeepFast();
    }
}
