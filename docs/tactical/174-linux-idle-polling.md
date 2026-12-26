# 174 — Linux idle polling

Topic: `resident-idle-power`

Status: implemented and measured in a Linux VM. Live checks listed under "Open"
remain.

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
- An AppImage update still does not replace an installed root observer. Choose
  **Set up activity observer** again after one.

## Follow-ups to the first Linux run

**Current, 2026-12-25 (Ubuntu 24.04.4 Wayland ARM64 VM):**

- **Shared screen.** The live pipeline now ends in the newest raw RGB frame, and
  `Portal.capture` encodes that one as PNG. Row padding comes from the buffer's
  own layout. In a real portal session at 1280x800 with a window repainting
  continuously and nobody capturing, the sharing process used **4.1-6.9%** of a
  core in three runs, against **48-68%** before. A capture now takes 60-170 ms
  instead of 1-4 ms.
  `videoconvert` stays: without it the same load cost 1.6% instead of 3.9% in a
  direct Mutter stream, but a capture took 200 ms instead of 75 ms, and the
  stream would have to copy or hold the compositor's own buffers.
- **Unchanged screen.** A second capture of an unchanged screen used to wait two
  seconds and fail, because the compositor sends a frame only when something
  changes and the first capture had taken it. `Portal.capture` now waits 100 ms
  for a newer frame and otherwise returns the last one, which GStreamer keeps
  until the pipeline stops. The first frame still gets two seconds, and an ended
  or failed stream is refused. So is one whose PipeWire daemon has gone:
  `pipewiresrc` 1.0.5 reports nothing then, so the portal's descriptor is polled
  for a hangup. Checked with real `pipewiresrc` streams on Ubuntu 24.04 ARM64
  and in a live GNOME Wayland `xdg-desktop-portal` session (`linux-portal-probe.py`,
  2026-12-26: 1280x800 RGB PNGs, `idleCpuPercent` 0.08% on a quiet screen,
  first/second captures 61–70 ms, and three consecutive unchanged-screen
  captures 143–172 ms with `completed: true`).
- **Exit on `SIGTERM`.** The resident reads and writes the operator pipes by
  descriptor instead of through `sys.stdin` and `sys.stdout`, and shutdown wakes
  the reader. With the pipe still open it exits 0 in 0.3-0.5 s; before, it
  aborted with -6. A reply nobody reads aborted the same way and no longer does.
- **Observer upgrade.** The Debian `postinst` runs the packaged installer when
  its receipt exists, the unit is enabled and systemd is running. A refusal is
  reported and never fails the package. `prerm` uninstalls the observer when the
  package is removed. Checked by upgrading the published 0.7.6 package to a
  repack with these files, in a separate dpkg database: never installed, earlier
  observer, disabled, edited by hand, no systemd, and removal. The new observer
  answered the console user after the upgrade.
- **Suites.** All Linux suites pass on real Linux, 223 tests. One observer test
  gave four reads a fixed 0.2 s and failed now and then, with and without these
  changes; it now waits for the reads.
