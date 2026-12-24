using System.Text.Json;
using System.Text.Json.Nodes;

namespace MachineControl.Windows;

/// Applies the operator's access commands. One that can enable access waits
/// for the input hooks, and is refused if access was withdrawn meanwhile. One
/// that only reduces access is applied at once and waits for no check.
internal sealed class DesktopOperator(DesktopGrants broker)
{
    /// Status polls and log reads are not a use, and change nothing to publish.
    internal static bool ReadsOnly(string? method) => method is "state" or "update_sync" or "logs.query" or "logs.preview" or
        "logs.location" or "logs.diagnostic" or "logs.export" or "logs.debug";

    internal static bool Reduces(JsonObject command) => command["method"]?.GetValue<string>() switch
    {
        "stop" or "stop_for_update" or "prepare_exit" or "quit" or "pause" or "pause_request" or "pause_surface" or
            "defer_control" or "cancel_control" => true,
        "surface.configure" => command["mode"]?.GetValue<string>() == "off",
        "access_startup" or "locked_use" or "browser_while_locked" or "uac.enable" => command["enabled"]?.GetValue<bool>() != true,
        _ => false
    };

    /// Call as soon as a command arrives. The desktop app asks for a saved choice
    /// at each poll, so `DesktopStartupRestore` decides whether that is a use.
    internal GrantTicket Begin(JsonObject command)
    {
        var ticket = broker.Ticket(command["issuedAt"]?.GetValue<long>());
        var method = command["method"]?.GetValue<string>();
        if (!ReadsOnly(method) && method != "access_startup_restore" && !Reduces(command)) broker.Enter();
        return ticket;
    }

    internal void Apply(JsonObject command, GrantTicket ticket, Action change)
    {
        if (!Reduces(command)) { broker.Grant(ticket, change); return; }
        change();
        broker.Pace.KeepFast(); // The desktop app shows the change.
    }

    /// Returns null for a command that is not about access alone.
    internal object? Run(JsonObject command, GrantTicket ticket)
    {
        string Text(string key) => command[key]!.GetValue<string>();
        int? Seconds() => command["duration"]?.GetValue<int>();
        void Access(Action change) => Apply(command, ticket, change);
        switch (command["method"]?.GetValue<string>())
        {
            case "surface.configure":
                Access(() => broker.ConfigureSurface(Text("surface"), Text("mode"), Seconds() ?? 900,
                    command["lifetime"]?.GetValue<string>() ?? "timed", command["browserProfileIds"]?.Deserialize<string[]>()));
                break;
            case "access_startup": Access(() => broker.ConfigureStartupAccess(command["enabled"]!.GetValue<bool>())); break;
            case "control_notice":
                var noticeSeconds = command["noticeSeconds"]!.GetValue<int>();
                if (noticeSeconds is < 0 or > 60) throw new ArgumentException("Choose a notice countdown between 0 and 60 seconds");
                broker.Admission.Notice(noticeSeconds);
                break;
            case "hold_control": broker.Admission.Hold(Text("intentId")); break;
            case "postpone_control": broker.Admission.Postpone(Text("intentId"), command["duration"]!.GetValue<int>()); break;
            case "approve_control":
            case "continue_control":
                // Before the activity is read again, or this click counts as a takeover.
                broker.Activity.AcknowledgeOperatorInput();
                Access(() => broker.Admission.Approve(Text("intentId"), Seconds() ?? 0));
                break;
            case "start_control":
                broker.Activity.AcknowledgeOperatorInput();
                Access(() => broker.Admission.StartNow(Text("intentId")));
                break;
            case "resume": Access(broker.Resume); break;
            case "resume_surface": Access(() => broker.ResumeSurface(Text("surface"))); break;
            case "pause": Access(() => broker.Pause(Seconds())); break;
            case "pause_request": Access(() => broker.PauseRequest(Text("intentId"), Seconds())); break;
            case "pause_surface": Access(() => broker.PauseSurface(Text("surface"), "manual", Seconds())); break;
            case "defer_control": Access(() => broker.PauseSurface("desktop", "operator_deferral", 60)); break;
            case "cancel_control": Access(() => broker.CancelRequest(Text("intentId"))); break;
            case "stop": broker.Stop("stopped_by_person"); break;
            case "stop_for_update": broker.Stop("update_in_progress"); break;
            case "prepare_exit":
            case "quit": broker.Stop("operator_quit"); break;
            default: return null;
        }
        return new { ok = true };
    }
}
