namespace MachineControl.Windows;

/// Composes human activity with operator pauses; never restores an old task.
internal sealed class DesktopActivityPolicy(DesktopGrants grants, TimeProvider? time = null)
{
    internal const double QuietSeconds = 30;
    private readonly TimeProvider _time = time ?? TimeProvider.System;
    private double? _physicalAt;
    private double _acknowledgedThrough = double.NegativeInfinity;
    private double? _takeoverAt;
    private bool _relocked;
    private bool _localUse;
    private bool _unobserved;
    private readonly HashSet<string> _published = [];
    private double Now => (double)_time.GetTimestamp() / _time.TimestampFrequency;

    internal static bool Physical(bool keyboard, int flags) => (flags & (keyboard ? 0x12 : 0x03)) == 0;
    internal static bool Deliberate(bool keyboard, long message) => keyboard
        ? message is 0x100 or 0x104
        : message is 0x201 or 0x204 or 0x207 or 0x20B or 0x20A or 0x20E;

    internal void ObservePhysical(double at, string kind = "key")
    {
        lock (grants.Gate)
        {
            if (kind == "movement") return;
            if (_physicalAt is { } previous && at <= previous) return;
            _physicalAt = at;
            if (at <= _acknowledgedThrough) return;
            grants.Admission.Input("desktop", kind);
            grants.Admission.Input("browser", kind);
        }
    }
    internal void AcknowledgeOperatorInput()
    {
        lock (grants.Gate) _acknowledgedThrough = Now;
    }

    internal void CoveredTakeover()
    {
        lock (grants.Gate)
        {
            _takeoverAt ??= Now;
            _physicalAt = Now;
            Publish("physical_takeover", true);
        }
    }

    internal void ResumeFromOperator()
    {
        lock (grants.Gate)
        {
            _takeoverAt = null; _relocked = false; _localUse = false;
            Publish("physical_takeover", false); Publish("local_use_episode", false);
        }
    }

    /// `resting` hooks are off, or only starting, because nothing was in use.
    /// Desktop admission is closed then too, but that is not a fault to report.
    internal void Tick(bool healthy, bool? locked, double? idleSeconds, bool activeDesktop = false, bool resting = false)
    {
        lock (grants.Gate)
        {
            var now = Now;
            var knownIdle = idleSeconds is { } idle && double.IsFinite(idle) && idle >= 0;
            // Seed conservatively when observation starts. Session idle includes
            // synthetic input; use it only then and on the inaccessible locked
            // desktop. Input while the hooks were off is never assumed absent.
            if (resting) _unobserved = true;
            if ((_physicalAt is null || _unobserved) && healthy && knownIdle)
            {
                _physicalAt = Math.Max(_physicalAt ?? double.NegativeInfinity, now - Math.Min(idleSeconds!.Value, now));
                _unobserved = false;
            }
            var known = healthy && locked is not null && _physicalAt is { } at && double.IsFinite(at) && now >= at;
            // Session idle is an admission observation, not a human detector.
            // Stock unlock preparation injects wake/navigation events while
            // still locked; those must not interrupt an already accepted task.
            var checkLockedIdle = locked == true && !activeDesktop;
            grants.Admission.SetInputReady(known && (!checkLockedIdle || knownIdle));
            Publish("activity_unknown", !resting && (!known || checkLockedIdle && !knownIdle));
            // Ordinary unlocked activity does not precede or reset a warning.
            // Retain the conservative secure-desktop preparation guard.
            Publish("physical_activity", known && checkLockedIdle && idleSeconds < QuietSeconds);
            if (_takeoverAt is { } takeover)
            {
                if (locked == true) _relocked = true;
                if (locked == false && _relocked) _localUse = true;
                // Relock plus independently observed session quiet permits a
                // fresh owner. Unlocked local use never clears on an idle timer.
                // The hooks cannot see the locked desktop, so this rests on the
                // session's own last input and may complete while they are off.
                if ((known || resting) && locked == true && knownIdle && idleSeconds >= QuietSeconds &&
                    now >= takeover && now - takeover >= QuietSeconds && now - _physicalAt!.Value >= QuietSeconds)
                    ResumeFromOperator();
                else
                {
                    Publish("physical_takeover", !_localUse);
                    Publish("local_use_episode", _localUse);
                }
            }
        }
    }

    private void Publish(string reason, bool blocked)
    {
        if (blocked && _published.Add(reason)) grants.ActivityPause(reason);
        else if (!blocked && _published.Remove(reason)) grants.Admission.Resume("desktop", reason);
    }
}
