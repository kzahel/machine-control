import XCTest
import CoreGraphics
@testable import macui
final class PhysicalAvailabilityTests: XCTestCase {
    func testPointerMotionIsNotDeliberateTakeover() {
        for type in [CGEventType.mouseMoved, .leftMouseDragged, .rightMouseUp, .keyUp] {
            XCTAssertFalse(LockedUseSafety.deliberate(type))
        }
        for type in [CGEventType.keyDown, .leftMouseDown, .rightMouseDown, .scrollWheel] {
            XCTAssertTrue(LockedUseSafety.deliberate(type))
        }
    }
    func testOrdinaryTapSeesOnlyDeliberateInputBeforeItIsDelivered() throws {
        let mode = PhysicalInputGuard.Mode.observing
        // Listen-only would record a takeover late and need Input Monitoring.
        XCTAssertEqual(PhysicalInputGuard.Mode.options, .defaultTap)
        let deliberate: [CGEventType] = [.keyDown, .leftMouseDown, .rightMouseDown, .otherMouseDown, .scrollWheel]
        XCTAssertEqual(mode.mask, deliberate.reduce(0) { $0 | CGEventMask(1) << $1.rawValue })
        XCTAssertEqual((PhysicalAvailability().makeTap() as? PhysicalInputGuard)?.mode, .observing)
    }
    func testCoveredTapStillBlocksEveryInput() {
        // The covered guardian uses the default mode.
        let mode = PhysicalInputGuard(safety:LockedUseSafety()).mode
        XCTAssertEqual(mode, .blocking)
        XCTAssertEqual(PhysicalInputGuard.Mode.options, .defaultTap)
        let every: [CGEventType] = [.keyDown, .keyUp, .flagsChanged, .mouseMoved,
            .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp, .otherMouseDown, .otherMouseUp,
            .leftMouseDragged, .rightMouseDragged, .otherMouseDragged, .scrollWheel]
        XCTAssertEqual(mode.mask, every.reduce(0) { $0 | CGEventMask(1) << $1.rawValue })
    }
    func testPhysicalInputDuringDispatchIsVisibleWithoutMainQueueTick() {
        let activity = PhysicalAvailability(); activity.enable()
        var time = 100.0; activity.now = { time }
        activity.recordPhysical(); activity.arm(baseline:100)
        XCTAssertNil(activity.interruption)
        time = 101; activity.recordPhysical()
        XCTAssertEqual(activity.interruption, "physical_presence")
        activity.disarm(); XCTAssertNil(activity.interruption)
    }
    func testSyntheticClassificationAndThreadSafeActivityTimestamp() {
        XCTAssertFalse(LockedUseSafety.physical(sourcePID:321))
        XCTAssertTrue(LockedUseSafety.physical(sourcePID:0))
        let activity = PhysicalAvailability(); activity.now = { 123 }
        activity.recordPhysical(); XCTAssertEqual(activity.physicalAt, 123)
    }

    /// Plain ports: these tests must never hook a person's real input.
    private final class Ports {
        private let lock = NSLock()
        private var made: [CFMachPort] = []
        var duringCreate: () -> Void = {}
        var all: [CFMachPort] { lock.lock(); defer { lock.unlock() }; return made }
        lazy var calls = PhysicalInputGuard.Calls(create:{ [unowned self] _ in
            let port = CFMachPortCreate(nil, { _, _, _, _ in }, nil, nil)!
            lock.lock(); made.append(port); lock.unlock()
            duringCreate()
            return port
        }, enable:{ _, _ in }, isEnabled:{ CFMachPortIsValid($0) })
    }
    private struct Weak { weak var value: PhysicalInputGuard? }
    /// A tap's thread is all that keeps a dropped guard alive.
    private func assertEnded(_ guards: [Weak], _ ports: Ports, line: UInt = #line) {
        let deadline = Date(timeIntervalSinceNow:10)
        while guards.contains(where: { $0.value != nil }), Date() < deadline { usleep(2000) }
        XCTAssertEqual(guards.filter { $0.value != nil }.count, 0, "A tap thread survived", line:line)
        XCTAssertFalse(ports.all.contains(where: CFMachPortIsValid), "A tap survived", line:line)
    }

    func testStopAtEachStepOfAStartEndsTheTap() {
        for step in ["before", "creating", "between ready and run", "running"] {
            let ports = Ports()
            var target: PhysicalInputGuard? = PhysicalInputGuard(safety:LockedUseSafety(), mode:.observing, calls:ports.calls)
            let held = Weak(value:target)
            let finished = expectation(description:step)
            if step == "before" { target?.stop() }
            if step == "creating" { ports.duringCreate = { held.value?.stop() } }
            target?.begin {
                if step == "between ready and run" { held.value?.stop() }
                finished.fulfill()
            }
            wait(for:[finished], timeout:5)
            if step == "running" {
                usleep(20_000)
                XCTAssertEqual(target?.healthy, true)
                target?.stop()
            }
            XCTAssertEqual(target?.healthy, false, step)
            target = nil
            assertEnded([held], ports)
        }
    }

    func testRapidStartAndStopLeavesNoTapOrThread() {
        let ports = Ports()
        var guards: [Weak] = []
        for index in 0..<400 {
            let target = PhysicalInputGuard(safety:LockedUseSafety(), mode:.observing, calls:ports.calls)
            guards.append(Weak(value:target))
            target.begin {}
            usleep(UInt32(index % 40) * 5)
            target.stop()
            XCTAssertFalse(target.healthy)
        }
        assertEnded(guards, ports)
    }

    func testCoveredStartWaitsForAWorkingTap() throws {
        let ports = Ports()
        let working = PhysicalInputGuard(safety:LockedUseSafety(), calls:ports.calls)
        try working.start()
        XCTAssertTrue(working.healthy)
        working.stop()
        XCTAssertFalse(working.healthy)
        var calls = ports.calls; calls.create = { _ in nil }
        XCTAssertThrowsError(try PhysicalInputGuard(safety:LockedUseSafety(), calls:calls).start())
    }
}
