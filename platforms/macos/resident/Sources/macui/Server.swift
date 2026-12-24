import AppKit
import ApplicationServices
import Darwin
import Foundation

/// Resident endpoints must not survive in restarted apps or tool children.
func closeOnExec(_ descriptor: Int32) throws {
    let flags = fcntl(descriptor, F_GETFD)
    guard flags >= 0, fcntl(descriptor, F_SETFD, flags | FD_CLOEXEC) == 0 else {
        throw MacUIError.action("Unable to protect Unix socket from inheritance")
    }
}

func residentSocket() throws -> Int32 {
    let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
    guard descriptor >= 0 else { throw MacUIError.action("Unable to create Unix socket") }
    do { try closeOnExec(descriptor) }
    catch { Darwin.close(descriptor); throw error }
    return descriptor
}

/// Replaces non-finite numbers, which JSONSerialization rejects by raising
/// an Objective-C exception that would abort the resident. Accessibility
/// providers can report NaN or infinite frames and values.
func jsonSafe(_ value: Any) -> Any {
    switch value {
    case let dictionary as [String: Any]:
        return dictionary.mapValues(jsonSafe)
    case let array as [Any]:
        return array.map(jsonSafe)
    case let number as NSNumber where CFNumberIsFloatType(number):
        return number.doubleValue.isFinite ? number : NSNull()
    case let number as Double:
        return number.isFinite ? number : NSNull()
    case let number as CGFloat:
        return number.isFinite ? number : NSNull()
    case let number as Float:
        return number.isFinite ? number : NSNull()
    default:
        return value
    }
}

func encodeJSONLine(_ object: [String: Any]) throws -> Data {
    let safe = JSONSerialization.isValidJSONObject(object) ? object : jsonSafe(object)
    var data = try JSONSerialization.data(withJSONObject: safe,
                                           options: [.sortedKeys])
    data.append(0x0a)
    return data
}

func unixAddress(_ path: String) throws -> (sockaddr_un, socklen_t) {
    let bytes = Array(path.utf8CString)
    var address = sockaddr_un()
    guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else {
        throw MacUIError.usage("Unix socket path is too long")
    }
    address.sun_family = sa_family_t(AF_UNIX)
    withUnsafeMutableBytes(of: &address.sun_path) { destination in
        bytes.withUnsafeBytes { source in
            destination.copyBytes(from: source)
        }
    }
    let length = socklen_t(MemoryLayout<sa_family_t>.size + bytes.count)
    return (address, length)
}

func withSockAddr<T>(_ address: inout sockaddr_un, length: socklen_t,
                     _ body: (UnsafePointer<sockaddr>, socklen_t) throws -> T) rethrows -> T {
    try withUnsafePointer(to: &address) {
        try $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            try body($0, length)
        }
    }
}

func readSocket(_ descriptor: Int32, limit: Int = 1_048_576) throws -> Data {
    var result = Data()
    var buffer = [UInt8](repeating: 0, count: 16_384)
    while result.count < limit {
        let count = Darwin.read(descriptor, &buffer, buffer.count)
        if count == 0 { break }
        if count < 0 {
            if errno == EINTR { continue }
            throw MacUIError.action("Socket read failed: \(String(cString: strerror(errno)))")
        }
        result.append(buffer, count: count)
        if result.last == 0x0a { break }
    }
    guard result.count < limit else {
        throw MacUIError.usage("Request exceeded \(limit) bytes")
    }
    return result
}

func writeSocket(_ descriptor: Int32, data: Data) throws {
    try data.withUnsafeBytes { rawBuffer in
        guard var pointer = rawBuffer.baseAddress else { return }
        var remaining = rawBuffer.count
        while remaining > 0 {
            let count = Darwin.write(descriptor, pointer, remaining)
            if count < 0 {
                if errno == EINTR { continue }
                throw MacUIError.action("Socket write failed: \(String(cString: strerror(errno)))")
            }
            remaining -= count
            pointer = pointer.advanced(by: count)
        }
    }
}

