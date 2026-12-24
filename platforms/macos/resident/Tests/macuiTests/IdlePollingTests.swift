import AppKit
import Darwin
import XCTest
@testable import macui

@_silgen_name("notify_post")
private func notify_post(_ name: UnsafePointer<CChar>) -> UInt32

/// The resident checks fast only while something uses it.
final class IdlePollingTests: XCTestCase {
    private final class State { var clock = 1000.0; var bump = 0.0; var reads = 0; var state = "unlocked" }
    private let fixture = State()
    private var server: ResidentServer!
    private var path = ""
    private let notification = "org.machine-control.test.\(UUID().uuidString)"

    override func setUpWithError() throws {
        signal(SIGPIPE, SIG_IGN)
        path = "/tmp/mc-idle-\(getpid())-\(UUID().uuidString.prefix(8)).sock"
        let service = ResidentService()
        service.sessionObservation = BackgroundObservation(label:"test.idle.session", interval:0, lifetime:1, inline:true,
            unknown:{ ["desktopState":"unknown"] }, read:{ [fixture] in
                fixture.reads += 1; fixture.clock += fixture.bump
                return ["desktopState":fixture.state, "uuid":"fixture", "boot":123, "uid":getuid()]
            })
        service.helperObservation = BackgroundObservation(label:"test.idle.helper",
            unknown:{ ["installation":"unknown"] }, read:{ ["installation":"healthy"] })
        server = ResidentServer(socketPath:path, service:service,
            broker:GrantBroker(policy:.workstation(issue:nil)), policyDirectory:try testPolicyRoot())
        server.clock = { [fixture] in fixture.clock }
        // Never post the real lock notifications from a test.
        server.consoleNotifications = [notification]
        try server.start()
    }
    override func tearDown() { server.stop(); unlink(path); server = nil }

    private func connect(_ request: [String:Any]) throws -> Int32 {
        let fd = try residentSocket()
        var (address, length) = try unixAddress(path)
        XCTAssertEqual(withSockAddr(&address, length:length, { Darwin.connect(fd, $0, $1) }), 0)
        try writeSocket(fd, data:encodeJSONLine(request))
        return fd
    }
    private func spin(_ seconds: TimeInterval) {
        RunLoop.main.run(until:Date(timeIntervalSinceNow:seconds))
    }
    private func goIdle() {
        fixture.clock += ResidentServer.linger + 1
        spin(0.4)                       // The pending fast check finds nothing in use.
        XCTAssertFalse(server.polling)
    }

    func testIdleStopsFastChecksAndARequestReadsTheConsoleAgain() throws {
        spin(0.6)
        XCTAssertTrue(server.polling)
        XCTAssertGreaterThan(fixture.reads, 1)
        goIdle()
        let idle = fixture.reads
        spin(1.2)
        XCTAssertEqual(fixture.reads, idle, "An idle resident kept checking")

        // Locked while idle and unnoticed: the request must see it.
        fixture.state = "locked"
        var active = 0
        server.becameActive = { active += 1 }
        let fd = try connect(["operation":"grant.status"]); defer { Darwin.close(fd) }
        spin(0.2)
        XCTAssertGreaterThan(fixture.reads, idle)
        XCTAssertEqual(server.service.observedConsoleSession["desktopState"] as? String, "locked")
        XCTAssertTrue(server.broker.consoleLocked)
        XCTAssertTrue(server.polling)
        XCTAssertEqual(active, 1)
        let resumed = fixture.reads
        spin(0.7)
        XCTAssertGreaterThan(fixture.reads, resumed, "A request did not restart fast checks")
        goIdle()
    }

