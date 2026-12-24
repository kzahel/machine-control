import ApplicationServices
import Foundation
import IOKit

protocol PhysicalInputTap: AnyObject {
    var activity: (() -> Void)? { get set }
    var healthy: Bool { get }
    /// Returns at once. `finished` runs once, on any thread.
    func begin(_ finished: @escaping () -> Void)
    func stop()
}

/// Native physical facts only. Shared policy owns ordinary takeover/cooldown;
/// the protected helper retains its separate quiet/local-use safety ceiling.
///
/// The input tap runs only while the resident is in use, so that a person's
/// own typing and scrolling never wakes an idle resident. Without a running tap
/// the policy is told input is unknown, which blocks Desktop admission. The tap
/// starts on its own thread, so that waking never delays Stop on the main queue.
final class PhysicalAvailability {
    private var guardTap: PhysicalInputTap?
    private let lock = NSLock()
    private var lastPhysical: Double?
    private var activeBaseline: Double?
    private var acknowledgedThrough = -Double.infinity
    private var publishedThrough = -Double.infinity
    private var active = false
    private var published = Set<String>()
    private var retryAt = 0.0
    private var permitted = false
    private var starting = false
    /// Guarded by `lock`. Changes whenever a tap is retired, so that a late
    /// callback from that tap is ignored.
    private var tapGeneration = 0
    /// On the main queue, after a tap start ended and input is known again.
    var started: (() -> Void)?
    /// The tap is off because nothing is in use, not because it failed.
    private(set) var sleeping = false
    var makeTap: () -> PhysicalInputTap = { PhysicalInputGuard(safety: LockedUseSafety(), mode: .observing) }
    /// What Setup asks for. The tap needs no Input Monitoring.
    var permissions: () -> Bool = { AXIsProcessTrusted() && CGPreflightPostEventAccess() }
    var now: () -> Double = { ProcessInfo.processInfo.systemUptime }
    var idleObservation: () -> Double? = PhysicalAvailability.hidIdle
    var lockedObservation: () -> Bool? = { nil }
    private(set) var enabled = false