/// Main-queue authority coordinator with one serial native provider slot.
/// Requests may remain open for native work or a person's approval.
final class ResidentServer {
    let socketPath: String
    let service: ResidentService
    let broker: GrantBroker
    let updates = DesktopUpdates()
    let activity = PhysicalAvailability()
    /// Opt-in Only verified callers (Tactical 161); off by default.
    lazy var callerGate = CallerVerificationGate(directory:(socketPath as NSString).deletingLastPathComponent)
    var presentationStatus: () -> [String:Any] = { [:] }
    let nativeProvider: NativeProviderExecutor
    func referencedProcess(_ reference: String) -> pid_t? { nativeProvider.referenceOwners[reference] }
    var noticeSeconds = 10.0 { didSet { broker.admission.reconfigureNotice(noticeSeconds) } }
    var coveredActivation: ((AdmissionChannel, [String:Any]) throws -> Void)?
    enum CoveredPreparation { case ready, waiting, refused(String) }
    var coveredPreparationTimeout = 20.0
    lazy var coveredPreparation: (AdmissionChannel) -> CoveredPreparation = { [weak self] channel in
        guard let self, let id = channel.coveredSessionID,
              self.lockedUse.lease?.id == id else { return .refused("locked_use_interrupted") }
        if self.lockedUse.phase == "active" { return .ready }
        if ["waiting_for_lock", "unlocking"].contains(self.lockedUse.phase) { return .waiting }
        return .refused("locked_use_interrupted")
    }
    var controlledProvider: (([String:Any]) -> [String:Any])?
    var outerRecoveryFactory: (OuterClaimBinding) -> OuterRecovery = {
        OuterRecovery(binding:$0, input:OuterRecovery.emitNative)
    }
    private var channels: [Int32:AdmissionChannel] = [:]
    var notice: AdmissionNotice?
    private var handshakes: [Int32:RequestHandshake] = [:]
    private var replies: [UUID:SocketReply] = [:]
    func callerSummary(for intent: String) -> String {
        guard let channel = channels.values.first(where:{ $0.intentID == intent }) else { return "Local process" }
        return channel.caller.summary
    }
    func callerAssurance(for intent: String) -> String {
        guard let host = channels.values.first(where:{ $0.intentID == intent })?.verifiedHost else {
            return "Same-user caller; identity unverified."
        }
        return "Started from \(host.name), an approved app; not a sandbox."
    }
    /// Enabling the mode ends connections admitted without verification, and
    /// removing an approval ends connections it admitted.
    func callerVerificationChanged() {
        for channel in Array(channels.values) {
            if let host = channel.verifiedHost {
                if callerGate.store.enforced && !callerGate.stillApproved(host) { channel.close() }
            } else if callerGate.store.enforced { channel.close() }
        }
    }
    func callerRefusal(_ request: [String:Any], reason: String, host: CallerHost?) -> [String:Any] {
        let message: String
        switch reason {
        case "unapproved_host": message = "Ask the operator to approve \(host?.name ?? "the calling app") in Machine Control"
        case "unsigned_host": message = "The calling app has no verifiable publisher and cannot be approved"
        case "detached": message = "The caller was not started from an app; background processes cannot pass"
        case "peer_not_machine_control": message = "Connect through Machine Control's own installed client"
        case "verification_unsupported": message = "This Machine Control build cannot verify callers"
        default: message = "Machine Control could not verify this caller"
        }
        var result = service.refusal(request, code:"caller_not_verified", message:message,
                                     data:callerGate.refusalData(reason:reason, host:host))
        result["retrySafety"] = "safe_not_dispatched"
        return result
    }
    var admissionPresentation: [String:Any] {
        var status = broker.admission.status
        if let requests = status["requests"] as? [[String:Any]] {
            status["requests"] = requests.map { request -> [String:Any] in
                var result = request
                let id = request["intentId"] as? String ?? ""
                result["caller"] = callerSummary(for:id)
                return result
            }
        }
        // The policy treats a sleeping input tap as not ready, so that nothing
        // is admitted without a running one. That is not a fault to show.
        if activity.enabled, status["humanInputReady"] != nil {
            status["humanInputReady"] = activity.displayedReady(broker.admission.inputReady)
        }
        return status
    }
    func approveTask(_ intent: String, seconds: Int = 0) throws {
        guard (0...28800).contains(seconds) else { throw MacUIError.usage("Choose a valid delay") }
        activity.acknowledgeCurrentActivity()
        try broker.admission.approve(intent, seconds: seconds)
        refreshAdmission()
    }
    func configureAccessPreferences(_ value: [String: Any]) throws {
        let normalized = try broker.admission.preferences(value)
        preferences.set(normalized, forKey: "machineControl.accessPreferences.v1")
    }
    func restoreAccessPreferences() {
        if let value = preferences.dictionary(forKey: "machineControl.accessPreferences.v1") {
            do { try broker.admission.preferences(value) }
            catch {
                if let failure = error as? SharedPolicyError, failure.code.hasPrefix("invalid_") { preferences.removeObject(forKey:"machineControl.accessPreferences.v1") }
                revoke(reason:"access_preferences_restore_failed"); broker.journal?.diagnostic("access.preferences", code:"restore_failed")
            }
        } else { broker.admission.reconfigureNotice(noticeSeconds) }
    }
    func startNow(_ intent: String) throws {
        activity.acknowledgeCurrentActivity()
        try broker.admission.startNow(intent)
        refreshAdmission()
    }
    func cancelFromOperator(_ intent: String) throws {
        guard let channel = channels.values.first(where:{ $0.intentID == intent }) else { throw MacUIError.action("stale_activation_notice") }
        try broker.admission.cancel(owner:channel.owner, id:intent)
    }
    func removeChannel(_ descriptor: Int32) { channels.removeValue(forKey:descriptor) }
    func refreshAdmission() { keepFast(); tick() }
    lazy var preparedConsoleReady: () -> Bool = { [weak self] in self?.lockedUse.enabled == true }
    lazy var admittedPreparedRouteReady: () -> Bool = { [weak self] in self?.lockedUse.admittedRouteReady == true }
    func activateCovered(_ channel: AdmissionChannel, view: [String:Any]) throws {
        if let coveredActivation { try coveredActivation(channel, view); return }
        guard service.observedDesktopState == "locked" else { return }
        if browserWhileLockedEnabled && channel.scopes.isSubset(of: GrantBroker.browserScopes) {
            // Browser-native operations do not need a temporarily unlocked
            // console, even when the desktop helper is also prepared.
            return
        }
        guard channel.scopes.contains(.control) else { throw MacUIError.action("locked_control_scope_required") }
        var pair: [Int32] = [-1, -1]
        guard socketpair(AF_UNIX, SOCK_STREAM, 0, &pair) == 0 else { throw MacUIError.action("control_transport_unavailable") }
        do {
            try closeOnExec(pair[0]); try closeOnExec(pair[1])
            let covered = try lockedUse.begin(["operation":"session.control", "requestId":UUID().uuidString,
                "durationSeconds":max(1, Int(view["activeRemainingSeconds"] as? Double ?? 1))], owner:pair[0])
            channel.coveredOwner = pair[1]
            channel.coveredSessionID = (covered["data"] as? [String:Any])?["controlSessionId"] as? String
            guard channel.coveredSessionID != nil else { throw MacUIError.action("covered_owner_missing") }
        } catch { Darwin.close(pair[0]); Darwin.close(pair[1]); throw error }
    }
    func dispatchControlled(_ channel: AdmissionChannel, action original: [String:Any], session: String,
                            generations: [String:Int], preparationDeadline:TimeInterval? = nil,
                            completion: @escaping ([String:Any]) -> Void) {
        var action = original
        let operation = action["operation"] as? String ?? ""
        if operation.hasPrefix("outer.") {
            guard let outer = channel.outer else {
                completion(service.refusal(action, code:"outer_binding_required", message:"Outer recovery requires an exact borrowed VM claim")); return
            }
            guard broker.journal?.begin(action, caller:channel.caller) != false else {
                completion(service.refusal(action, code:"audit_storage_unavailable", message:"Audit storage unavailable")); return
            }
            outer.fence = { [weak self, weak channel] in
                guard let self, let channel else { throw MacUIError.action("owner_disconnected") }
                self.refreshAdmission()
                if let refusal = self.broker.admission.authorize(owner:channel.owner, id:channel.intentID, session:session, generations:generations, operation:operation) { throw MacUIError.action(refusal) }
                if let refusal = self.service.inputCancellation() { throw MacUIError.action(refusal) }
            }
            do {
                let data: [String:Any]
                switch operation {
                case "outer.prepare": data = try outer.prepare()
                case "outer.begin": try outer.begin(action); data = ["delivery":"confirmed", "effect":"unverifiable"]
                case "outer.step": try outer.step(action); data = ["delivery":"confirmed", "effect":"unverifiable"]
                default: throw MacUIError.usage("unsupported_outer_operation")
                }
                try outer.fence()
                var response = service.acceptance(action, data:data)
                response["actualRoute"] = "host.user/macos-native.outer"
                response["hostInterference"] = "focus_cursor_keyboard"
                response["delivery"] = operation == "outer.prepare" ? "not_applicable" : "confirmed"
                response["effect"] = "unverifiable"
                response["uncertainty"] = "no_independent_guest_effect"
                if broker.journal?.record(response) == false {
                    response["accepted"] = false; response["errorCode"] = "audit_storage_unavailable"
                    response["uncertainty"] = "audit_result_not_persisted"
                }
                completion(response)
            } catch {
                outer.cleanup()
                var response = service.refusal(action, code:String(describing:error), message:"Outer recovery refused")
                response["uncertainty"] = operation == "outer.prepare" ? "none" : "interrupted_after_possible_dispatch"
                response["retrySafety"] = "unsafe"
                _ = broker.journal?.record(response); completion(response)
            }
            return
        }
        if channel.coveredSessionID != nil &&
           [.scoped(.observe), .scoped(.control)].contains(operationClass(operation)) {
            // Preparing the native guard is part of this one admitted task.
            // Wait without dispatch/replay; Stop, expiry and owner loss still
            // progress on main and are rechecked before any provider effect.
            if let code = broker.admission.authorize(owner:channel.owner, id:channel.intentID,
                session:session, generations:generations, operation:operation) {
                completion(service.refusal(action, code:code, message:"Control owner ended during native preparation")); return
            }
            switch coveredPreparation(channel) {
            case .ready: break
            case let .refused(code):
                completion(service.refusal(action, code:code, message:"Protected preparation ended")); return
            case .waiting:
                let deadline = preparationDeadline ?? ProcessInfo.processInfo.systemUptime + coveredPreparationTimeout
                guard ProcessInfo.processInfo.systemUptime < deadline else {
                    try? broker.admission.cancel(owner:channel.owner, id:channel.intentID)
                    completion(service.refusal(action, code:"locked_use_preparation_timeout", message:"Native guard preparation timed out")); return
                }
                DispatchQueue.main.asyncAfter(deadline:.now() + .milliseconds(50)) { [weak self, weak channel] in
                    guard let self, let channel else { return }
                    self.dispatchControlled(channel, action:original, session:session, generations:generations,
                        preparationDeadline:deadline, completion:completion)
                }
                return
            }
        }
        if let refusal = lockedUse.refusal(action) {
            completion(service.refusal(action, code:refusal.code, message:refusal.message)); return
        }
        if let refusal = screenedRequest(action) {
            completion(service.refusal(action, code:refusal.code, message:refusal.message)); return
        }
        guard broker.journal?.begin(action, caller:channel.caller) != false else {
            completion(service.refusal(action, code:"audit_storage_unavailable", message:"Audit storage unavailable")); return
        }
        let finish: ([String:Any]) -> Void = { [weak self, weak channel] original in
            guard let self, let channel else { return }
            var result = self.projectDiscovery(original)
            self.refreshAdmission()
            if let refusal = self.broker.admission.authorize(owner:channel.owner, id:channel.intentID,
                session:session, generations:generations, operation:operation) {
                result["errorCode"] = refusal; result["accepted"] = false
                result["uncertainty"] = "interrupted_after_possible_dispatch"; result["retrySafety"] = "unsafe"
            }
            if self.broker.journal?.record(result) == false {
                result["accepted"] = false; result["errorCode"] = "audit_storage_unavailable"
                result["uncertainty"] = "audit_result_not_persisted"
            }
            completion(result)
        }
        if operation == "browser.profiles" || [.scoped(.browser), .scoped(.devtools)].contains(operationClass(operation)) {
            let authority = BrowserRelay.Authority(ownerSession:channel.owner + ":" + session,
                profileIDs:channel.profileIDs, validate:{ [weak self, weak channel] in
                    guard let self, let channel else { return "owner_disconnected" }
                    if let refusal = self.broker.admission.authorize(owner:channel.owner, id:channel.intentID,
                        session:session, generations:generations, operation:operation) { return refusal }
                    return self.broker.authorize(operation, controlled:true)?.code
                })
            if let refusal = browser.forward(-1, action, caller:channel.caller, claimID:nil,
                authority:authority, completion:finish) { finish(refusal) }
        } else {
            if lockedUse.isCovered { action["provider"] = "macos-native" }
            let request = action
            nativeProvider.execute(request, coveredWindows:service.coveredWindowIDs(),
                cancellation:service.inputCancellation,
                observed:{ [weak self] observation in
                    self?.service.applySessionObservation(observation); self?.reconcileObservedSession()
                }, authorize:{ [weak self, weak channel] in
                    guard let self, let channel else { return GrantRefusal("owner_disconnected", "Owner disconnected") }
                    if let code = self.broker.admission.authorize(owner:channel.owner, id:channel.intentID,
                        session:session, generations:generations, operation:operation) { return GrantRefusal(code, "Control owner changed") }
                    return self.broker.authorize(operation, controlled:true)
                        ?? self.lockedUse.refusal(request) ?? self.screenedRequest(request)
                }, custom:controlledProvider, completion:finish)
        }
    }
    weak var approver: GrantApprover?
    /// Extra screening for approved control, such as refusing input aimed
    /// at the resident's own interface.
    var guardRequest: (([String: Any]) -> GrantRefusal?)?

