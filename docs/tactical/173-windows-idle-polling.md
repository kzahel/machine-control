# 173 — Windows idle polling

Topic: `resident-idle-power`

Status: Windows resident implemented. Admission, startup and shutdown were
reworked after a review; that version has passed only the checks that run
without Windows. The desktop app still polls it every second until
`state_poll.rs` allows ten; see Open.

**Decision:** as on [macOS](172-macos-idle-polling.md), keep the existing safety
checks and change only how often they run. The rule is in
[AGENTS.md](../../AGENTS.md), "Idle and power behavior".

## Loops

| Loop | Before | Idle | In use |
|---|---|---|---|
| Resident safety check (`DesktopHost.cs`, `DesktopMonitor.cs`) | 200 ms | 10 s, or an event | 200 ms |
| Published state | 1 s | With each check, or when asked for | 1 s |
| Global keyboard and mouse hooks (`DesktopActivityMonitor.cs`) | Always on, installed again every second | Off | On, renewed every second |
| Native notices (`DesktopNativePresentation.cs`) | 200 ms | 10 s, or a policy change | Once a second while a countdown shows |
| UAC worker (`DesktopUacWorker.cs`) | 100 ms | 10 s, or a desktop switch | 100 ms |
| Helper update pipe, only if it cannot be created (`DesktopHelperUpdate.cs`) | Retried every 250 ms, without a limit | 12 attempts, 250 ms doubling to 30 s | Same |

"In use" lasts from a request or operator command until every task has ended
and covered use has relocked, plus ten seconds. A connection whose task has
ended does not count.

An idle resident wakes for a session change (lock, unlock, console switch), a
request, an operator command, a request state change, or a Chrome profile that
connects or disconnects. The UAC worker also ends as soon as its resident exits.
If Windows refuses the desktop-switch event, that worker keeps its 100 ms loop.

## Admission

- Every request, and every operator command that can enable access, first runs
  `DesktopGrants.Enter`: check lock and console, refresh the policy's view,
  start the hooks and wait up to one second for them. The admission lock is not
  held while it waits.
- The decision itself then reads lock, console and input activity again, under
  the admission lock (`Decide`). This covers opening, accepting, renewing and
  dispatching, enabling and approving. A renewal reads again after the
  guardian's answer.
- The safety loop reads Windows without that lock. Readings are numbered when
  they begin, and one that began before the last published reading is dropped.
- Stop, pause, turning something off and cancelling wait for none of this. Each
  is counted as a withdrawal before it waits for the lock.
- A command that enables or approves access is refused if a withdrawal came
  after it. The app stamps each command with the system-wide performance counter,
  so this includes the resident's own Stop shortcut and notices, which the app
  learns of later.
- The policy is told that input is unknown whenever the hooks are off, starting,
  failed or stalled, which blocks Desktop admission. Settings instead shows
  whether they could start, so an idle resident reports no fault.
- After a rest, quiet time is counted from what this resident has seen, never
  from a possibly backdated `GetLastInputInfo` time.
- An active Desktop task keeps the hooks on.
- An installation answers only the start that asked for it. A slow one from an
  earlier use is repeated or removed.

## Desktop switches in the UAC worker

Each reported switch makes earlier references stale, whatever its time stamp. A
late report can refuse a request that began just after the switch, which may be
repeated. The desktop is compared before and after the resident's answer, and
only then may the effect happen.

## Startup restore

The desktop app asks for saved access at each poll. After a refusal the resident
keeps what it depended on: lock, console, readiness, and for Browser the
connected and enabled profiles. It does not try again, or stay awake, until one
of those changes. A change wakes the resident, which tells the app to poll.

## Lost relock report

A covered lease normally ends when the unlock service reports the relock. If
that report never comes, the lease ends 20 seconds after the session was seen
locked with the guardian process gone. A guardian that still runs keeps it.

## Threads with a message loop

The hooks, notices and switch watch each own a thread. `DesktopLoopLatch` decides
under one lock whether its loop opens or its owner is already gone, so disposal
during a slow start leaves no loop, hook or subscription behind.

## State age

A state request does not count as use. If the published state is over 1.5 s old,
the loop itself is asked to check and publish. The request waits 400 ms for
that, or 2 s if the reply would otherwise exceed the app's three-second limit. A
stuck loop does not answer, so its true age still reaches the supervisor, which
restarts it after 30 s.

Until the first state is published, a reply says so and gives the time since the
start as its age. It never builds that state itself. The app keeps what it shows,
and restarts a resident that stays so for 30 s.

The resident tells the desktop app when it turns active, if the app asked for
that in its `hello`. An older app or resident works as before.

## Results

**Current, 2026-12-24**, Windows 11 ARM64 VM, source build `fd773fc4`, before the
rework named above, unlocked, no task.
Percent of one core for the resident and its policy process, with a test client
in place of the desktop app. Windows of about 15 s and 20 s, one run each.

| State requested | Before | After | Oldest state seen, after |
|---|---|---|---|
| Every 1 s, as the app does now | 19.2% | 4.4% | 1.05 s |
| Every 10 s | 18.4% | 1.2% | 0.03 s |

`WindowsUnlock.Contracts --idle-live` and `tests/windows/static.ps1` passed on
the reworked commit `25b20824` in the Windows 11 ARM64 VM (2026-12-24):

- `static.ps1`: all five .NET projects built with 0 warnings/errors and passed
  `dotnet format --verify-no-changes`; `WindowsUnlock.Contracts`,
  `WindowsDesktop.Contracts` (including `RetainedPipeProxyFixtures` and all
  idle fixtures), and `admission.test.mjs` (49/49) passed.
- `--idle-live` (signed-in session): request from idle opened as `announcing`,
  both keyboard and mouse hooks were removed when idle, re-armed in 13 ms on
  request, 0 checks ran in 9 s idle, desktop switch reported within 28 ms, and
  lock woke the idle resident immediately.
- Idle CPU at 10 s polling (44.7 s window): 1.3% of one core (1.01% resident +
  0.28% policy process).
- `desktop/src-tauri/src/state_poll.rs` now uses the 10 s idle interval on
  Windows as well.

## Open

- `windows.rs` is type-checked for ARM64 Windows with its tests, but has not been
  linked or run there. The packaged app has not been measured.
- Not run live: the UAC worker as SYSTEM, a covered task and its relock, a lost
  relock report, and takeover by physical input.
- `WindowsUnlock.Contracts --activity-live` still looks for buttons from an older
  notice design, so it was not used.