    func testAnOpenTaskKeepsFastChecksUntilItEnds() throws {
        server.grantConsoleObservation = { ["desktopState":"unlocked", "uuid":"fixture", "boot":123, "uid":getuid()] }
        server.approvalDesktopUnlocked = { true }
        try server.configureSurface("desktop", mode:"automatic", seconds:nil)
        let fd = try connect(["operation":"control.open", "schema":AccessAdmission.schema,
            "requestId":UUID().uuidString, "surfaces":["desktop"], "reason":"fixture",
            "durationSeconds":60, "waitSeconds":60])
        spin(0.2)
        fixture.clock += 10 * ResidentServer.linger
        spin(0.4)
        XCTAssertTrue(server.polling, "Checks slowed during an open task")
        Darwin.close(fd)
        spin(0.4)
        XCTAssertTrue(server.polling)   // Still inside the linger.
        goIdle()
    }

    func testAConnectionLeftOpenAfterItsTaskDoesNotKeepChecksFast() throws {
        server.grantConsoleObservation = { ["desktopState":"unlocked", "uuid":"fixture", "boot":123, "uid":getuid()] }
        server.approvalDesktopUnlocked = { true }
        try server.configureSurface("desktop", mode:"automatic", seconds:nil)
        let fd = try connect(["operation":"control.open", "schema":AccessAdmission.schema,
            "requestId":UUID().uuidString, "surfaces":["desktop"], "reason":"fixture",
            "durationSeconds":60, "waitSeconds":60]); defer { Darwin.close(fd) }
        spin(0.4)
        XCTAssertTrue(server.broker.admission.hasRequests)
        try writeSocket(fd, data:encodeJSONLine(["operation":"control.cancel", "requestId":UUID().uuidString]))
        spin(0.4)
        goIdle()
    }

    func testHelperStatusOutlivesOneIdleIntervalOnlyWhileIdle() {
        fixture.clock += 2; server.timerFired()
        XCTAssertEqual(server.service.helperObservation.lifetime, 3)
        goIdle(); server.timerFired()
        XCTAssertGreaterThan(server.service.helperObservation.lifetime, ResidentServer.idleInterval)
        server.keepFast(); fixture.clock += 2; server.timerFired()
        XCTAssertEqual(server.service.helperObservation.lifetime, 3)
    }

    func testConsoleEventsAreCheckedAtOnceWhenIdle() {
        XCTAssertEqual(ResidentServer.consoleNotifications, ["com.apple.screenIsLocked", "com.apple.screenIsUnlocked"])
        let workspace = NSWorkspace.shared.notificationCenter
        let events: [() -> Void] = [{ [notification] in _ = notify_post(notification) }] +
            [NSWorkspace.didWakeNotification, NSWorkspace.sessionDidBecomeActiveNotification,
             NSWorkspace.sessionDidResignActiveNotification].map { name in { workspace.post(name:name, object:nil) } }
        for event in events {
            goIdle()
            let reads = fixture.reads
            event(); spin(0.2)
            XCTAssertGreaterThan(fixture.reads, reads)
            XCTAssertTrue(server.polling)
        }
    }

    func testStoppedServerRunsNoChecks() {
        server.stop()
        let reads = fixture.reads
        server.keepFast(); spin(0.6)
        _ = notify_post(notification)
        NSWorkspace.shared.notificationCenter.post(name:NSWorkspace.didWakeNotification, object:nil)
        spin(0.2)
        XCTAssertEqual(fixture.reads, reads)
    }

    func testFastPeriodEndingInsideACheckKeepsHelperStatusForTheIdleInterval() {
        fixture.clock += 2; server.keepFast(); server.timerFired()
        fixture.clock += ResidentServer.linger - 0.01
        fixture.bump = 0.02; server.timerFired(); fixture.bump = 0
        XCTAssertFalse(server.polling)
        XCTAssertEqual(server.service.helperObservation.lifetime, ResidentServer.idleLifetime)

        // The period ends after this check already kept the input tap on.
        let taps = observeInput()
        server.refreshAdmission(); spin(0.05)
        XCTAssertTrue(server.broker.admission.inputReady)
        fixture.clock += ResidentServer.linger - 0.01
        server.activity.idleObservation = { [fixture] in fixture.clock += 0.02; return 100 }
        server.timerFired()
        XCTAssertFalse(server.polling)
        XCTAssertTrue(server.activity.sleeping)
        XCTAssertFalse(taps.made[0].healthy)
        XCTAssertFalse(server.broker.admission.inputReady)
        XCTAssertEqual(server.service.helperObservation.lifetime, ResidentServer.idleLifetime)
    }