    private func screenedRequest(_ request:[String:Any]) -> GrantRefusal? {
        switch operationClass(request["operation"] as? String ?? "") {
        case .discovery, .grantManagement, .lifecycle, .providerRegistration,
             .scoped(.browser), .scoped(.devtools): return nil
        default: return guardRequest?(request)
        }
    }

    private var listener: Int32 = -1
    private var acceptSource: DispatchSourceRead?
    private var ticker: DispatchSourceTimer?
    private var grantConsoleBinding: GrantConsoleBinding?
    private var observedGrantID: String?
    private var browserConsoleBinding: GrantConsoleBinding?
    private var observedBrowserConsentID: String?
    private var restoringStartupSurface: String?

    let browser: BrowserRelay
    lazy var lockedUse = MacLockedUse(broker: broker, service: service,
        automaticMaintenance:socketPath == defaultResidentSocket)
    // Tests provide a desktop observation without relying on host lock state.
    var approvalDesktopUnlocked: () -> Bool
    var grantConsoleObservation: () -> [String:Any]
    private let preferences: UserDefaults
    private static let browserWhileLockedKey = "machineControl.browserWhileLocked"
    var browserWhileLockedEnabled: Bool { preferences.bool(forKey: Self.browserWhileLockedKey) }
    var browserWhileLockedStatus: [String:Any] {
        Self.browserWhileLockedView(supported:broker.policy.grantMode == .approval, enabled:browserWhileLockedEnabled,
            locked:broker.consoleLocked, browserAllowed:broker.browserAllowed || broker.devtoolsAllowed,
            browserMode:broker.admission.surface("browser")["mode"] as? String)
    }
    /// Agents read this to decide whether to ask the person to unlock.
    /// `active` means Browser work is admitted now on a locked console; a
    /// ready prepared Desktop route must not hide it. Only Ask first needs a
    /// person, and that approval needs an unlocked console. Enabling the
    /// preference or a surface always needs the unlocked operator.
    static func browserWhileLockedView(supported: Bool, enabled: Bool, locked: Bool,
                                       browserAllowed: Bool, browserMode: String?) -> [String:Any] {
        ["supported":supported, "enabled":enabled,
         "active":supported && enabled && locked && browserAllowed,
         "requiresUnlockedApproval":browserMode == "ask",
         "route":BrowserRelay.route]
    }

    /// Local operator authority only; no agent-facing command changes this.
    func configureBrowserWhileLocked(enabled: Bool) throws {
        service.refreshSession()
        let observation = grantConsoleObservation()
        guard broker.policy.grantMode == .approval,
              !enabled || (observation["desktopState"] as? String == "unlocked" &&
                  sameConsoleSession(observation, observation) &&
                  (observation["uid"] as? NSNumber)?.uint32Value == getuid()) else {
            throw MacUIError.permission("browser_locked_use_operator_unavailable")
        }
        preferences.set(enabled, forKey:Self.browserWhileLockedKey)
        reconcileObservedSession()
        broker.journal?.event(enabled ? "browser.locked_access_enabled" : "browser.locked_access_disabled")
    }

    init(socketPath: String, service: ResidentService, broker: GrantBroker,
         preferences: UserDefaults = .standard, policyDirectory: URL? = nil) {
        self.preferences = preferences
        self.socketPath = socketPath
        self.service = service
        nativeProvider = NativeProviderExecutor(runtimeGeneration:service.generation)
        service.referencesInvalidated = { [weak nativeProvider] in nativeProvider?.invalidate() }
        self.broker = broker
        approvalDesktopUnlocked = { service.observedDesktopState == "unlocked" }
        activity.lockedObservation = {
            switch service.observedDesktopState { case "locked": return true; case "unlocked": return false; default: return nil }
        }
        grantConsoleObservation = { service.observedConsoleSession }
        browser = BrowserRelay(service: service, broker: broker, policyDirectory:policyDirectory,
            policyExecutable:policyDirectory?.appendingPathComponent("node"))
        browser.respond = { [weak self] client, request, response, caller, claimID in
            self?.respond(client, request, response, caller: caller, claimID: claimID)
        }
        // Admission opens as soon as input is observed, not at the next check.
        // This does not count as use, so it never prolongs the fast checks.
        activity.started = { [weak self] in self?.tick() }
        // Bind synchronously when approval is issued, including a lock that
        // follows before the next timer tick. Never adopt an unbound grant later.
        broker.authorityChanged = { [weak service] in service?.invalidateReferences() }
        broker.bindAuthorityBeforeObservers = { [weak self] in self?.bindApprovedConsole() }
        broker.admission.sessionEnded = { [weak self] owner, _, reason in
            self?.channels.values.first(where:{ $0.owner == owner })?.outer?.invalidate()
            self?.activity.disarm()
            self?.lockedUse.end(coveredAdmissionEnding(reason))
        }
        broker.availabilityChanged = { [weak self] in
            guard let self else { return }
            self.service.invalidateReferences()
            let reasons = self.broker.admission.blocks("desktop")
            if !reasons.isEmpty {
                self.lockedUse.end(reasons.contains("physical_activity") ? "physical_presence" : "operator_paused")
            }
        }
        broker.operatorReady = { [weak self] in
            guard let self else { return false }
            let observation = self.grantConsoleObservation()
            return self.approvalDesktopUnlocked() && completeConsoleIdentity(observation) &&
                (observation["uid"] as? NSNumber)?.uint32Value == getuid()
        }
        if broker.policy.grantMode == .standing {
            try? broker.admission.configure("desktop", mode:"automatic", seconds:nil)
        }
        bindApprovedConsole()
        // Initialize the lazy coordinator before installing the callback. Each
        // lease gets a fresh latch; never capture a retired lease's safety.
        _ = lockedUse.safety
        service.inputCancellation = { [weak self] in
            self?.lockedUse.safety.reason ?? self?.activity.interruption
        }
    }

