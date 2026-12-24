using System.Diagnostics;
using System.Text.Json.Nodes;
using MachineControl.Windows;

/// Browser capability stub plus the real shared admission process. Native
/// tests supply time, never a second implementation of admission semantics.
internal sealed class TestBrowserProjection : IBrowserPolicy
{
    private string[] _scopes = [];
    private SharedBrowserHost? _host;
    /// Refuse, like the real relay, a profile that the shared policy does not know.
    internal bool RequiresProfile { get; set; }
    private static readonly List<SharedBrowserHost> Hosts = [];
    static TestBrowserProjection() => AppDomain.CurrentDomain.ProcessExit += (_, _) => { foreach (var host in Hosts) host.Dispose(); };
    internal static DesktopGrants Create(TimeProvider? time = null, DesktopJournal? journal = null)
    {
        var projection = new TestBrowserProjection();
        var grants = new DesktopGrants(time, journal) { BrowserPolicy = projection };
        var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("MACHINE_CONTROL_NODE") ?? "node");
        start.ArgumentList.Add(Path.GetFullPath("runtime/testing/admission-host.ts"));
        var host = new SharedBrowserHost(start, frame => { if (frame["type"]?.GetValue<string>() == "access.event") journal?.QueueAdmission(frame); }, _ => false, () => { }, grants.Pace.Wake);
        Hosts.Add(host); projection._host = host;
        time ??= TimeProvider.System;
        var origin = time.GetTimestamp();
        grants.Admission.Bind(frame =>
        {
            // TestTime and production TimeProvider have different frequencies.
            var milliseconds = (long)(time.GetElapsedTime(origin).TotalMilliseconds);
            host.Call(new JsonObject { ["method"] = "fixture.time", ["milliseconds"] = milliseconds });
            return host.Call(frame);
        });
        grants.Admission.SetInputReady(true);
        grants.Admission.Notice(0);
        return grants;
    }
    public bool Allows(string scope) => _scopes.Contains(scope) || scope == "browser" && _scopes.Contains("devtools");
    public void Configure(string[] scopes, int? durationSeconds, string[] profileIds)
    {
        if (RequiresProfile && scopes.Length > 0 && !profileIds.All(UsableProfiles.Split(',').Contains)) throw new InvalidOperationException("profile_unavailable");
        _scopes = scopes.ToArray();
    }
    public string UsableProfiles => _host!.UsableProfiles;
    /// A real extension announcement; returns the profile's own identity.
    internal string Connect(bool enabled = true) => _host!.Call(new JsonObject
    {
        ["method"] = "browser.attach",
        ["transportTag"] = Guid.NewGuid().ToString("n"),
        ["extensionId"] = new string('a', 32),
        ["hello"] = new JsonObject
        {
            ["protocolVersion"] = 1,
            ["extensionVersion"] = "fixture",
            ["profile"] = new JsonObject
            { ["protocolVersion"] = 1, ["installationId"] = "00000000-0000-4000-8000-000000000001", ["name"] = "Fixture", ["enabled"] = enabled }
        }
    })["profileId"]!.GetValue<string>();
    public void Stop() => _scopes = [];
    public object Profiles => Array.Empty<object>();
}