    func testHelperApprovalOutlivesAnIdleInterval() {
        _ = server.lockedUse.status; spin(0.5)
        let approval = server.lockedUse.status["helperApproval"] as? String
        XCTAssertNotEqual(approval, "unknown")
        spin(3.5)                       // Longer than the default lifetime.
        XCTAssertEqual(server.lockedUse.status["helperApproval"] as? String, approval)
    }

    func testLosingThePolicyEndsUse() throws {
        server.grantConsoleObservation = { ["desktopState":"unlocked", "uuid":"fixture", "boot":123, "uid":getuid()] }
        server.approvalDesktopUnlocked = { true }
        try server.configureSurface("desktop", mode:"automatic", seconds:nil)
        let fd = try connect(["operation":"control.open", "schema":AccessAdmission.schema,
            "requestId":UUID().uuidString, "surfaces":["desktop"], "reason":"fixture",
            "durationSeconds":60, "waitSeconds":60]); defer { Darwin.close(fd) }
        spin(0.4)
        XCTAssertTrue(server.broker.admission.hasRequests)
        server.broker.admission.invalidate()
        XCTAssertFalse(server.broker.admission.hasRequests)
    }

    func testResumeRestartsFastChecks() throws {
        let runtime = try ResidentRuntime(socketPath:path + "r", policy:.workstation(issue:nil), journal:nil,
            service:ResidentService(), policyDirectory:try testPolicyRoot())
        runtime.server.clock = { [fixture] in fixture.clock }
        runtime.server.consoleNotifications = []
        runtime.server.service.sessionObservation = server.service.sessionObservation
        runtime.server.activity.makeTap = { FakeTap(starts:true, held:false) }
        runtime.server.activity.permissions = { true }
        runtime.resumeHelper = { _, _ in }
        try runtime.start(); defer { runtime.stop(); unlink(path + "r") }
        spin(0.4); fixture.clock += ResidentServer.linger + 1; spin(0.5)
        XCTAssertFalse(runtime.server.polling)
        var reply: [String:Any] = [:]
        runtime.operatorCommand(["method":"resume"]) { reply = $0 }
        spin(0.5)
        XCTAssertEqual(reply["ok"] as? Bool, true, "\(reply)")
        XCTAssertTrue(runtime.server.polling)
    }

    private final class FakeTap: PhysicalInputTap {
        var activity: (() -> Void)?
        var healthy = false
        let starts: Bool
        private var finished: (() -> Void)?
        init(starts: Bool, held: Bool) { self.starts = starts; self.held = held }
        private let held: Bool
        func begin(_ finished: @escaping () -> Void) {
            self.finished = finished
            if !held { finish() }
        }
        func finish() { healthy = starts; finished?(); finished = nil }
        func stop() { healthy = false }
    }
    private final class Taps { var made: [FakeTap] = []; var start = true; var permitted = true; var held = false }
    private func observeInput(start: Bool = true, permitted: Bool = true) -> Taps {
        let taps = Taps(); taps.start = start; taps.permitted = permitted
        server.activity.now = { [fixture] in fixture.clock }
        server.activity.idleObservation = { 100 }
        server.activity.permissions = { taps.permitted }
        server.activity.makeTap = { taps.made.append(FakeTap(starts:taps.start, held:taps.held)); return taps.made.last! }
        server.activity.enable()
        return taps
    }
    private var shownReady: Bool? { server.admissionPresentation["humanInputReady"] as? Bool }
    private func openDesktop() throws -> Int32 {
        server.grantConsoleObservation = { ["desktopState":"unlocked", "uuid":"fixture", "boot":123, "uid":getuid()] }
        server.approvalDesktopUnlocked = { true }
        try server.configureSurface("desktop", mode:"automatic", seconds:nil)
        goIdle()
        return try connect(["operation":"control.open", "schema":AccessAdmission.schema,
            "requestId":UUID().uuidString, "surfaces":["desktop"], "reason":"fixture",
            "durationSeconds":60, "waitSeconds":60])
    }
    private var blocks: [String]? {
        (server.broker.admission.status["requests"] as? [[String:Any]])?.first?["blockingReasons"] as? [String]
    }

