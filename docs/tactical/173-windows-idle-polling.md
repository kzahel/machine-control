# 173 — Windows idle polling

Topic: `resident-idle-power`

Status: Windows resident implemented, VM checks pass. The desktop app still
polls it every second until `state_poll.rs` allows ten; see Open.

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
request, an operator command, or a request state change. The UAC worker also
ends as soon as its resident exits. If Windows refuses the desktop-switch
event, that worker keeps its 100 ms loop.

## Admission

- Every request and operator command first runs `DesktopGrants.Enter`: check
  lock and console, refresh the policy's view, start the hooks and wait up to
  one second for them. Stop does not wait for any of this.
- The policy is told that input is unknown whenever the hooks are off, starting,
  failed or stalled, which blocks Desktop admission. Settings instead shows
  whether they could start, so an idle resident reports no fault.
- After a rest, quiet time is counted from what this resident has seen, never
  from a possibly backdated `GetLastInputInfo` time.
- An active Desktop task keeps the hooks on.

## State age

A state request does not count as use. If the published state is over 1.5 s old,
the loop itself is asked to check and publish. The request waits 400 ms for
that, or 2 s if the reply would otherwise exceed the app's three-second limit. A
stuck loop does not answer, so its true age still reaches the supervisor, which
restarts it after 30 s.

The resident tells the desktop app when it turns active, if the app asked for
that in its `hello`. An older app or resident works as before.

## Results

**Current, 2026-12-24**, Windows 11 ARM64 VM, source build, unlocked, no task.
Percent of one core for the resident and its policy process, with a test client
in place of the desktop app. Windows of about 15 s and 20 s, one run each.

| State requested | Before | After | Oldest state seen, after |
|---|---|---|---|
| Every 1 s, as the app does now | 19.2% | 4.4% | 1.05 s |
| Every 10 s | 18.4% | 1.2% | 0.03 s |

`WindowsUnlock.Contracts --idle-live`, in the same VM's signed-in session:

- Idle hooks receive no input. A request from idle had healthy hooks after 10
  and 20 ms (two runs), and they stop again after it ends.
- A lock woke the idle resident about 1 ms after Windows reported it locked.
- Desktop switches, including the lock's, are reported to the watch that the
  UAC worker uses. This ran as the signed-in user, not as SYSTEM.

`WindowsDesktop.Contracts` covers the same rules with a controlled clock,
including a stuck loop, hooks that fail to start, and bounded retries.

## Open

- `desktop/src-tauri/src/state_poll.rs` keeps Windows at one second. `windows.rs`
  now reports commands, resident changes, exit and finished setup to it, so it
  can use ten.
- `windows.rs` is type-checked for ARM64 Windows with its tests, but has not been
  linked or run there. The packaged app has not been measured.
- Not run live: the UAC worker as SYSTEM, a covered task and its relock, and
  takeover by physical input.
- `WindowsUnlock.Contracts --activity-live` still looks for buttons from an older
  notice design, so it was not used.