    static func hidIdle() -> Double? {
        let service = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOHIDSystem"))
        guard service != 0 else { return nil }; defer { IOObjectRelease(service) }
        guard let value = IORegistryEntryCreateCFProperty(service, "HIDIdleTime" as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue() as? NSNumber else { return nil }
        let seconds = value.doubleValue / 1e9
        return seconds.isFinite && seconds >= 0 ? seconds : nil
    }
    func recordPhysical() { lock.lock(); lastPhysical = now(); lock.unlock() }
    func arm(baseline: Double?) { lock.lock(); activeBaseline = baseline; active = true; lock.unlock() }
    func acknowledgeCurrentActivity() {
        guard healthy else { return }
        lock.lock(); acknowledgedThrough = now(); activeBaseline = lastPhysical; lock.unlock()
    }
    func disarm() { lock.lock(); active = false; activeBaseline = nil; lock.unlock() }
    var interruption: String? {
        guard enabled else { return nil }
        lock.lock(); defer { lock.unlock() }
        guard active else { return nil }
        guard let baseline = activeBaseline, let lastPhysical else { return "activity_unknown" }
        return lastPhysical > baseline && lastPhysical > acknowledgedThrough ? "physical_presence" : nil
    }
    func enable() { enabled = true }
    func stop() { enabled = false; stopTap() }
    deinit { guardTap?.stop() }
    private func stopTap() {
        lock.lock(); tapGeneration += 1; lock.unlock()
        guardTap?.stop(); guardTap = nil; starting = false
    }
    private func recordPhysical(tap: Int) {
        lock.lock(); if tap == tapGeneration { lastPhysical = now() }; lock.unlock()
    }
    var physicalAt: Double? { lock.lock(); defer { lock.unlock() }; return lastPhysical }
    var healthy: Bool { !starting && permitted && guardTap?.healthy == true }
    /// For people only; admission uses `healthy`. A tap that sleeps or is just
    /// starting is not a fault when everything it needs is there.
    func displayedReady(_ admitted: Bool) -> Bool {
        guard sleeping || starting && now() < retryAt else { return admitted }
        return permissions() && idleObservation() != nil
    }
    private func sleep() {
        guard !sleeping else { return }
        sleeping = true; stopTap()
        // The time of the last input is read again on waking, never carried over.
        lock.lock(); lastPhysical = nil; lock.unlock()
    }
    private func observe() {
        let time = now()
        if sleeping { sleeping = false; retryAt = time }
        // Asked every time: admission must never rest on a withdrawn permission.
        permitted = permissions()
        guard permitted else { if guardTap != nil { stopTap() }; return }
        // Wait for a start that hangs, rather than adding a thread every retry.
        guard !healthy, !starting, time >= retryAt else { return }
        stopTap(); retryAt = time + 5
        let tap = makeTap()
        guardTap = tap; starting = true
        lock.lock(); let generation = tapGeneration; lock.unlock()
        tap.activity = { [weak self] in self?.recordPhysical(tap:generation) }
        tap.begin { [weak self] in
            DispatchQueue.main.async { self?.finishStart(generation) }
        }
    }
    private func finishStart(_ generation: Int) {
        lock.lock(); let current = generation == tapGeneration; lock.unlock()
        guard current else { return }
        starting = false
        // Read after starting, so input during the start is not missed.
        let time = now()
        if healthy, let idle = idleObservation() {
            lock.lock()
            lastPhysical = max(lastPhysical ?? 0, time - min(idle, time))
            lock.unlock()
        }
        started?()
    }

    /// `inUse` false stops the tap, except that an armed task always keeps it.
    func tick(_ broker: GrantBroker, helper: [String: Any], inUse: Bool) {
        guard enabled else { return }
        lock.lock(); let armed = active; lock.unlock()
        if inUse || armed { observe() } else { sleep() }
        let time = now()
        lock.lock()
        let physical = lastPhysical, acknowledged = acknowledgedThrough
        let fresh = physical.map { $0 > publishedThrough && $0 > acknowledged } ?? false
        if let physical, fresh { publishedThrough = physical }
        lock.unlock()
        if fresh {
            broker.admission.input("desktop", kind:"key")
            broker.admission.input("browser", kind:"key")
        }
        let locked = lockedObservation()
        let idle = idleObservation()
        let checkQuiet = locked == true && !broker.admission.activeDesktop
        let known = healthy && locked != nil && physical.map { $0.isFinite && time >= $0 } == true
        broker.admission.setInputReady(known && (!checkQuiet || idle != nil))
        if checkQuiet && (idle == nil || idle! < 30) {
            publish("protected_quiet", true, broker)
        } else { publish("protected_quiet", false, broker) }
        // Only independently healthy helper state can clear these native
        // protected pauses. Clearing one never clears the shared cooldown.
        guard helper["installation"] as? String == "healthy" ||
              helper["installation"] as? String == "missing" else { return }
        let reason = helper["lockedUsePauseReason"] as? String ?? ""
        for (native, shared) in [("local_use_episode", "local_use_episode"), ("physical_presence", "covered_takeover")] {
            publish(shared, reason == native, broker)
        }
    }
    private func publish(_ reason: String, _ blocked: Bool, _ broker: GrantBroker) {
        if blocked && published.insert(reason).inserted { try? broker.admission.pause("desktop", reason:reason) }
        else if !blocked && published.remove(reason) != nil { broker.admission.resume("desktop", reason:reason) }
    }
    var status: [String: Any] {
        ["supported":true, "enabled":enabled, "healthy":healthy, "sleeping":sleeping, "movementInterrupts":false,
         "deliberateInput":"key_down_button_down_scroll", "physicalClassification":"hid_event_source_pid",
         "protectedQuietSeconds":30, "ordinaryCooldownSeconds":60, "unknownBlocksAdmission":true]
    }
}