    func testInputTapStopsWhenIdleAndStartsBeforeARequestIsServed() throws {
        let taps = observeInput()
        server.refreshAdmission(); spin(0.05)
        XCTAssertEqual(taps.made.count, 1)
        XCTAssertTrue(server.broker.admission.inputReady)
        XCTAssertEqual(server.activity.physicalAt, fixture.clock - 100)

        goIdle()
        XCTAssertFalse(taps.made[0].healthy, "The tap outlived the last use")
        XCTAssertTrue(server.activity.sleeping)
        XCTAssertNil(server.activity.physicalAt)
        XCTAssertFalse(server.broker.admission.inputReady, "A sleeping tap must never allow admission")
        spin(1.2); server.timerFired()
        XCTAssertEqual(taps.made.count, 1, "An idle check started the tap")

        // The request starts the tap at once and waits for it, closed.
        server.refreshAdmission()
        XCTAssertEqual(taps.made.count, 2)
        XCTAssertFalse(server.broker.admission.inputReady)
        spin(0.05)                      // Well before the next fast check.
        XCTAssertTrue(server.broker.admission.inputReady)
        XCTAssertEqual(server.activity.physicalAt, fixture.clock - 100)
    }

    func testATaskFromIdleIsNotBlockedAndATakeoverIsSeen() throws {
        let taps = observeInput()
        let fd = try openDesktop(); defer { Darwin.close(fd) }
        let before = taps.made.count
        XCTAssertFalse(server.activity.healthy)
        spin(0.4)
        XCTAssertEqual(taps.made.count, before + 1)
        let reasons = try XCTUnwrap(blocks)
        XCTAssertFalse(reasons.contains("activity_unknown"), "\(reasons)")

        server.activity.arm(baseline:server.activity.physicalAt)
        XCTAssertNil(server.activity.interruption)
        fixture.clock += 1; taps.made.last?.activity?()
        XCTAssertEqual(server.activity.interruption, "physical_presence")
    }

    func testAdmissionFailsClosedWhenTheTapCannotStart() throws {
        for (start, permitted) in [(false, true), (true, false)] {
            let taps = observeInput(start:start, permitted:permitted)
            let fd = try openDesktop()
            spin(0.4)
            XCTAssertEqual(taps.made.isEmpty, !permitted)
            XCTAssertFalse(server.broker.admission.inputReady)
            XCTAssertEqual(blocks?.contains("activity_unknown"), true)
            XCTAssertEqual(shownReady, false, "A real fault must show while in use")
            Darwin.close(fd); spin(0.4); goIdle()
        }
    }

    func testLosingInputPermissionStopsAdmissionWhileInUse() {
        let taps = observeInput()
        server.refreshAdmission(); spin(0.05)
        XCTAssertTrue(server.broker.admission.inputReady)
        // No grace period: the very next check must refuse.
        taps.permitted = false
        server.refreshAdmission()
        XCTAssertFalse(server.broker.admission.inputReady)
        XCTAssertFalse(taps.made[0].healthy, "A tap without permission stayed in the input path")
    }