    func stop() {
        for reply in Array(replies.values) { reply.cancel() }
        replies.removeAll()
        nativeProvider.stop()
        service.stopObservations()
        browser.stop()
        ticker?.cancel(); ticker = nil
        for token in consoleTokens { _ = mcNotifyCancel(token) }
        consoleTokens.removeAll()
        workspaceObservers.forEach(NSWorkspace.shared.notificationCenter.removeObserver)
        workspaceObservers.removeAll()
        acceptSource?.cancel(); acceptSource = nil
        for channel in Array(channels.values) { channel.close() }
        for handshake in Array(handshakes.values) { handshake.cancel() }
        handshakes.removeAll()
        if listener >= 0 { Darwin.close(listener); listener = -1; unlink(socketPath) }
        activity.stop()
        broker.journal?.finishRuntime()
    }
    deinit { stop() }

    private func bindApprovedConsole() {
        let observation = grantConsoleObservation()
        if observedGrantID != broker.desktopConsentID {
            observedGrantID = broker.desktopConsentID
            grantConsoleBinding = broker.admission.enabled("desktop") ?
                GrantConsoleBinding(grantID:broker.desktopConsentID, observation:observation, restoring:restoringStartupSurface == "desktop") : nil
        }
        if observedBrowserConsentID != broker.browserConsentID {
            observedBrowserConsentID = broker.browserConsentID
            browserConsoleBinding = broker.admission.enabled("browser") ?
                GrantConsoleBinding(grantID:broker.browserConsentID, observation:observation, restoring:restoringStartupSurface == "browser") : nil
        }
    }

    func configureStartupAccess(enabled: Bool) throws {
        service.refreshSession()
        guard broker.policy.grantMode == .approval, !enabled || broker.operatorReady() else {
            throw MacUIError.permission("unlocked_operator_required")
        }
        try broker.admission.setStartupAccess(enabled)
    }

    func restoreStartupAccess(surface: String) throws {
        guard broker.policy.grantMode == .approval,
              let choice = try broker.admission.startupAccessChoices().first(where: { $0["surface"] as? String == surface }),
              let mode = choice["mode"] as? String, let profiles = choice["profileIds"] as? [String] else { return }
        try configureSurface(surface, mode:mode, seconds:nil, profiles:profiles, restoring:true)
    }

    func configureSurface(_ surface: String, mode: String, seconds: Int?, profiles: [String] = [], restoring: Bool = false) throws {
        service.refreshSession()
        if restoring && (lockedUse.isCovered || GrantConsoleBinding(grantID:"startup", observation:grantConsoleObservation(), restoring:true) == nil) {
            throw MacUIError.permission("console_session_unavailable")
        }
        if restoring { restoringStartupSurface = surface }
        defer { restoringStartupSurface = nil }
        try broker.validateSurface(surface, mode:mode, seconds:seconds, profiles:profiles, restoring:restoring)
        if surface == "browser" {
            try browser.configure(profiles: profiles, seconds: seconds, enabled: mode != "off")
        }
        do { try broker.configureSurface(surface, mode: mode, seconds: seconds, profiles: profiles, restoring:restoring) }
        catch { if surface == "browser" { browser.stopAccess() }; throw error }
        bindApprovedConsole()
        keepFast()
        reconcileObservedSession()
    }

    func start() throws {
        let descriptor = try residentSocket()
        var started = false
        defer { if !started { Darwin.close(descriptor) } }
        unlink(socketPath)
        var (address, length) = try unixAddress(socketPath)
        guard withSockAddr(&address, length: length, {
            Darwin.bind(descriptor, $0, $1)
        }) == 0 else {
            throw MacUIError.action("Unable to bind Unix socket: \(String(cString: strerror(errno)))")
        }
        guard chmod(socketPath, S_IRUSR | S_IWUSR) == 0,
              listen(descriptor, 8) == 0 else {
            throw MacUIError.action("Unable to listen on Unix socket")
        }
        listener = descriptor
        let source = DispatchSource.makeReadSource(fileDescriptor: descriptor, queue: .main)
        source.setEventHandler { [weak self] in self?.acceptPending() }
        source.resume()
        acceptSource = source
        let timer = DispatchSource.makeTimerSource(queue: .main)
        timer.setEventHandler { [weak self] in self?.timerFired() }
        ticker = timer
        keepFast()
        timer.resume()
        observeConsoleEvents()
        started = true
    }

    // The same checks run at two speeds. A request, an operator action or a
    // console change makes them fast; ten seconds after the last use they slow
    // down. Every request still runs one check before it is served.
    static let fastInterval = 0.25, idleInterval = 10.0, linger = 10.0
    /// How long a background reading stays valid when only idle checks renew it.
    static let idleLifetime = idleInterval + 5
    static let consoleNotifications = ["com.apple.screenIsLocked", "com.apple.screenIsUnlocked"]
    var consoleNotifications = ResidentServer.consoleNotifications
    var clock: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    /// Runs when the checks turn fast, so the menu bar can follow.
    var becameActive: (() -> Void)?
    private var fastSince = 0.0, fastUntil = -Double.infinity
    private var consoleTokens: [Int32] = [], workspaceObservers: [NSObjectProtocol] = []
    var polling: Bool { clock() < fastUntil }
    // A connection may outlive its ended task; only an unfinished one counts.
    private var inUse: Bool {
        !channels.isEmpty && broker.admission.hasRequests || lockedUse.lease != nil || lockedUse.isCovered || lockedUse.setupState != "idle"
    }

    func keepFast() {
        let now = clock(), idle = now >= fastUntil
        fastUntil = now + Self.linger
        guard idle else { return }
        fastSince = now
        schedule(fast:true)
        becameActive?()
    }

    func timerFired() {
        if inUse { keepFast() }
        tick()
        // Decide once. When the fast period ended during the check, the input
        // tap must not stay on until the next check.
        let active = inUse
        let fast = polling || active
        if !fast && !activity.sleeping { observeActivity(inUse:false) }
        schedule(fast:fast)
    }

    private func observeActivity(inUse: Bool) {
        if activity.enabled { activity.tick(broker, helper:service.displayedUnlockStatus, inUse:inUse) }
    }

    private func schedule(fast: Bool) {
        // An idle helper status is as old as the last slow check. Keep showing
        // it until the first fast reads arrive. Covered control never relies on
        // it: `MacLockedUse.begin` asks the helper directly.
        service.helperObservation.lifetime = fast && clock() - fastSince >= 1 ? 3 : Self.idleLifetime
        ticker?.schedule(deadline:.now() + (fast ? Self.fastInterval : Self.idleInterval),
                         leeway:fast ? .milliseconds(10) : .seconds(1))
    }

