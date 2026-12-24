using System.IO;
using System.IO.Pipes;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace MachineControl.Windows;

internal sealed class UserHost(string instance, DesktopGrants? grants = null, BrowserRelay? browser = null, DesktopUpdates? updates = null)
{
    private readonly string _generation = Guid.NewGuid().ToString("n");
    private readonly DesktopWork _providerWork = new();
    private string Generation => grants?.Generation ?? _generation;
    internal static readonly string[] Operations =
    [
        "status", "capabilities", "applications", "app.launch", "app.activate", "application.terminate", "windows", "action",
        "snapshot", "screenshot", "invoke", "set.value", "click", "move", "drag", "scroll", "key",
        "key.timeline", "key.delayed_hold",
        "type", "window.state", "runtime.stop", "uac.respond",
    ];

    public async Task RunAsync(CancellationToken cancellationToken)
    {
        RuntimeProfile.ConfigureUser(instance);
        Directory.CreateDirectory(RuntimeProfile.ManagementRoot);
        using var activation = new FileStream(
            Path.Combine(RuntimeProfile.ManagementRoot, "activation.lock"),
            FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.ReadWrite);
        Directory.CreateDirectory(RuntimeProfile.StateRoot);
        // Hold the installation/session lock for the entire lifetime, including
        // gaps between pipe connections. Never terminate a process by PID file.
        using var ownership = new FileStream(
            Path.Combine(RuntimeProfile.StateRoot, "resident.lock"),
            FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
        var pipe = RuntimeProfile.UserPipe(instance, RuntimeProfile.SessionId);
        using var stop = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        using var slots = new SemaphoreSlim(7, 7);
        var calls = new List<Task>();
        NamedPipeServerStream? listener = CreatePipe(pipe, first: true);
        try
        {
            while (!stop.IsCancellationRequested)
            {
                await slots.WaitAsync(stop.Token);
                await listener.WaitForConnectionAsync(stop.Token);
                var connected = listener;
                listener = CreatePipe(pipe, first: false);
                var caller = ClientLabel(connected);
                calls.RemoveAll(task => task.IsCompleted);
                calls.Add(Task.Run(async () =>
                {
                    try { await ServeAsync(connected, caller, stop); }
                    finally { connected.Dispose(); slots.Release(); }
                }, CancellationToken.None));
            }
        }
        finally
        {
            listener?.Dispose();
            stop.Cancel();
            await Task.WhenAll(calls);
            ProviderRouter.Stop();
        }
    }

    private async Task ServeAsync(NamedPipeServerStream server, string caller, CancellationTokenSource stop)
    {
        try
        {
            using var inputTimeout = CancellationTokenSource.CreateLinkedTokenSource(stop.Token);
            inputTimeout.CancelAfter(TimeSpan.FromSeconds(10));
            using var reader = new StreamReader(server, Encoding.UTF8, false, 4096, leaveOpen: true);
            var text = new StringBuilder();
            var character = new char[1];
            while (await reader.ReadAsync(character.AsMemory(), inputTimeout.Token) != 0)
            {
                if (character[0] == '\n') break;
                if (text.Length >= 1024 * 1024) throw new InvalidDataException("Request exceeds 1 MiB");
                text.Append(character[0]);
            }
            if (grants is not null && JsonNode.Parse(text.ToString()) is JsonObject opening && opening["operation"]?.GetValue<string>() == "control.open")
            {
                if (!GetNamedPipeClientProcessId(server.SafePipeHandle, out _)) throw new InvalidDataException("Unknown channel peer");
                await AdmissionChannel.RunAsync(server, reader, opening, grants,
                    (request, fence, cancellation) => ExecuteAsync(request, caller, cancellation, fence), stop.Token,
                    refreshConsole: () => DesktopSafety.RefreshAvailability(grants),
                    preparedUnlockAvailable: () => DesktopLockedUse.Current?.LocallyEnrolled() == true,
                    preparedRenewal: DesktopLockedUse.Current);
                return;
            }
            var request = Contract.ParseRequest(text.ToString());
            grants?.Enter();
            Result result;
            if (grants?.Journal?.Begin(request.Operation, request.RequestId, Generation, GetNamedPipeClientProcessId(server.SafePipeHandle, out var auditPid) ? auditPid : null) == false && request.Operation is not ("grant.revoke" or "runtime.stop"))
                result = Envelope(request) with { ErrorCode = "audit_storage_unavailable", Delivery = "refused", Effect = "refused" };
            else
            {
                try { result = await ExecuteAsync(request, caller, stop.Token); }
                catch (ArgumentException ex) { result = Envelope(request) with { ErrorCode = "invalid_request", Message = ex.Message }; }
            }
            var stopAfterReply = request.Operation == "runtime.stop" && result.Accepted;
            if (grants?.Journal?.Record(result) == false)
                result = result with { Accepted = false, ErrorCode = "audit_storage_unavailable", Uncertainty = "audit_result_not_persisted", RetrySafety = "unsafe" };
            grants?.Record(result);
            using var outputTimeout = CancellationTokenSource.CreateLinkedTokenSource(stop.Token);
            outputTimeout.CancelAfter(TimeSpan.FromSeconds(10));
            await using var writer = new StreamWriter(server, new UTF8Encoding(false), 4096, leaveOpen: true);
            await writer.WriteLineAsync(Contract.Serialize(result).AsMemory(), outputTimeout.Token);
            await writer.FlushAsync(outputTimeout.Token);
            if (stopAfterReply) stop.Cancel();
        }
        catch (Exception ex) when (ex is IOException or JsonException or OperationCanceledException)
        {
            grants?.Journal?.Diagnostic("transport.request", "invalid_or_disconnected_request");
            // Disconnected, malformed or stalled callers do not kill the
            // resident or cause automatic action retries.
        }
    }

    private static string ClientLabel(NamedPipeServerStream pipe)
    {
        if (!GetNamedPipeClientProcessId(pipe.SafePipeHandle, out var id)) return "unknown local caller";
        // A caller label is metadata. Process.ProcessName can enumerate the
        // whole Windows process table and stall pipe acceptance under load.
        return $"local PID {id}";
    }

    [System.Runtime.InteropServices.DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetNamedPipeClientProcessId(Microsoft.Win32.SafeHandles.SafePipeHandle pipe, out uint id);

    internal static NamedPipeServerStream CreatePipe(string name, bool first, int maximumInstances = 8)
    {
        using var identity = WindowsIdentity.GetCurrent();
        var security = new PipeSecurity();
        security.SetAccessRuleProtection(true, false);
        security.AddAccessRule(new PipeAccessRule(identity.User!,
            PipeAccessRights.FullControl, AccessControlType.Allow));
        if (string.Equals(Environment.ProcessPath, DesktopUacNative.Executable, StringComparison.OrdinalIgnoreCase))
            security.AddAccessRule(new PipeAccessRule(new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null),
                PipeAccessRights.ReadWrite, AccessControlType.Allow));
        return NamedPipeServerStreamAcl.Create(name, PipeDirection.InOut, maximumInstances,
            PipeTransmissionMode.Byte, PipeOptions.Asynchronous | (first ? PipeOptions.FirstPipeInstance : PipeOptions.None),
            65536, 65536, security);
    }

    private static IEnumerable<string> AdvertisedOperations() =>
        Operations.Where(operation => operation != "uac.respond" || DesktopUacClient.Enabled);

    /// Unlock operations exist only with covered use enabled and prepared;
    /// native enrollment unlocks at control.accept (explicit session.unlock
    /// is then a no-op), while a controller-key policy prepares explicitly.
    private string[] UnlockOperations()
    {
        if (grants?.PreparedConsole != true || DesktopLockedUse.Current is not { } locked || !DesktopLockedUse.Prepared()) return [];
        return locked.LocallyEnrolled() ? ["session.unlock"] : ["session.unlock.prepare"];
    }

    private Result Envelope(Request request) => new()
    {
        RequestId = request.RequestId!,
        Operation = request.Operation,
        ActualRoute = "windows.user_session/workstation",
        SessionId = (uint)RuntimeProfile.SessionId,
        Generation = grants?.GenerationFor(request.Operation) ?? Generation,
        Delivery = "refused",
        Effect = "refused",
        RetrySafety = "safe_not_dispatched",
    };

    private async Task<Result> ExecuteAsync(Request request, string caller, CancellationToken cancellationToken, ControlOwnership? ownership = null)
    {
        request = request with { ControlOwnership = ownership };
        if (grants is not null) DesktopSafety.RefreshAvailability(grants);
        var admittedGeneration = grants?.GenerationFor(request.Operation) ?? Generation;
        var result = Envelope(request);
        string? OwnershipRefusal() => ownership is null ? null : grants!.Admission.Authorize(ownership.Owner, ownership.Intent, ownership.Session, ownership.Generations);
        if (OwnershipRefusal() is { } ownerDenied) return result with { ErrorCode = ownerDenied };
        if (request.ExpectedGeneration is not null && request.ExpectedGeneration != admittedGeneration)
            return result with { ErrorCode = "stale_generation", Message = "Runtime generation changed" };
        if (!Operations.Contains(request.Operation, StringComparer.Ordinal) &&
            !(updates is not null && request.Operation is "update.check" or "update.status") &&
            !(grants is not null && request.Operation is "grant.request" or "grant.status" or "grant.revoke") &&
            !(grants is not null && request.Operation is "session.unlock.prepare" or "session.unlock") &&
            !(browser is not null && BrowserWire.Operations.Contains(request.Operation, StringComparer.Ordinal)))
            return result with { ErrorCode = "unsupported_operation", Message = "Operation is unavailable in the workstation profile" };
        if (request.SecretPipe is not null || request.CredentialKind is not null)
            return result with { ErrorCode = "profile_refused", Message = "Workstation mode has no credential transport" };
        if (request.Operation is "session.unlock.prepare" or "session.unlock" && DesktopLockedUse.Current is { } lockedUse)
            return await _providerWork.RunAsync(request, admittedGeneration,
                token => request.Operation == "session.unlock" ? lockedUse.UnlockAsync(request, admittedGeneration, token)
                    : Task.FromResult(lockedUse.Prepare(request, admittedGeneration, token)), cancellationToken,
                deadline: request.Operation == "session.unlock" ? TimeSpan.FromSeconds(70) : null);
        if (updates is not null && request.Operation is "update.check" or "update.status")
        {
            try
            {
                return result with
                {
                    Accepted = true,
                    Delivery = "confirmed",
                    Effect = "not_applicable",
                    Data = updates.Request(request.Operation == "update.check")
                };
            }
            catch (InvalidOperationException ex)
            { return result with { ErrorCode = "update_unavailable", Message = ex.Message }; }
        }
        if (grants is not null)
        {
            DesktopSafety.RefreshAvailability(grants);
            if (request.Operation == "grant.revoke")
            {
                var (revoked, retained) = grants.RevokeFromCaller();
                var data = System.Text.Json.JsonSerializer.SerializeToNode(grants.DeploymentState())!.AsObject();
                data["revoked"] = revoked;
                if (retained) data["retained"] = "person_armed";
                return Envelope(request) with { Accepted = true, Delivery = "confirmed", Effect = "not_applicable", Data = data };
            }
            if (request.Operation is "grant.status")
                return Envelope(request) with { Accepted = true, Delivery = "confirmed", Effect = "not_applicable", Data = grants.DeploymentState() };
            if (request.Operation == "grant.request")
            {
                var reply = await grants.RequestAsync(request, caller).WaitAsync(cancellationToken);
                return Envelope(request) with
                {
                    Accepted = reply.Accepted,
                    ErrorCode = reply.ErrorCode,
                    Delivery = reply.Accepted ? "confirmed" : "refused",
                    Effect = "not_applicable",
                    Data = reply.Data
                };
            }
        }
        if (request.Operation == "runtime.stop")
            return request.ExpectedGeneration == Generation
                ? result with { Accepted = true, Delivery = "confirmed", Effect = "pending", RetrySafety = "not_needed" }
                : result with { ErrorCode = "generation_required", Message = "Stopping requires the observed runtime generation" };

        string? desktop = null;
        try { desktop = DesktopController.GetInputDesktopName(); }
        catch (System.ComponentModel.Win32Exception) { }
        var ready = DesktopSafety.Ready();
        if (request.Operation is "status" or "capabilities")
        {
            object data = request.Operation == "status"
                ? new
                {
                    profile = "workstation",
                    instance,
                    ready,
                    integrityRid = DesktopController.GetIntegrityRid(),
                    isLocalSystem = false,
                    processId = Environment.ProcessId,
                    protocol = Contract.Schema,
                    approvalRequired = grants is not null,
                    desktopProduct = grants is not null,
                    controlSessionRequired = grants is not null,
                    artifactRoot = RuntimeProfile.ArtifactRoot,
                    // Tactical 159 decision 8: common projection on every platform.
                    desktopState = NativeMethods.WTSGetActiveConsoleSessionId() == (uint)RuntimeProfile.SessionId
                        ? SessionStateInspector.DesktopState((uint)RuntimeProfile.SessionId) : "no_session",
                    deployment = grants?.DeploymentState(),
                    lockedUse = DesktopLockedUse.Current?.State(),
                    admission = grants?.SurfaceModes(),
                }
                : new
                {
                    profile = "workstation",
                    // Advertise only what current policy and preparation admit.
                    operations = grants is null ? Operations : [.. AdvertisedOperations(), .. BrowserWire.Operations, "grant.status", "grant.revoke", .. UnlockOperations(), .. (updates is null ? Array.Empty<string>() : new[] { "update.check", "update.status" })],
                    browser = browser?.State,
                    authorization = grants is null ? "component_owner" : "surface_task_ownership",
                    controlSession = grants is null ? null : new { schema = AccessAdmission.Schema, required = true },
                    providers = ProviderRouter.DescribeUser(),
                    serviceOperations = Array.Empty<string>(),
                    protectedDesktop = DesktopUacClient.State(),
                    lockedUse = DesktopLockedUse.Current?.State(),
                    sessionRequirement = DesktopUacClient.Enabled ? "same active unlocked console; Default or stock English UAC consent" : "active unlocked console Default desktop",
                    knownOmissions = DesktopUacClient.Enabled ? new[] { "UAC credential prompts", "localized UAC responses", "ordinary lock/login UI", "RDP and other user sessions" }
                        : new[] { "elevated applications", "UAC", "ordinary lock/login UI", "RDP and other user sessions" },
                };
            return result with
            {
                Accepted = true,
                Desktop = desktop,
                SessionLocked = SessionStateInspector.IsLocked((uint)RuntimeProfile.SessionId),
                Delivery = "confirmed",
                Effect = "not_applicable",
                RetrySafety = "not_needed",
                Data = data,
            };
        }
        if (browser is not null && BrowserWire.Operations.Contains(request.Operation, StringComparer.Ordinal))
        {
            if (request.Operation != "browser.profiles" && grants?.Authorize(request, request.ExpectedGeneration) is { } denied)
                return Envelope(request) with { ErrorCode = denied, Data = DesktopGrants.RefusalData(request.Operation, denied) };
            return await browser.ExecuteAsync(request, Envelope(request), cancellationToken, ownership is not null);
        }
        // Report disabled access or required task negotiation before physical
        // unavailability. The worker rechecks the same authority before effects.
        if (grants?.Authorize(request, admittedGeneration) is { } accessDenied)
            return result with
            {
                ErrorCode = accessDenied,
                Message = "Desktop access refused before dispatch",
                Data = DesktopGrants.RefusalData(request.Operation, accessDenied)
            };
        if (!ready)
            return result with { ErrorCode = "desktop_unavailable", Message = "The active unlocked user desktop is unavailable" };
        return await _providerWork.RunAsync(request, admittedGeneration, async token =>
        {
            var generation = admittedGeneration;
            token.ThrowIfCancellationRequested();
            if (grants is not null) DesktopSafety.RefreshAvailability(grants);
            var refusal = OwnershipRefusal() ?? grants?.Authorize(request, generation);
            if (refusal is not null) return Envelope(request) with
            {
                ErrorCode = refusal,
                Message = "Desktop access refused before dispatch",
                Data = DesktopGrants.RefusalData(request.Operation, refusal)
            };
            if (grants is not null && DesktopUacPolicy.Operations.Contains(request.Operation, StringComparer.Ordinal) && DesktopUacClient.Enabled)
                return await DesktopUacClient.ExecuteAsync(request, generation, grants, token);
            if (request.Operation == "uac.respond") return Envelope(request) with { ErrorCode = "uac_access_disabled" };
            return await ProviderRouter.ExecuteAsync(request with { ControlOwnership = ownership }, generation, token);
        }, cancellationToken);
    }
}
