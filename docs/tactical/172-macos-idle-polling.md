# 172 — macOS idle polling

Topic: `resident-idle-power`

Status: macOS implemented, VM checks pass. Windows and Linux counterparts
landed in [Tactical 173](173-windows-idle-polling.md) and
[Tactical 174](174-linux-idle-polling.md).

**Decision:** keep the existing safety checks and change only how often they
run. In use, they run as before. Idle, they run about every ten seconds, and
lock, unlock, wake, user switch and every request also run them at once. The
rule is in [AGENTS.md](../../AGENTS.md), "Idle and power behavior".

## Problem

The installed 0.7.6 desktop app used about 6.8% of a core while idle, with
access on, no task and Settings closed: 5.5% in the app, its policy process and
the probes it started, and 1.3% in the root helper. It started
`mc-session-probe` 288 times a minute only to read two I/O Registry values.

## Loops

| Loop | Before | Idle | In use |
|---|---|---|---|
| Resident admission and lock check (`Server.swift`) | 250 ms, one process launch each | 10 s, read in process | 250 ms, read in process |
| Helper status, asked by the resident | 1 s | 10 s | 1 s |
| Root helper main loop (`Broker.m`) | 100 ms | 10 s, or a lock/unlock notification or client | 100 ms while covered, relocking or stopping |
| Presentation file (`ResidentRuntime.swift`) | 1 s | 10 s | 10 s; the app's own changes apply at once |
| Status menu, source build (`StatusMenu.swift`) | 1 s | 10 s | 1 s |
| Desktop app status and update loops (`state_poll.rs`) | 1 s | 10 s, or a change reported by the resident | 1 s, also while Settings is open |
| Input tap for takeover (`PhysicalAvailability.swift`) | Always on, all input including pointer motion, in the input path | Off | Deliberate input only |

"In use" lasts from a request until its task has ended and any covered use has
relocked, plus ten seconds. A connection whose task has ended does not count:
the Tart command transport leaves such connections open.

If the helper cannot register for notifications, or loses them, it uses its
100 ms loop. A stop signal wakes it at once.
An idle helper status may be up to 15 s old. It cannot start covered control:
`MacLockedUse.begin` asks the helper directly, and the helper reads the lock
state itself.

## Input tap

The resident watched all keyboard and pointer input through a tap that macOS
waits on for each event, even while idle. Now the tap runs only in use and
receives only key presses, button presses and scrolling. macOS still waits on it
for those, so that a takeover is recorded before the input reaches an app. A
passive tap would lose that order, and would need Input Monitoring, which Setup
does not ask for.

- Every request starts the tap. It starts on its own thread, so the main queue
  and Stop never wait for it; Desktop admission stays closed for the few
  milliseconds until it runs. The time of the last input is then read again
  from macOS, not carried over from before.
- If macOS disables the tap during a Desktop task, the task pauses until the tap
  runs again.
- While the tap is off, the policy is told that input is unknown, which blocks
  Desktop admission. Settings instead shows whether the tap could start, so an
  idle resident reports no fault.
- An active Desktop task keeps the tap on.
- The Accessibility permission is read again at every check in use. Without it
  Desktop admission is blocked and the tap is removed at once.

The covered-use guardian keeps its own blocking tap for all input, and still
waits for it to work before it unlocks.

## Leftover policy process

A policy process could outlive an app that died. Its final messages failed
because the app was gone, and that error skipped closing the local browser
endpoint, which kept the process alive. `PolicyHost.close` now always closes
it. This code is shared, so Windows and Linux get the fix too.

## Results

**Current, 2026-12-24**, macOS 26.6 ARM64 VM, source build with local signing.
Percent of one core, including exited child processes.

| Build and state | App and policy process | Root helper | App wakeups/s | Child launches |
|---|---|---|---|---|
| Before: resident only, 60 s | 4.2% | Not installed | 52 | Yes, 2.3% of the CPU above |
| After: desktop app, access on, unlocked, Settings closed, 600 s | 0.07% | 0.05% | 2.6 | None |
| After: Settings window left open, 40 s | 0.5% | 0.11% | 8 | None |

Checked live, each starting from an idle app and helper:

- A lock while idle is seen by the next request. Input sent while locked waits
  and has no effect. A lock during a task ends the task before its next action.
- Covered use admits, acts and relocks after completion (at once), lost client
  (0.1 s), killed guardian (0.1 s), killed app (0.2–0.6 s) and frozen app
  (4.4 and 5.1 s, from the existing five-second watchdog).
- Access can be switched on through the real Settings window.

**Open:** takeover by a person's key press or click during covered use. That
code is unchanged and event-driven, but no route in this VM simulates it
([Tactical 165](165-locked-use-agent-experience.md)). The physical Mac has not
been measured with this change. The table was measured before the input tap
change, which has only automated tests so far: a real takeover through the new
tap still needs a live check.

**Open:** the source build's Setup window starts a short process every two
seconds while Screen Recording is missing, because a running process cannot see
a new grant. Checking only when the window is used again would lose the
automatic restart that Setup promises.

The VM has System Integrity Protection off. A crashed app is relaunched with
its Settings window open, so it uses the last row's CPU until that is closed.

## Next

Apply the same change to Windows and Linux. The shared desktop app loops
already support it, but stay at one second there until those residents report
changes. Windows accepts requests outside its monitor loop, so a request must
run the checks itself before it is served.