    /// Lock, unlock, user switch and wake are checked at once, even when idle.
    private func observeConsoleEvents() {
        for name in consoleNotifications {
            var token: Int32 = 0
            if mcNotifyDispatch(name, &token, .main, { [weak self] _ in self?.refreshAdmission() }) == 0 {
                consoleTokens.append(token)
            }
        }
        let workspace = NSWorkspace.shared.notificationCenter
        workspaceObservers = [NSWorkspace.didWakeNotification, NSWorkspace.sessionDidBecomeActiveNotification,
                              NSWorkspace.sessionDidResignActiveNotification].map {
            workspace.addObserver(forName:$0, object:nil, queue:.main) { [weak self] _ in self?.refreshAdmission() }
        }
    }

    private func tick() {
        service.refreshObservations()
        reconcileObservedSession()
    }

    private func reconcileObservedSession() {
        let observation = grantConsoleObservation()
        let state = observation["desktopState"] as? String ?? "unknown"
        let managed = broker.policy.grantMode == .standing
        if !managed {
            // Another login session on the screen pauses access; the person's
            // saved consent stays bound to their own session and resumes when
            // it returns. Never revoke consent from an observation alone.
            let elsewhere = [grantConsoleBinding, browserConsoleBinding].compactMap { $0 }.contains {
                consoleSessionReplaced($0.session, observation)
            }
            if elsewhere != broker.consoleElsewhere {
                broker.consoleElsewhere = elsewhere
                broker.journal?.event(elsewhere ? "access.console_elsewhere" : "access.console_returned")
                service.invalidateReferences()
            }
        }
        let desktopBound = managed || grantConsoleBinding?.matches(grantID:broker.desktopConsentID, observation:observation) == true
        let browserBound = managed || browserConsoleBinding?.matches(grantID:broker.browserConsentID, observation:observation) == true
        let unlocked = state == "unlocked"
        // A cached setup observation is not a revocation of an already
        // admitted finite guard. Its own console/consent, heartbeat, safety
        // and helper-silence fences remain authoritative during preparation.
        let prepared = state == "locked" && (preparedConsoleReady() || admittedPreparedRouteReady())
        broker.desktopRouteReady = desktopBound && (unlocked || prepared)
        broker.browserRouteReady = browserBound && (unlocked || state == "locked" && browserWhileLockedEnabled)
        broker.browserOnlyWhileLocked = !broker.desktopRouteReady && broker.browserRouteReady && state == "locked"
        broker.consoleLocked = state == "locked"
        broker.admission.setReady("desktop", broker.desktopRouteReady, noticeVisible:unlocked && !lockedUse.isCovered)
        broker.admission.setReady("browser", broker.browserRouteReady, noticeVisible:unlocked && !lockedUse.isCovered)
        lockedUse.tick()
        observeActivity(inUse:polling || inUse)
        broker.refreshAvailability()
        browser.synchronizeSafety()
        for channel in Array(channels.values) { channel.tick() }
        notice?.update()
    }

    private func acceptPending() {
        let client = accept(listener, nil, nil)
        guard client >= 0 else { return }
        do { try closeOnExec(client) }
        catch { Darwin.close(client); return }
        // A stalled client must not wedge the single-threaded resident.
        var timeout = timeval(tv_sec: 5, tv_usec: 0)
        setsockopt(client, SOL_SOCKET, SO_RCVTIMEO, &timeout,
                   socklen_t(MemoryLayout.size(ofValue: timeout)))
        setsockopt(client, SOL_SOCKET, SO_SNDTIMEO, &timeout,
                   socklen_t(MemoryLayout.size(ofValue: timeout)))
        var noSignal: Int32 = 1
        setsockopt(client, SOL_SOCKET, SO_NOSIGPIPE, &noSignal,
                   socklen_t(MemoryLayout.size(ofValue: noSignal)))
        guard handshakes.count + SocketReply.activeCount < 64 else { Darwin.close(client); return }
        let handshake = RequestHandshake(client)
        handshakes[client] = handshake
        handshake.completion = { [weak self] data in
            guard let self else { Darwin.close(client); return }
            self.handshakes.removeValue(forKey:client)
            guard let data else { Darwin.close(client); return }
            autoreleasepool { self.serve(client, data:data) }
        }
        do { try handshake.start() }
        catch { handshakes.removeValue(forKey:client); handshake.cancel() }
    }

