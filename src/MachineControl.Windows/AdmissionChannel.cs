using System.IO;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace MachineControl.Windows;

/// Connection ownership under the existing same-user workstation grant profile.
/// No public owner label, session identifier or request ID supplies authority.
internal static class AdmissionChannel
{
    internal const string Schema = "machine-control-admission-channel/v2";
    internal static async Task RunAsync(Stream stream, StreamReader reader, JsonObject open,
        DesktopGrants grants, Func<Request, ControlOwnership, CancellationToken, Task<Result>> dispatch,
        CancellationToken stop, Func<bool>? preparedUnlockAvailable = null,
        IPreparedRenewal? preparedRenewal = null)
    {
        var owner = Guid.NewGuid().ToString("n");
        var admission = grants.Admission;
        string? intentId = null;
        string? initialSession = null;
        bool? startedLocked = null;
        var prepared = false;
        var plainDesktop = false;
        // A prepared owner whose task started locked is unlocked once, at
        // control.accept. Its dispatches wait for that outcome.
        Task<Result>? consoleUnlock = null;
        using var lifetime = CancellationTokenSource.CreateLinkedTokenSource(stop);
        using var writes = new SemaphoreSlim(1, 1);
        await using var writer = new StreamWriter(stream, new UTF8Encoding(false), 4096, leaveOpen: true);
        object? activeAction = null;
        var actions = new List<Task>();
        var order = new AdmissionRequestOrder();
        // The request a channel-level refusal answers; null for an unreadable frame.
        string? current = open["requestId"] is JsonValue openId && openId.TryGetValue<string>(out var openText) ? openText : null;
        async Task Reply(string? id, object? data = null, string? error = null, object? completedAction = null)
        {
            await writes.WaitAsync(lifetime.Token);
            try
            {
                using var timeout = CancellationTokenSource.CreateLinkedTokenSource(lifetime.Token);
                timeout.CancelAfter(TimeSpan.FromSeconds(5));
                if (data is not null)
                {
                    var projection = JsonSerializer.SerializeToNode(data, Contract.Json)?.AsObject();
                    if (projection?["schema"]?.GetValue<string>() == AccessAdmission.Schema)
                    {
                        projection["requestSequencing"] = "strict";
                        // The protected guardian has a separate hard deadline.
                        // Advertise renewal only when the bound service and
                        // guardian can acknowledge an extension (Tactical 160).
                        if (prepared && startedLocked != false && preparedRenewal?.Supported(owner) != true) projection.Remove("renewal");
                        if (consoleUnlock is { } unlock)
                            projection["consoleUnlock"] = !unlock.IsCompleted ? new JsonObject { ["state"] = "unlocking" }
                                : unlock.IsCompletedSuccessfully && unlock.Result.Accepted ? new JsonObject { ["state"] = "unlocked" }
                                : new JsonObject { ["state"] = "failed", ["errorCode"] = unlock.IsCompletedSuccessfully ? unlock.Result.ErrorCode : "console_unlock_interrupted" };
                        data = projection;
                    }
                }
                // A client may see these bytes before FlushAsync's continuation
                // (and its containing Task) finishes. Provider work has ended;
                // release occupancy before making its result visible.
                if (completedAction is not null) Interlocked.CompareExchange(ref activeAction, null, completedAction);
                // The channel envelope always carries errorCode and data,
                // explicitly null when absent (admission-channel-v2 reply).
                var envelope = new JsonObject
                {
                    ["schema"] = Schema,
                    ["requestId"] = id,
                    ["accepted"] = error is null,
                    ["errorCode"] = error,
                    ["data"] = data is null ? null : JsonSerializer.SerializeToNode(data, Contract.Json)
                };
                await writer.WriteLineAsync(envelope.ToJsonString().AsMemory(), timeout.Token);
                await writer.FlushAsync(timeout.Token);
            }
            finally { writes.Release(); }
        }
        try
        {
            grants.Enter();
            Keys(open, ["operation", "schema", "requestId", "reason", "surfaces", "profileIds", "operations", "durationSeconds", "waitSeconds", "claimId", "requestSequence", "preparedConsole"]);
            if (!order.Accept(open)) throw new ArgumentException("invalid_request_sequence");
            if (open["schema"]?.GetValue<string>() != AccessAdmission.Schema) throw new ArgumentException("unsupported_admission_schema");
            var surfaces = open["surfaces"]?.Deserialize<string[]>() ?? [];
            if (surfaces.Length is < 1 or > 2 || surfaces.Distinct().Count() != surfaces.Length || surfaces.Any(s => s is not ("desktop" or "browser"))) throw new ArgumentException("invalid_admission_surfaces");
            var scopes = DesktopGrants.SupportedScopes.Where(scope => surfaces.Contains(DesktopGrants.SurfaceFor(scope))).ToArray();
            var profileIds = open["profileIds"]?.Deserialize<string[]>() ?? [];
            if (surfaces.Contains("browser") && profileIds.Length == 0) throw new ArgumentException("exact_browser_profile_required");
            if (!surfaces.Contains("browser") && profileIds.Length > 0) throw new ArgumentException("invalid_browser_profiles");
            var operations = open["operations"]?.Deserialize<string[]>();
            if (operations is not null && (operations.Length is < 1 or > 64 || operations.Distinct().Count() != operations.Length ||
                operations.Any(op => DesktopGrants.ScopeFor(op) is not { } scope || !scopes.Contains(scope)))) throw new ArgumentException("invalid_admission_operations");
            if (grants.Journal?.Available == false) throw new InvalidOperationException("audit_storage_unavailable");
            // Agents request a prepared console for every Desktop owner. The
            // flag is a no-op for Browser-only work and for an unlocked console.
            var desktop = surfaces.Contains("desktop");
            prepared = open["preparedConsole"]?.GetValue<bool>() == true && desktop;
            var initial = grants.Decide(() =>
            {
                // Only a Desktop request on a locked console refuses here; a
                // transiently unready console or locked Browser-only work queues.
                if (desktop && grants.ConsoleLocked && !prepared) throw new InvalidOperationException("prepared_console_required");
                if (desktop && grants.ConsoleLocked && !grants.PreparedConsole) throw new InvalidOperationException("prepared_console_unavailable");
                // The shared host classifies impact from this enforced operation
                // set. Callers cannot assert that arbitrary effects are background.
                var submitted = admission.Submit(owner, Required(open, "requestId").GetValue<string>(), surfaces,
                    Required(open, "waitSeconds").GetValue<int>(), Required(open, "durationSeconds").GetValue<int>(),
                    Required(open, "reason").GetValue<string>(),
                    profileIds, operations);
                intentId = JsonSerializer.SerializeToElement(submitted).GetProperty("intentId").GetString()!;
                // A plain Desktop owner admitted while unlocked must pause, not be
                // offered a locked desktop, while its intent remains live.
                if (desktop && !prepared) { grants.TrackPlainDesktop(intentId, true); plainDesktop = true; }
                return submitted;
            });
            await Reply(Required(open, "requestId").GetValue<string>(), initial);
            while (!lifetime.IsCancellationRequested)
            {
                using var timeout = CancellationTokenSource.CreateLinkedTokenSource(lifetime.Token);
                timeout.CancelAfter(TimeSpan.FromSeconds(65));
                var line = await ReadLine(reader, timeout.Token);
                if (line is null) break;
                if (actions.Any(task => task.IsFaulted)) throw new IOException("Admission response failed");
                actions.RemoveAll(task => task.IsCompletedSuccessfully);
                current = null;
                var request = JsonNode.Parse(line) as JsonObject ?? throw new ArgumentException("invalid_admission_request");
                var id = request["requestId"] is JsonValue requestId && requestId.TryGetValue<string>(out var requestText) ? requestText : "";
                current = id.Length == 0 ? null : id;
                // An ordering violation answers the offending frame, then closes.
                if (!order.Accept(request)) throw new ArgumentException("invalid_request_sequence");
                try
                {
                    var operation = request["operation"]?.GetValue<string>() ?? "";
                    // Ending a task never waits for the input hooks.
                    if (operation == "control.cancel") grants.Pace.KeepFast(); else grants.Enter();
                    Keys(request, operation == "control.accept" ? ["operation", "requestId", "offerGeneration", "requestSequence"] :
                        operation == "control.renew" ? ["operation", "requestId", "sessionId", "resourceGenerations", "durationSeconds", "requestSequence"] :
                        operation == "control.dispatch" ? ["operation", "requestId", "sessionId", "resourceGenerations", "request", "requestSequence"] : ["operation", "requestId", "requestSequence"]);
                    switch (operation)
                    {
                        case "control.status":
                        case "control.heartbeat":
                            await Reply(id, grants.Decide(() => admission.Inspect(owner, intentId!, operation == "control.heartbeat"))); break;
                        case "control.accept":
                            object accepted;
                            var unlockNow = false;
                            lock (grants.Gate)
                            {
                                grants.Observe();
                                var initialLock = grants.TaskStartLocked;
                                accepted = admission.Accept(owner, intentId!, Required(request, "offerGeneration").GetValue<long>());
                                var session = JsonSerializer.SerializeToElement(accepted, Contract.Json).GetProperty("sessionId").GetString();
                                if (initialSession != session)
                                {
                                    initialSession = session; startedLocked = initialLock;
                                    unlockNow = prepared && initialLock == true && preparedUnlockAvailable?.Invoke() == true;
                                }
                            }
                            if (unlockNow)
                            {
                                // Same credential, guardian and cover path as an explicit
                                // session.unlock, started here so the accepted owner is
                                // usable without a separate unlock dispatch.
                                var view = JsonSerializer.SerializeToElement(accepted, Contract.Json);
                                var unlockFence = new ControlOwnership(owner, intentId!, view.GetProperty("sessionId").GetString()!,
                                    view.GetProperty("resourceGenerations").Deserialize<Dictionary<string, long>>()!, true);
                                var unlockRequest = new Request { Operation = "session.unlock", RequestId = "accept-" + id };
                                consoleUnlock = Task.Run(async () =>
                                {
                                    var result = await dispatch(unlockRequest, unlockFence, lifetime.Token);
                                    grants.Journal?.Record(result);
                                    return result;
                                }, lifetime.Token);
                                actions.Add(consoleUnlock);
                            }
                            await Reply(id, accepted); break;
                        case "control.renew":
                            // Renewal preserves the owner fence and performs no
                            // provider work. It must progress during a long action.
                            var seconds = Required(request, "durationSeconds").GetValue<int>();
                            if (seconds is < 1 or > 900) throw new ArgumentException("invalid_renewal_duration");
                            var renewSession = Required(request, "sessionId").GetValue<string>();
                            var renewGenerations = Required(request, "resourceGenerations").Deserialize<Dictionary<string, long>>()!;
                            if (prepared && startedLocked != false)
                            {
                                // A locked-origin owner commits only after its
                                // guardian acknowledged the same finite extension.
                                // A refusal leaves the original deadline in force.
                                if (preparedRenewal?.Supported(owner) != true) throw new InvalidOperationException("control_renewal_unavailable");
                                var stale = grants.Decide(() => admission.Authorize(owner, intentId!, renewSession, renewGenerations));
                                if (stale is not null) throw new InvalidOperationException(stale);
                                if (!await preparedRenewal!.ExtendAsync(owner, seconds, lifetime.Token)) throw new InvalidOperationException("control_renewal_unavailable");
                            }
                            // Read again: the guardian may have taken seconds, and
                            // the console may have changed hands meanwhile.
                            await Reply(id, grants.Decide(() => admission.Renew(owner, intentId!, renewSession, renewGenerations, seconds)));
                            break;
                        case "control.cancel":
                            admission.Cancel(owner, intentId!); await Reply(id, admission.Inspect(owner, intentId!)); break;
                        case "control.dispatch":
                            if (Volatile.Read(ref activeAction) is not null) throw new InvalidOperationException("control_action_in_progress");
                            if (actions.Count >= 128) throw new InvalidOperationException("control_response_capacity");
                            var fence = new ControlOwnership(owner, intentId!, Required(request, "sessionId").GetValue<string>(),
                                Required(request, "resourceGenerations").Deserialize<Dictionary<string, long>>()!, startedLocked);
                            var effect = Contract.ParseRequest(Required(request, "request").ToJsonString()) with { RequestId = id };
                            var denied = grants.Decide(() => admission.Authorize(owner, intentId!, fence.Session, fence.Generations, effect.Operation));
                            if (denied is not null) throw new InvalidOperationException(denied);
                            var scope = DesktopGrants.ScopeFor(effect.Operation);
                            if (effect.Operation is not ("capabilities" or "browser.profiles") && (scope is null || !scopes.Contains(scope))) throw new InvalidOperationException("operation_not_permitted_by_control_channel");
                            if (operations is not null && effect.Operation is not ("capabilities" or "browser.profiles") && !operations.Contains(effect.Operation)) throw new InvalidOperationException("operation_not_permitted_by_control_channel");
                            if (effect.Operation is "session.unlock.prepare" or "session.unlock" && !prepared) throw new InvalidOperationException("prepared_console_required");
                            if (effect.Operation is "session.unlock.prepare" or "session.unlock" && fence.StartedLocked != true) throw new InvalidOperationException("task_did_not_start_locked");
                            var pendingUnlock = consoleUnlock;
                            var actionToken = new object();
                            if (Interlocked.CompareExchange(ref activeAction, actionToken, null) is not null) throw new InvalidOperationException("control_action_in_progress");
                            actions.Add(Task.Run(async () =>
                            {
                                try
                                {
                                    if (pendingUnlock is not null)
                                    {
                                        var unlocked = await pendingUnlock;
                                        // The accept already unlocked: an explicit unlock is an
                                        // idempotent no-op; other work runs only once unlocked.
                                        if (effect.Operation == "session.unlock")
                                        {
                                            await Reply(id, unlocked with
                                            {
                                                RequestId = id,
                                                Operation = effect.Operation,
                                                Delivery = unlocked.Accepted ? "not_applicable" : unlocked.Delivery,
                                                Effect = unlocked.Accepted ? "no_effect" : unlocked.Effect,
                                                RetrySafety = unlocked.Accepted ? "not_needed" : unlocked.RetrySafety,
                                                Data = new { alreadyUnlocked = unlocked.Accepted, unlockedAt = "control.accept" }
                                            }, completedAction: actionToken);
                                            return;
                                        }
                                        if (!unlocked.Accepted)
                                        {
                                            await Reply(id, error: unlocked.ErrorCode ?? "console_unlock_failed", completedAction: actionToken);
                                            return;
                                        }
                                    }
                                    var result = await dispatch(effect, fence, lifetime.Token);
                                    var stale = admission.Authorize(owner, intentId!, fence.Session, fence.Generations);
                                    if (stale is not null) result = result with { Accepted = false, ErrorCode = stale, Uncertainty = "interrupted_after_possible_dispatch", RetrySafety = "unsafe" };
                                    if (grants.Journal?.Record(result) == false) result = result with { Accepted = false, ErrorCode = "audit_storage_unavailable", Uncertainty = "audit_result_not_persisted" };
                                    await Reply(id, result, completedAction: actionToken);
                                }
                                catch (Exception ex) when (ex is ArgumentException or InvalidOperationException) { await Reply(id, error: ex.Message, completedAction: actionToken); }
                                finally { Interlocked.CompareExchange(ref activeAction, null, actionToken); }
                            }, lifetime.Token));
                            break;
                        default: throw new ArgumentException("unsupported_admission_operation");
                    }
                }
                catch (Exception ex) when (ex is ArgumentException or InvalidOperationException or JsonException) { await Reply(id, error: ex.Message); }
            }
        }
        catch (Exception ex) when (ex is ArgumentException or InvalidOperationException or JsonException or InvalidDataException)
        {
            // Failed opens, ordering violations and unreadable frames close
            // the channel after one refusal in the channel schema.
            await Reply(current, error: ex is JsonException or InvalidDataException ? "invalid_admission_request" : ex.Message);
        }
        finally
        {
            if (plainDesktop) grants.TrackPlainDesktop(intentId!, false);
            admission.Disconnect(owner); lifetime.Cancel();
            try { await Task.WhenAll(actions); } catch (OperationCanceledException) { } catch (IOException) { }
        }
    }
    private static JsonNode Required(JsonObject value, string key) => value[key] ?? throw new ArgumentException("invalid_admission_request");
    private static void Keys(JsonObject request, string[] allowed)
    {
        if (request.Any(p => !allowed.Contains(p.Key))) throw new ArgumentException("invalid_admission_request");
    }
    private static async Task<string?> ReadLine(StreamReader reader, CancellationToken stop)
    {
        var text = new StringBuilder(); var character = new char[1];
        while (await reader.ReadAsync(character.AsMemory(), stop) != 0)
        {
            if (character[0] == '\n') return text.ToString();
            if (text.Length >= 65536) throw new InvalidDataException("Admission frame exceeds 64 KiB");
            text.Append(character[0]);
        }
        if (text.Length != 0) throw new InvalidDataException("Incomplete admission frame");
        return null;
    }
}

/// Strict ordered mode uses constant memory for the entire bounded connection.
internal sealed class AdmissionRequestOrder
{
    private long? _sequence;
    private readonly HashSet<string> _seen = [];
    internal bool Accept(JsonObject request)
    {
        if (request["requestId"] is not JsonValue identifier || !identifier.TryGetValue<string>(out var id) || id.Length is < 1 or > 80) return false;
        if (_sequence is not null || request.ContainsKey("requestSequence"))
        {
            if (request["requestSequence"] is not JsonValue number || !number.TryGetValue<long>(out var supplied) ||
                supplied <= 0 || _sequence == long.MaxValue || supplied != (_sequence ?? 0) + 1) return false;
            _sequence = supplied; _seen.Clear(); return true;
        }
        return _seen.Count < 4096 && _seen.Add(id);
    }
}