    func testAStartingTapNeitherBlocksNorOpensAdmission() {
        let taps = observeInput(); taps.held = true
        server.refreshAdmission(); spin(0.3)
        XCTAssertEqual(taps.made.count, 1)
        XCTAssertFalse(server.broker.admission.inputReady)
        XCTAssertEqual(shownReady, true, "Starting is not a fault")
        // Input seen while starting must not open admission before the tap runs.
        taps.made[0].activity?(); taps.made[0].healthy = true
        server.refreshAdmission()
        XCTAssertFalse(server.broker.admission.inputReady)
        fixture.clock += 6; server.refreshAdmission()
        XCTAssertEqual(taps.made.count, 1, "A slow start was given a second thread")
        XCTAssertEqual(shownReady, false, "A start that hangs is a fault")
        taps.made[0].finish(); spin(0.05)
        XCTAssertTrue(server.broker.admission.inputReady)
    }

    func testARetiredTapIsIgnored() {
        let taps = observeInput(); taps.held = true
        server.refreshAdmission()
        goIdle()
        XCTAssertTrue(server.activity.sleeping)
        // Both callbacks were already on their way when the tap was stopped.
        taps.made[0].activity?()
        taps.made[0].finish(); spin(0.05)
        XCTAssertNil(server.activity.physicalAt)
        XCTAssertTrue(server.activity.sleeping)
        XCTAssertFalse(server.broker.admission.inputReady)
        // Nor may they speak for the tap that replaced it.
        server.refreshAdmission(); taps.made[0].activity?()
        XCTAssertEqual(taps.made.count, 2)
        XCTAssertNil(server.activity.physicalAt)
        XCTAssertFalse(server.broker.admission.inputReady)
    }

    func testAnArmedTaskKeepsTheTap() {
        let taps = observeInput()
        server.refreshAdmission(); spin(0.05)
        server.activity.arm(baseline:server.activity.physicalAt)
        goIdle(); server.timerFired()
        XCTAssertTrue(taps.made[0].healthy)
        XCTAssertNil(server.activity.interruption)
        server.activity.disarm(); server.timerFired()
        XCTAssertFalse(taps.made[0].healthy)
    }

    func testSettingsShowNoInputFaultWhileTheTapSleeps() {
        let taps = observeInput()
        server.refreshAdmission(); spin(0.05); goIdle()
        XCTAssertFalse(server.broker.admission.inputReady)
        XCTAssertEqual(shownReady, true)
        XCTAssertEqual(server.broker.admission.presentation { shownReady }, true)
        XCTAssertEqual(taps.made.count, 1, "Showing Settings started the tap")
        taps.permitted = false
        XCTAssertEqual(shownReady, false, "A missing permission must still show")
        taps.permitted = true
        server.activity.idleObservation = { nil }
        XCTAssertEqual(shownReady, false)
    }

    func testConsoleStateRules() {
        func user(_ uid: Int = 501, console: Bool = true, done: Bool = true) -> [String:Any] {
            ["kCGSSessionOnConsoleKey":console, "kCGSessionLoginDoneKey":done,
             "CGSSessionUniqueSessionUUID":"fixture", "kCGSSessionUserIDKey":uid]
        }
        func state(_ locked: Any?, _ users: Any?) -> String? {
            consoleSessionState(locked:locked, users:users)["desktopState"] as? String
        }
        XCTAssertEqual(state(false, [user()]), "unlocked")
        XCTAssertEqual(state(true, [user()]), "locked")
        XCTAssertEqual(state(false, [user(), user(502, console:false)]), "unlocked")
        XCTAssertEqual(state(false, [Any]()), "no_session")
        XCTAssertEqual(state(true, [user(done:false)]), "no_session")
        XCTAssertEqual(state(false, [user(), user(502)]), "unknown")
        XCTAssertEqual(state(false, [user(0)]), "unknown")
        XCTAssertEqual(state(nil, [user()]), "unknown")
        XCTAssertEqual(state(false, nil), "unknown")
        XCTAssertEqual(state(false, ["invalid"]), "unknown")
        XCTAssertEqual(state(false, [["kCGSSessionOnConsoleKey":true, "kCGSessionLoginDoneKey":true]]), "unknown")
    }
}