    private func serve(_ client: Int32, data: Data) {
        var keepOpen = false
        defer { if !keepOpen { Darwin.close(client) } }
        var request: [String: Any] = [:]
        do {
            guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                throw MacUIError.usage("Request must be a JSON object")
            }
            request = object
            request["requestId"] = request["requestId"] as? String ?? UUID().uuidString.lowercased()
        } catch {
            let response: [String: Any] = [
                "schema": "machine-control/v0", "operation": "unknown",
                "requestId": UUID().uuidString.lowercased(), "accepted": false,
                "actualRoute": "guest.user/macos.resident",
                "delivery": "refused", "effect": "refused",
                "uncertainty": "none", "errorCode": "invalid_request",
                "message": String(describing: error), "elapsedMs": 0,
            ]
            try? writeSocket(client, data: encodeJSONLine(response))
            return
        }
        let operation = request["operation"] as? String ?? ""
        if operation == "input.key", let key = request["key"] as? String {
            request["key"] = normalizedKeyChord(key)
        }
        let caller = CallerIdentity.of(socket: client)
        let claimID = request["claimId"] as? String
        if callerGate.requiresVerification(operation) {
            // Read only the frame; act on nothing until this connection's
            // caller is verified. The verdict is cached for this connection.
            keepOpen = true
            let parsed = request
            callerGate.verify(client) { [weak self] verdict in
                guard let self else { Darwin.close(client); return }
                switch verdict {
                case let .refused(reason, host) where self.callerGate.requiresVerification(operation):
                    _ = self.broker.journal?.begin(parsed, caller:caller)
                    self.respond(client, parsed, self.callerRefusal(parsed, reason:reason, host:host),
                                 caller:caller, claimID:claimID, channel:operation == "control.open")
                    Darwin.close(client)
                case let .verified(host):
                    autoreleasepool { self.route(client, request:parsed, caller:caller, verifiedHost:host) }
                case .refused:
                    autoreleasepool { self.route(client, request:parsed, caller:caller, verifiedHost:nil) }
                }
            }
            return
        }
        keepOpen = true
        route(client, request:request, caller:caller, verifiedHost:nil)
    }

    private func route(_ client: Int32, request original: [String:Any], caller: CallerIdentity, verifiedHost: CallerHost?) {
        var keepOpen = false
        defer { if !keepOpen { Darwin.close(client) } }
        var request = original
        let operation = request["operation"] as? String ?? ""
        let claimID = request["claimId"] as? String
        if broker.journal?.begin(request, caller: caller) == false, !["grant.revoke", "server.stop", "session.control.end"].contains(operation) {
            respond(client, request, service.refusal(request, code: "audit_storage_unavailable", message: "Audit storage unavailable"),
                    caller: caller, claimID: claimID, channel: operation == "control.open")
            return
        }
        // Observe transitions before authorization, rather than leaving a
        // gap until the next timed check.
        refreshAdmission()

        if operation == "control.open" {
            guard channels.count < 64, channels.values.filter({ $0.caller.pid == caller.pid }).count < 4 else {
                respond(client, request, service.refusal(request, code:"admission_queue_full", message:"Admission channel limit reached"),
                        caller:caller, claimID:claimID, channel:true); return
            }
            let channel = AdmissionChannel(client, caller:caller, server:self)
            channel.verifiedHost = verifiedHost
            // Transfer descriptor ownership before opening: an immediately
            // disconnected peer must not leave a resurrected channel or cause
            // both the server defer and source cancellation to close this fd.
            channels[client] = channel; keepOpen = true
            do { try channel.open(request) }
            catch { channel.reply(request["requestId"] as? String ?? "", error:String(describing:error)); channel.close() }
            return
        }

        if operation == "session.control.end" {
            guard let id = request["controlSessionId"] as? String, id == lockedUse.lease?.id else {
                respond(client, request, service.refusal(request, code:"stale_control_session",
                    message:"Observe the current control session before ending it"), caller:caller, claimID:claimID)
                return
            }
            lockedUse.end("completed")
            respond(client, request, service.acceptance(request, data:lockedUse.status), caller:caller, claimID:claimID)
            return
        }

        if operation == "update.check" || operation == "update.status" {
            let response = updates.request(check: operation == "update.check")
                .map { service.acceptance(request, data: $0) }
                ?? service.refusal(request, code: "unsupported_operation",
                    message: "Updates require the desktop product")
            respond(client, request, response, caller: caller, claimID: claimID)
            return
        }

        if operation == "browser.provider" {
            if let refusal = browser.register(client, request) {
                respond(client, request, refusal, caller: caller, claimID: claimID)
            } else {
                broker.journal?.event("browser.connected")
                keepOpen = true
            }
            return
        }
        if operation.hasPrefix("grant.") {
            if let response = handleGrant(request, operation: operation, caller: caller,
                                          client: client) {
                respond(client, request, response, caller: caller, claimID: claimID)
            } else {
                keepOpen = true
            }
            return
        }
        if let refusal = broker.authorize(operation) {
            respond(client, request, refused(request, refusal), caller: caller, claimID: claimID)
            return
        }
        if operation == "session.control" {
            do {
                let response = try lockedUse.begin(request, owner:client)
                respond(client, request, response, caller:caller, claimID:claimID)
                keepOpen = true
            } catch {
                respond(client, request, service.refusal(request, code:String(describing:error),
                    message:"Cannot start locked use; inspect lockedUse status and existing access"), caller:caller, claimID:claimID)
            }
            return
        }
        if lockedUse.isCovered, request["provider"] == nil,
           !operation.hasPrefix("browser.") && !operation.hasPrefix("devtools.") {
            request["provider"] = "macos-native"
        }
        if case .scoped = operationClass(operation), let refusal = lockedUse.refusal(request) {
            respond(client, request, refused(request, refusal), caller:caller, claimID:claimID)
            return
        }
        if broker.policy.grantMode == .approval, case let .scoped(scope) = operationClass(operation),
           scope != .observe, let refusal = screenedRequest(request) {
            respond(client, request, refused(request, refusal), caller: caller, claimID: claimID)
            return
        }
        if operation == "permissions.request" {
            // Registers this application in the Accessibility and Screen
            // Recording lists; macOS still requires a person or trusted
            // settings automation to enable them.
            let promptKey = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
            let accessibility = AXIsProcessTrustedWithOptions([promptKey: true] as CFDictionary)
            let capture = CGPreflightScreenCaptureAccess() || CGRequestScreenCaptureAccess()
            respond(client, request, service.acceptance(request, data: [
                "accessibilityAuthorized": accessibility,
                "screenCaptureAuthorized": capture,
                "bundleIdentifier": Bundle.main.bundleIdentifier ?? NSNull(),
            ]), caller: caller, claimID: claimID)
            return
        }
        if operation == "browser.profiles" || [.scoped(.browser), .scoped(.devtools)].contains(operationClass(operation)) {
            if let refusal = browser.forward(client, request, caller: caller, claimID: claimID) {
                respond(client, request, refusal, caller: caller, claimID: claimID)
            } else {
                keepOpen = true
            }
            return
        }
        keepOpen = true
        nativeProvider.execute(request, coveredWindows:service.coveredWindowIDs(),
            cancellation:service.inputCancellation,
            observed:{ [weak self] observation in
                self?.service.applySessionObservation(observation); self?.reconcileObservedSession()
            }, authorize:{ [weak self] in
                guard let self else { return GrantRefusal("resident_stopping", "Resident is stopping") }
                return self.broker.authorize(operation) ?? self.lockedUse.refusal(request) ?? self.screenedRequest(request)
            }, credentialSocket:operation == "authorization.submit" ? client : nil,
            completion:{ [weak self] original in
                defer { Darwin.close(client) }
                guard let self else { return }
                let response = self.projectDiscovery(original)
                self.respond(client, request, response, caller:caller, claimID:claimID)
                if operation == "server.stop" {
                    self.broker.journal?.event("resident.stop"); self.revoke(reason:"resident_stopping")
                    self.stop(); exit(0)
                }
            })
    }

    private func projectDiscovery(_ original:[String:Any]) -> [String:Any] {
        var response = original
        if original["accepted"] as? Bool == true,
           ["status", "capabilities"].contains(original["operation"] as? String ?? ""),
           var data = response["data"] as? [String:Any] {
            if !broker.protectedAdministration {
                data = Self.withoutProtectedOperations(data)
            }
            data["presentation"] = presentationStatus()
            data["deployment"] = broker.statusJSON
            data["lockedUse"] = lockedUse.status
            data["browserWhileLocked"] = browserWhileLockedStatus
            data["physicalActivity"] = activity.status
            data["admission"] = broker.admission.status
            data["callerVerification"] = callerGate.status
            data["admissionChannel"] = ["schema":AdmissionChannel.schema, "ownerBinding":"live_same_user_transport", "callerAssurance":"unverified_same_user", "outerRecovery":"borrowed_exact_claim/v1", "preparedConsole":"explicit_consent_and_prepared_helper/v1"]
            let browser = browser.statusJSON
            data["browser"] = browser
            if updates.request(check:false) != nil {
                data["updateDiscovery"] = ["operations":["update.check", "update.status"], "route":"desktop.native-updater", "installation":"local_operator_only"]
            }
            response["data"] = data
        }
        return response
    }

    /// Protected unlock and authorization operations are advertised only
    /// when the current policy would admit them (Tactical 159 decision 9).
    static func withoutProtectedOperations(_ original: [String:Any]) -> [String:Any] {
        var data = original
        func ordinary(_ entries: Any?) -> [[String:Any]]? {
            (entries as? [[String:Any]])?.compactMap { entry in
                var entry = entry
                let operations = (entry["operations"] as? [String] ?? []).filter { operationClass($0) != .protected }
                guard !operations.isEmpty else { return nil }
                entry["operations"] = operations
                return entry
            }
        }
        if let providers = ordinary(data["providers"]) { data["providers"] = providers }
        if let routing = ordinary(data["routing"]) { data["routing"] = routing }
        if var lockScreen = data["lockScreen"] as? [String:Any] {
            lockScreen.removeValue(forKey:"unlockTriggerOperation")
            data["lockScreen"] = lockScreen
        }
        return data
    }

    /// Returns a response now, or nil when the client stays open for a
    /// decision.
    private func handleGrant(_ request: [String: Any], operation: String,
                             caller: CallerIdentity, client: Int32) -> [String: Any]? {
        if operation == "grant.status" { return service.acceptance(request, data: broker.statusJSON) }
        if operation == "grant.revoke" {
            var data = broker.statusJSON
            data["revoked"] = false
            data["retained"] = "person_armed"
            return service.acceptance(request, data: data)
        }
        return service.refusal(request, code: "legacy_grant_request_unsupported",
            message: "Configure a surface access mode and open one live control task")
    }

    /// Ends the grant from a trusted local surface such as the menu.
    func revoke(reason: String) {
        nativeProvider.invalidate()
        broker.fence()
        lockedUse.end(reason)
        broker.revoke(reason: reason)
        browser.stopAccess()
        service.invalidateReferences()
    }

    private func refused(_ request: [String: Any], _ refusal: GrantRefusal) -> [String: Any] {
        var data = broker.statusJSON
        if let scope = refusal.requiredScope {
            data["requiredScope"] = scope.rawValue
            data["requiredSurface"] = GrantBroker.browserScopes.contains(scope) ? "browser" : "desktop"
            if refusal.code == "control_session_required" {
                data["requestOperation"] = "control.open"
                data["controlSession"] = ["schema":AccessAdmission.schema,
                    "surface":GrantBroker.browserScopes.contains(scope) ? "browser" : "desktop", "profileSelection":"exact"]
            }
        }
        var result = service.refusal(request, code: refusal.code, message: refusal.message, data: data)
        result["retrySafety"] = "safe_not_dispatched"
        return result
    }

    private func respond(_ client: Int32, _ request: [String: Any], _ originalResponse: [String: Any],
                         caller: CallerIdentity, claimID: String?, channel: Bool = false) {
        var response = originalResponse
        if broker.journal?.record(response) == false {
            response["accepted"] = false; response["errorCode"] = "audit_storage_unavailable"
            response["uncertainty"] = "audit_result_not_persisted"; response["retrySafety"] = "unsafe"
        }
        let operation = request["operation"] as? String ?? "unknown"
        if operationClass(operation) != .discovery && operation != "grant.status" {
            var detail: String?
            if operation == "browser.upload", let files = request["files"] as? [String] {
                detail = files.map { ($0 as NSString).lastPathComponent }.joined(separator: ", ")
            } else if operation == "browser.cdp" {
                detail = (request["method"] as? String).map { String($0.prefix(80)) }
            } else if operation == "browser.eval" {
                detail = "Runtime.evaluate"
            }
            broker.record(operation: operation, accepted: response["accepted"] as? Bool == true,
                          errorCode: response["errorCode"] as? String, caller: caller,
                          claimID: claimID, detail: detail)
        }
        do {
            let id = UUID()
            // A refused control.open still answers in the admission channel
            // schema so the client can read the refusal code.
            let code = response["errorCode"] as? String ?? "control_refused"
            let wire = channel ? AdmissionChannel.refusal(request["requestId"] as? String ?? "", code:code,
                data:code == "caller_not_verified" ? response["data"] as? [String:Any] : nil) : response
            let reply = try SocketReply(client:client, data:encodeJSONLine(wire))
            replies[id] = reply
            reply.completed = { [weak self] in self?.replies.removeValue(forKey:id) }
            reply.start()
        } catch { broker.journal?.diagnostic("resident.reply", code:"reply_transport_unavailable") }
    }
}

