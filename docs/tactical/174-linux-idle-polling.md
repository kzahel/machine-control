# 174 — Linux idle polling

Topic: `resident-idle-power`

Status: implemented with automated tests on macOS. Not yet run on Linux.

**Decision:** as on macOS ([Tactical 172](172-macos-idle-polling.md)), keep the
existing safety checks and change only how often they run. The rule is in
[AGENTS.md](../../AGENTS.md), "Idle and power behavior".

## Loops

| Loop | Before | Idle | In use |
|---|---|---|---|
| Root activity observer (`activityd.py`) | 500 ms, two `loginctl` launches each | Blocked until a client asks; no input device open | 500 ms, logind read in process |
| Provider worker (`work.py`) | 20 ms after the first task | Blocked until work or an accessibility event | Same; at most one event batch per 20 ms |
| Activity sample (`Desktop.poll_activity`) | 250 ms | 10 s, without opening devices | 250 ms |
| Session, policy and status (`Desktop.monitor`) | 1 s | 10 s, or a lock, switch or wake signal | 1 s |
| Covered-use status (`LockedUse.refresh`) | 1 s, one thread each | 10 s | 1 s |
| Notice heartbeat (`notice.py`) | 500 ms | One answer per status, so 10 s | 500 ms |
| Policy, owner and browser writers | 100 ms | Blocked | Blocked between frames |
| Client, notice and locked-credential readers | 200–500 ms | Blocked | Blocked between messages |

`cadence.py` owns the pace. "In use" is an unfinished request, provider work,
covered use until its relock is verified, setup or enrollment, and ten seconds
after the last request or operator command. Status polls do not count.

## Requests from idle

A request or operator command that arrives while idle is held until a session
observation, a notice answer, an activity sample and a covered-use status, all
started after it arrived, are in. Requests keep their order. After 2.5 seconds
it runs anyway, under the ordinary two-second age limits, so whatever did not
answer counts as lost and admission is refused. If the session observation is
what did not answer, the console state is cleared to unknown before any held
command runs, so none can act on the unlocked console seen before.

- While idle, the policy is told that input is unknown. Settings shows the
  observer's last state in use, so a sleeping observer is not shown as a fault.
- Commands that take access away never wait: Stop, pause, turning a surface Off,
  and turning off startup access, Browser while locked or covered access. A held
  command that one of these overtakes is refused, so it cannot undo it. The app
  still sends its commands one at a time, so its own pause follows a command it
  is already waiting for; Stop from its shortcut, tray or window does not.
- The app repeats a pending startup restore at each status poll. That is not
  use: a repeat does not prolong the fast checks. From idle it starts them only
  if the console, the safety controls or another fact it depends on changed
  since the last attempt, and is refused otherwise. The app does not wake its own
  status loop for it.
- Signals only shorten the delay. Losing one never admits a request.

## Status age

The desktop app restarts a resident whose status is over 30 seconds old and
does not restore access from one over 3 seconds old. An idle resident publishes
every ten seconds, so a status poll now asks the coordinator to publish again
once the status is 1.5 seconds old. A hung coordinator cannot, and the reply
then carries the old status with its true age.

The state reports `polling`. The resident also writes `{"event":"changed"}` to
an app that asked for it in `hello`, each time it wakes.

## Observer reads logind by method calls only

The service unit sets `MemoryDenyWriteExecute`. GLib signal callbacks may need
such memory, so the root observer subscribes to nothing. It reads logind when a
client asks and every 500 ms while one watches.

## Validation

`tests/desktop/test_linux_idle_polling.py` runs the real `Desktop`, admission
policy and owner channel on a virtual clock, with GLib, D-Bus and child
processes replaced. Requests also go through the real client, operator,
recovery and notice readers, and the root observer opens a real character
device. Breaking each wake, gate, age limit, Stop fence, device close, lease
renewal and end marker in turn made it fail.

**Current, 2026-12-24 (Ubuntu 24.04.4 Wayland ARM64 VM, commit `60ebdc2b`):**

- Unit suites on real Linux (Python 3.12.3, PyGObject 3.48.2): 188 passed, 0
  skipped (idle polling 59, activity 8, access 23, shutdown 1, plus 97 across
  nine other Linux suites).
- `activityd.py` under its real systemd sandbox (`MemoryDenyWriteExecute=yes`):
  in-process logind read matches `loginctl`; 0 `loginctl` launches (down from
  40 in 12 s); 0 `/dev/input` fds while idle (3 open in 8 ms on watch, closed
  4.45 s after); observer idle CPU **3.1% -> 0.0%**, wakeups/s **11.3 -> 0**.
- Full stack idle with access on (resident + notice + policy + observer): CPU
  **4.16% -> 0.37%**, wakeups/s **122.5 -> 10.1**, `stateAgeMs` max 1254 ms.
- Live behavior: task from idle (353 ms), Stop from idle (14 ms), notice
  `SIGTERM` while idle (27 ms exit, access off by 61 ms), `SIGKILL` child exit
  (7 ms), lock/unlock signals (384 ms / 859 ms).
- `desktop/src-tauri/src/state_poll.rs` now uses the 10 s idle interval on
  Linux as well.

**Open:**

- Not yet run live on Linux: `cargo test` for `linux.rs` (`cargo` not installed
  in the VM), user switching, suspend/resume, covered use and relock, and Stop
  from the notice, tray, or shortcut.
- Pre-existing issue reproduced on both `8a5d2a28` and `60ebdc2b`: sending
  `SIGTERM` directly to the resident while its operator pipe is open aborts
  Python (`_enter_buffered_busy`, exit -6); closing the pipe exits cleanly.
- An app update does not replace an installed root observer. The old one works
  with the new resident, but keeps launching `loginctl` until a person runs
  **Set up activity observer** again.
- While a screen is shared, `portal.py` converts and PNG-encodes every screen
  update, also when idle, although only a capture needs one. Nothing is encoded
  while the screen does not change or sharing is off. The likely fix is to keep
  the last raw RGB frame in the `appsink` and encode it in `Portal.capture`.