/// Accepts `cmd+shift+g` as well as the resident's `cmd-shift-g`.
func normalizedKeyChord(_ chord: String) -> String {
    guard chord.count > 1, chord.contains("+") else { return chord }
    var parts = chord.split(separator: "+", omittingEmptySubsequences: false).map(String.init)
    // A trailing empty part means the key itself is "+".
    if parts.last == "" { parts.removeLast(); parts[parts.count - 1] += "+" }
    return parts.joined(separator: "-")
}

/// The application, window, and element that currently receive keystrokes.
func keyboardReceiver() -> [String: Any] {
    guard let app = NSWorkspace.shared.frontmostApplication else { return ["application": NSNull()] }
    var receiver: [String: Any] = [
        "application": app.localizedName ?? NSNull(),
        "bundleIdentifier": app.bundleIdentifier ?? NSNull(),
        "processId": app.processIdentifier,
    ]
    let root = AXUIElementCreateApplication(app.processIdentifier)
    if let window = attribute(root, kAXFocusedWindowAttribute as CFString) {
        receiver["window"] = stringAttribute(window as! AXUIElement, kAXTitleAttribute as CFString)
    }
    if let focused = attribute(root, kAXFocusedUIElementAttribute as CFString) {
        let element = focused as! AXUIElement
        receiver["focusedRole"] = stringAttribute(element, kAXRoleAttribute as CFString)
        let label = stringAttribute(element, kAXTitleAttribute as CFString)
        receiver["focusedLabel"] = label.isEmpty ?
            stringAttribute(element, kAXDescriptionAttribute as CFString) : label
    }
    return receiver
}

let residentLabel = "org.machine-control.resident"
let defaultResidentSocket = FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent("Library/Application Support/MachineControl/control.sock").path

/// Opening the bundle directly starts the installed LaunchAgent, which owns
/// the resident's lifetime; without one the app serves the default socket.
func openedAsApplication() -> Never {
    let agent = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/LaunchAgents/\(residentLabel).plist").path
    if FileManager.default.fileExists(atPath: agent) {
        let domain = "gui/\(getuid())"
        for arguments in [["bootstrap", domain, agent], ["kickstart", "\(domain)/\(residentLabel)"]] {
            let launchctl = Process()
            launchctl.executableURL = URL(fileURLWithPath: "/bin/launchctl")
            launchctl.arguments = arguments
            launchctl.standardOutput = FileHandle.nullDevice
            launchctl.standardError = FileHandle.nullDevice
            try? launchctl.run()
            launchctl.waitUntilExit()
        }
        exit(0)
    }
    try? FileManager.default.createDirectory(
        atPath: (defaultResidentSocket as NSString).deletingLastPathComponent,
        withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    do {
        try runResident(socketPath: defaultResidentSocket)
    } catch {
        fail(error)
    }
}

/// Starts the resident under the trusted deployment policy and runs the
/// application event loop.
func runResident(socketPath: String) throws -> Never {
    // A server never wants a stray write to a closed peer to kill it.
    signal(SIGPIPE, SIG_IGN)
    let runtime = try ResidentRuntime(socketPath:socketPath)
    let server = runtime.server
    let broker = server.broker
    try runtime.start()
    let application = NSApplication.shared
    application.setActivationPolicy(.accessory)
    let approval = ApprovalPanelController()
    let setup = SetupWindowController()
    setup.browserConnected = { [weak server] in server?.browser.connected == true }
    let menu = StatusMenuController(broker: broker, approval: approval, setup: setup)
    runtime.stopShortcutAvailable = { [weak menu] in menu?.stopShortcutAvailable == true }
    menu.onRevoke = { [weak server] reason in server?.revoke(reason: reason) }
    menu.onResume = { [weak runtime] in
        runtime?.operatorCommand(["method":"resume"]) { [weak server] result in
            if result["ok"] as? Bool != true {
                server?.broker.journal?.diagnostic("operator.resume", code:result["error"] as? String ?? "pause_recovery_required")
            }
        }
    }
    menu.onResumeSurface = { [weak server] surface in
        guard let server else { throw MacUIError.action("resident_stopping") }
        server.activity.acknowledgeCurrentActivity()
        try server.broker.resume(surface:surface)
        server.refreshAdmission()
    }
    menu.browserProfiles = { [weak server] in server?.browser.profiles ?? [] }
    menu.onConfigure = { [weak server] surface, mode, seconds, profiles in
        guard let server else { throw MacUIError.action("resident_stopping") }
        try server.configureSurface(surface, mode:mode, seconds:seconds, profiles:profiles)
    }

    broker.observe { [weak menu] in menu?.updateIcon() }
    approval.onChange = { [weak menu] in menu?.updateIcon() }
    if broker.policy.grantMode == .approval {
        server.approver = approval
    }
    let processID = ProcessInfo.processInfo.processIdentifier
    let identifiers = Set([Bundle.main.bundleIdentifier, Bundle.main.infoDictionary?["CFBundleName"] as? String,
                           ProcessInfo.processInfo.processName].compactMap { $0?.lowercased() })
    server.guardRequest = { [weak server, weak menu] request in
        let own = OwnInterface(processID: processID, identifiers: identifiers,
                               windowFrames: ownWindowFrames(processID,
                                                             extra: menu?.interfaceWindows ?? [],
                                                             excluding: server?.lockedUse.coveredWindowIDs ?? []),
                               hasKeyWindow: NSApp.keyWindow != nil,
                               menuOpen: menu?.menuOpen == true,
                               pointer: CGEvent(source: nil)?.location)
        let reference = (request["reference"] as? String).flatMap { server?.referencedProcess($0) }
        return selfTargetRefusal(request, own: own, referencedProcess: reference)
    }
    // A personal Mac opens the checklist while macOS permissions are
    // missing; a restart for a new grant reopens it to show the result.
    let reopen = UserDefaults.standard.bool(forKey: SetupWindowController.reopenKey)
    UserDefaults.standard.removeObject(forKey: SetupWindowController.reopenKey)
    setup.refresh()
    if reopen {
        // Back after a restart for a new grant: show the result without
        // taking focus from System Settings.
        DispatchQueue.main.async { setup.show(activate: false, restarted: true) }
    } else if runtime.presentation.profile == .personal && broker.policy.grantMode == .approval && !setup.state.complete {
        DispatchQueue.main.async { setup.show() }
    }
    withExtendedLifetime((runtime, menu, approval, setup)) { application.run() }
    exit(0)
}

/// On-screen windows owned by this process, in global display points. The
/// window server list can omit some system-hosted windows such as status
/// items, so AppKit's own windows are included as well.
func ownWindowFrames(_ processID: pid_t, extra: [NSWindow] = [], excluding: Set<Int> = []) -> [CGRect] {
    precondition(Thread.isMainThread)
    let listed = (CGWindowListCopyWindowInfo([.optionOnScreenOnly], kCGNullWindowID)
        as? [[String: Any]] ?? []).compactMap { window -> CGRect? in
        guard (window[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == processID,
              !excluding.contains((window[kCGWindowNumber as String] as? NSNumber)?.intValue ?? -1),
              let bounds = window[kCGWindowBounds as String] as? NSDictionary else { return nil }
        return CGRect(dictionaryRepresentation: bounds)
    }
    let primaryHeight = NSScreen.screens.first?.frame.height ?? 0
    let drawn = (NSApp.windows + extra).filter { $0.isVisible && !excluding.contains($0.windowNumber) }.map { window -> CGRect in
        let frame = window.frame
        return CGRect(x: frame.minX, y: primaryHeight - frame.maxY,
                      width: frame.width, height: frame.height)
    }
    return listed + drawn
}

/// Byte transport only. Liveness and activation belong to the client runtime;
/// EOF on either direction promptly closes the owning resident connection.
func runAdmissionProxy(socketPath: String) throws {
    let fd = try residentSocket(); defer { Darwin.close(fd) }
    var (address, length) = try unixAddress(socketPath)
    guard withSockAddr(&address, length:length, { Darwin.connect(fd, $0, $1) }) == 0 else { throw MacUIError.action("resident_unavailable") }
    var uid: uid_t = 0, gid: gid_t = 0
    guard getpeereid(fd, &uid, &gid) == 0, uid == getuid(), uid != 0 else { throw MacUIError.permission("same_user_resident_required") }
    var timeout = timeval(tv_sec:5, tv_usec:0)
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, socklen_t(MemoryLayout.size(ofValue:timeout)))
    let parent = getppid()
    var bytes = [UInt8](repeating:0, count:16384)
    while getppid() == parent {
        var descriptors = [pollfd(fd:STDIN_FILENO, events:Int16(POLLIN | POLLHUP), revents:0),
            pollfd(fd:fd, events:Int16(POLLIN | POLLHUP), revents:0)]
        if poll(&descriptors, 2, 1000) < 0 { if errno == EINTR { continue }; return }
        for index in 0...1 where descriptors[index].revents != 0 {
            let count = Darwin.read(descriptors[index].fd, &bytes, bytes.count)
            if count <= 0 { return }
            let data = Data(bytes.prefix(count))
            if index == 0 { try writeSocket(fd, data:data) }
            else { FileHandle.standardOutput.write(data) }
        }
    }
}

func runResidentClient(socketPath: String, requestData: Data) throws {
    let descriptor = try residentSocket()
    defer { Darwin.close(descriptor) }
    var (address, length) = try unixAddress(socketPath)
    guard withSockAddr(&address, length: length, {
        Darwin.connect(descriptor, $0, $1)
    }) == 0 else {
        throw MacUIError.action("Resident service is unavailable")
    }
    var uid: uid_t = 0; var gid: gid_t = 0
    guard getpeereid(descriptor, &uid, &gid) == 0, uid == getuid(), uid != 0 else {
        // Generic CLI JSON must never become a proxy through the pinned
        // resident executable into its root protected broker.
        throw MacUIError.permission("The client requires a same-user resident endpoint")
    }
    var line = requestData
    if line.last != 0x0a { line.append(0x0a) }
    try writeSocket(descriptor, data: line)
    let request = (try? JSONSerialization.jsonObject(with:requestData)) as? [String:Any]
    if request?["operation"] as? String == "session.control" {
        let initial = try readSocket(descriptor)
        let response = (try? JSONSerialization.jsonObject(with:initial)) as? [String:Any]
        guard response?["accepted"] as? Bool == true else {
            FileHandle.standardOutput.write(initial); return
        }
        let parent = getppid()
        while getppid() == parent {
            var connection = pollfd(fd:descriptor, events:Int16(POLLIN | POLLHUP), revents:0)
            if poll(&connection, 1, 1000) > 0 {
                let final = try readSocket(descriptor)
                if !final.isEmpty { FileHandle.standardOutput.write(final) }
                return
            }
            // A dropped transport must not leave a guest-side heartbeat owner.
            var output = pollfd(fd:STDOUT_FILENO, events:Int16(POLLOUT), revents:0)
            _ = poll(&output, 1, 0)
            if output.revents & Int16(POLLHUP | POLLERR | POLLNVAL) != 0 { return }
            try writeSocket(descriptor, data:encodeJSONLine(["operation":"heartbeat"]))
        }
        return
    }
    _ = Darwin.shutdown(descriptor, SHUT_WR)
    let response = try readSocket(descriptor)
    FileHandle.standardOutput.write(response)
}

func runCredentialClient(socketPath: String, leaseID: String) throws {
    var credential = FileHandle.standardInput.readDataToEndOfFile()
    defer {
        credential.resetBytes(in: 0..<credential.count)
        credential.removeAll(keepingCapacity: false)
    }
    while credential.last == 0x0a || credential.last == 0x0d {
        credential.removeLast()
    }
    guard !credential.isEmpty, credential.count <= 256 else {
        throw MacUIError.usage("Credential must contain 1 through 256 bytes")
    }

    let descriptor = try residentSocket()
    defer { Darwin.close(descriptor) }
    var (address, length) = try unixAddress(socketPath)
    guard withSockAddr(&address, length: length, {
        Darwin.connect(descriptor, $0, $1)
    }) == 0 else {
        throw MacUIError.action("Resident service is unavailable")
    }
    let request: [String: Any] = [
        "schema": "machine-control/v0",
        "requestId": UUID().uuidString.lowercased(),
        "operation": "authorization.submit",
        "leaseId": leaseID,
    ]
    try writeSocket(descriptor, data: encodeJSONLine(request))
    var acknowledgment: UInt8 = 0
    var count: Int
    repeat {
        count = Darwin.read(descriptor, &acknowledgment, 1)
    } while count < 0 && errno == EINTR
    guard count == 1, acknowledgment == 0x06 else {
        throw MacUIError.action(
            "Resident did not accept the credential channel handshake")
    }
    try writeSocket(descriptor, data: credential)
    _ = Darwin.shutdown(descriptor, SHUT_WR)
    let response = try readSocket(descriptor)
    FileHandle.standardOutput.write(response)
}
