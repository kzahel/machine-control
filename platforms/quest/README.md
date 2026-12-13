# Quest Testbed

`quest-testbed` is a project-neutral CLI for diagnosing and safely driving a
physical Meta Quest over Android Debug Bridge. It selects an authorized Quest,
reports device and battery state, installs and launches already-built APKs,
collects screenshots and logs, and wraps tests in a recoverable headset lease.

This directory is the canonical public source. The former `quest-testbed`
repository is retained only as legacy history and a possible future generated
distribution.

The consuming project owns its build, application arguments, assets, host XR
runtime, and acceptance assertions. This repository owns the physical-device
contract: authorization, selection, power/proximity preparation, recovery,
and teardown.

## Prerequisites

1. Enable Developer Mode and USB debugging on the Quest.
2. Install Android SDK Platform Tools on the controller.
3. Connect the headset over USB. On Linux, install the appropriate Oculus USB
   udev rule and ensure the user can access the device.
4. Put on the headset, accept the controller's RSA prompt, and choose
   **Always allow from this computer**.
5. Install Python 3.10 or later.

Android documents the RSA authorization and serial-selection behavior in its
[ADB guide](https://developer.android.com/tools/adb). ADB authorization is
per controller; this repository contains no device credentials or serials.

### Recover a missing ADB authorization prompt

An `unauthorized` ADB state proves that the controller has requested
authorization; it does not prove that Horizon OS actually displayed the RSA
dialog. If the headset is visible over USB and `quest doctor` reports
`unauthorized`, but no prompt appears after reconnecting or restarting ADB:

1. Disconnect USB.
2. In the Meta Horizon mobile app, turn Developer Mode off for the headset and
   then turn it on again.
3. Reconnect USB while the headset is awake and at the Home environment.
4. Re-run `quest doctor`, accept the RSA prompt, and select **Always allow from
   this computer**.
5. Re-run `quest doctor` and require the authorization check to pass. If the
   prompt is still absent, reboot the headset and repeat the reconnect once.

Do not delete or regenerate the controller's `~/.android/adbkey` as a routine
recovery step. That changes the controller identity and invalidates its grants
on every Android-family target that uses the same key.

**Current — live-tested 2026-08-16:** A Quest enumerated over USB and remained
`unauthorized` while repeated device reconnects, ADB server restarts, and a
Horizon OS system update failed to display the RSA dialog. The controller key
had not changed. Turning Developer Mode off and on in the Meta Horizon mobile
app restored the prompt; accepting it returned every Quest doctor check to
pass.

AOSP expires inactive user-approved ADB keys according to
`adb_allowed_connection_time`; its
[framework default is `604800000` ms (seven days)](https://android.googlesource.com/platform/frameworks/base/+/4e984e55033439223fb45e91a561b85e57248067/core/java/android/provider/Settings.java),
and its
[ADB key store applies that window to “Always allow” grants](https://android.googlesource.com/platform/frameworks/base/+/master/services/core/java/com/android/server/adb/AdbDebuggingManager.java).
The live Quest returned an unset value for that global setting, consistent
with using a framework default. The incident did not measure the idle period
or inspect Meta's framework build, so seven-day expiration is a plausible
trigger, not a proven Horizon OS cause.

## Start safely

From the machine-control checkout root:

```bash
platforms/quest/bin/quest doctor
platforms/quest/bin/quest status
platforms/quest/bin/quest probe
```

On Windows PowerShell:

```powershell
& "$HOME\code\machine-control\platforms\quest\bin\quest.ps1" doctor
```

Pass `--serial SERIAL` or set `QUEST_TESTBED_SERIAL` when multiple Quest
headsets may be attached. The CLI rejects emulators and unrelated Android
devices rather than operating the first device returned by ADB.

## Authenticated wireless ADB

Quest 3 can use Android's standard ADB-over-TCP route without root. Bootstrap
and bind it to the exact headset over an authorized USB connection:

```bash
quest wireless status
quest wireless enable
# USB may now be disconnected.
quest doctor
quest wireless disable
```

`wireless enable` requires the selected transport to be USB, confirms that
Horizon OS reports wireless ADB support and `ro.adb.secure=1`, refuses while a
Quest lease is active, accepts only a private non-link-local `wlan0` address,
starts port 5555, connects, and requires the network endpoint to report the
same device identity and Quest profile. It then writes the endpoint and
identity to a mode-`0600` controller-local record under
`QUEST_TESTBED_STATE_DIR`; no address or serial enters the repository.

When the configured USB serial is absent, ordinary Quest commands reconnect
the recorded endpoint and revalidate its authorization, identity, and headset
profile before using it. A missing, unauthorized, changed, or non-Quest
endpoint fails closed. `wireless disable` returns `adbd` to USB mode and clears
the local record. Enable and disable both refuse during an active test lease so
transport changes cannot strand lease cleanup.

This is a temporary trusted-LAN route. The current Quest exposes neither a
persistent TCP port nor a supported Horizon OS pairing workflow through this
CLI; after an `adbd` or headset restart, reconnect USB and run `wireless
enable` again. Android documents the underlying
[`adb tcpip 5555` workflow](https://developer.android.com/tools/adb#wireless).
Do not forward the listener beyond a trusted local network.

**Current — live-tested 2026-08-16:** The updated Quest reported wireless and
QR-pairing support, secure ADB, no active wireless setting, and no persistent
TCP property. `wireless enable` established port 5555, matched the wireless
endpoint to the USB-observed device identity, and passed the full Quest doctor
through that endpoint. The controller-local state file had mode `0600`.
An isolated host ADB server with no USB transport then ran the ordinary pinned
common doctor: it reconnected the receipt, reported `transport: wireless`, and
passed every check. The physical cable remained attached during that isolated
inventory proof.

## Transactional test session

The preferred interface is `session`. It records the original Android
settings on the Quest before changing them, installs any requested reverse
ports, wakes the headset, runs the project command, and restores the settings,
proximity sensor, package state, reverse ports, and headset sleep state on
every ordinary exit path.

```bash
bin/quest session \
  --stop-package com.example.game \
  --reverse tcp:9757=tcp:9757 \
  -- ./project-owned-headset-test.sh
```

The child receives `QUEST_TESTBED_SERIAL`, `ANDROID_SERIAL`,
`QUEST_TESTBED_ADB`, and `QUEST_TESTBED_SESSION_ACTIVE=1`.

For a project script that must build before waking the headset, use an external
lease and pass the script's PID. Always arrange `end` in the script's cleanup
trap or `finally` block:

```bash
quest="$PWD/platforms/quest/bin/quest"  # from the checkout root
serial="$($quest serial)"
$quest --serial "$serial" begin --owner-pid "$$" \
  --stop-package com.example.game
trap '$quest --serial "$serial" end' EXIT INT TERM
```

If a controller or script dies after preparation, the journal remains at
`/data/local/tmp/quest-testbed-session.json`. `doctor` reports it. A later
lease from the same controller automatically repairs a dead-PID external or
transactional lease. Use `recover` explicitly for other cases; recovering a
foreign-controller journal requires `--force` so an active test is not
silently disrupted.

## Device commands

```text
serial                         Print the selected Quest ADB serial
probe                          Print one stable lifecycle state
status [--json]                Report device, battery, settings, and lease state
doctor [--json]                Diagnose ADB, authorization, safety, and recovery
wireless status [--json]       Report support, transport, and verified state
wireless enable [--json]       Enable and verify temporary secure ADB over Wi-Fi
wireless disable [--json]      Return to USB-only ADB and clear local state
session [options] -- COMMAND   Run a transactional headset test
begin [options]                Start a recoverable external-script lease
end                            Restore this controller's lease and sleep
recover [--force]              Restore an interrupted lease
wake | sleep                   Android wake key | release proximity and sleep
dismiss-dialogs                Dismiss known Meta test-blocking system panels
install APK                    Install an already-built APK
launch PACKAGE [options]       Launch by component, intent, URI, or launcher
stop PACKAGE                   Force-stop one explicit package
screenshot OUTPUT [options]    Capture the headset display; exit 3 if blank
logcat [OUTPUT] [options]      Save a bounded, optionally filtered log snapshot
metrics [--json]               Read-only thermal, clock, and VrApi snapshot
push LOCAL REMOTE              Copy a file or directory to the Quest
pull REMOTE [LOCAL]            Copy a file or directory from the Quest
reverse LOCAL REMOTE           Install an ADB reverse mapping
reverse-remove LOCAL           Remove an ADB reverse mapping
shell [--timeout S] [--] COMMAND [ARG...]
                               Run an explicit Quest shell command
```

### Launch

`launch PACKAGE` without `--component`, `--action`, or `--data` resolves the
package's `MAIN`/`LAUNCHER` activity with `cmd package resolve-activity
--brief` and starts it with `am start -n`, so `--wait` (`am start -W`),
`--category`, and `--string-extra KEY=VALUE` apply. Each argument is quoted
for the device shell, so extras may contain spaces or shell metacharacters.
`monkey` is a fallback only when resolution fails and none of those options
was requested; otherwise the command fails and asks for `--component`. `am
start` is bounded by `--timeout SECONDS` (default 60, `0` disables), and an
`Error` or non-`ok` `Status:` line returns exit 1.

### Shell timeout

`shell --timeout SECONDS -- COMMAND` joins the command into one script and
runs it as `timeout -k 2 SECONDS sh -c '<script>'` on the headset, so shell
operators stay under the same deadline. The controller bounds the local adb
client a few seconds longer in case the transport itself wedges. Either
expiry returns exit 124. Use it inside leases so a hung device command cannot
hold the lease open.

### Screenshot

`screenshot OUTPUT [--display ID] [--allow-black]` captures raw pixels with
`screencap`, encodes the PNG on the controller, and treats a frame as blank
when fewer than 0.01% of pixels have a color channel above 16/255. A blank
frame is still written, but the command exits 3 with a diagnosis from
`dumpsys power` and `dumpsys vrpowermanager`; `--allow-black` turns that into
a warning and exit 0. An asleep headset returns no image at all and fails.
`--display` passes a SurfaceFlinger physical display id from `dumpsys
SurfaceFlinger --display-id`. When the raw format is unsupported, the device
encodes the PNG and blank detection is skipped with a warning.

### Logcat

`logcat OUTPUT` keeps the newest `--lines N` lines (default 400; `0` keeps
every buffered line). `--package P` filters by the installed package's UID
(`logcat --uid`), so it captures every process of that app, including one
that already exited; an uninstalled package fails instead of silently
writing an unfiltered log. `--tag TAG` (repeatable) keeps only those tags.
`--since` accepts a duration such as `90s`, `5m`, or `1h`, measured on the
headset clock, or a literal logcat time. `--clear` clears the log buffers,
after saving `OUTPUT` when one is given; `logcat --clear` alone is the usual
way to start a run with an empty log.

### Metrics

`metrics [--json] [--vrapi-lines N]` is read-only. Each probe is independent
and reports `available: false` with a reason instead of failing:

- power: Android wakefulness and the `vrpowermanager` state;
- battery level and charging;
- `dumpsys thermalservice` status, per-sensor temperatures, and the maximum
  per sensor type;
- GPU `gpuclk`, `max_gpuclk`, `gpu_busy_percentage`, `temp`, and
  `thermal_pwrlevel` under `/sys/class/kgsl/kgsl-3d0`;
- per-core `cpufreq` current and maximum frequency; and
- the newest `VrApi` once-per-second performance lines (FPS, stale frames,
  app and CPU/GPU frame time, utilization) when an immersive app is running.

`doctor --json` emits a minimized `machine-control-doctor/v0` document for the
common outer `target status|doctor|capabilities` surface. It identifies Quest
as an Android-family XR headset while preserving headset-specific lifecycle,
proximity, battery, and lease policy here. It omits the serial, controller, and
lease-owner details retained by the human-oriented doctor.

`sleep` means Android sleep/standby, not a full shutdown. Android defines
`KEYCODE_SLEEP` and `KEYCODE_WAKEUP` as idempotent sleep and wake keys. A full
shutdown is intentionally absent because ADB cannot power a shut-down Quest
back on.

## Safety policy

- The default minimum battery threshold is 15% when the headset is not
  charging. Override it with `--min-battery` or
  `QUEST_TESTBED_MIN_BATTERY` only for a deliberate test.
- Cleanup always normalizes `debug.oculus.disableProximity` to `0`, releases
  the `vrpowermanager` virtual proximity override, verifies the release, and
  sleeps unless `--keep-awake` was explicit. A release that Horizon OS still
  reports as forced keeps the recovery journal and fails cleanup.
- Package cleanup is opt-in and exact. There is no generic process-name sweep.
- The Oculus proximity property and VR power-manager broadcasts are
  Meta-specific shell hooks rather than stable public Android APIs. They are
  capability-probed and best effort; standard ADB transport and key events
  remain the recovery path.
- Do not commit serials, account data, private APKs, or controller-local
  configuration. `config.local` is ignored for environment overrides.

## Horizon OS proximity and capture behavior

`status` and `doctor` read `dumpsys vrpowermanager` when the service exists.
`doctor` warns when `debug.oculus.disableProximity` is set or the virtual
proximity state is still forced (`CLOSE` or `FAR`) without a live lease.

| Broadcast action (`com.oculus.vrpowermanager.*`) | Observed effect |
| --- | --- |
| `prox_close` | Virtual `CLOSE`, `HEADSET_MOUNTED`, mount wake lock held, physical detector disabled |
| `prox_far` | Virtual `FAR`, `HEADSET_UNMOUNTED`, forced-unmounted wake lock held |
| `automation_disable` | Virtual `DISABLED`, both forced locks released, physical detector re-enabled |
| `prox_open` | No registered receiver; no effect |

The lease uses `prox_close` while active and `automation_disable` for
release. `prox_open` is sent only as a fallback when a build ignores
`automation_disable`.

The immersive compositor shows nothing while `vrpowermanager` is not
`HEADSET_MOUNTED`, even though Android reports `Awake`, the display state is
`ON`, and the XR activity is still the top resumed activity. `screencap` then
returns a blank frame at full panel size. Asleep (`STANDBY`), it returns no
bytes. After `prox_close` re-mounts the headset, content returned within 2–4
seconds.

**Current — live-tested 2026-12-09 on Quest 3, Horizon OS build
UP1A.231005.007.A1:** `dumpsys activity broadcasts` listed receivers for
`prox_close`, `prox_far`, `automation_disable`, `wake`, `release_wake`,
`unmounted_wake`, and `release_unmounted_wake`, but not `prox_open`. The
previous cleanup therefore left `Virtual proximity state: CLOSE` with a mount
wake lock held while `doctor` passed on the property alone.
`automation_disable` released the override from `CLOSE` and `FAR`, awake or
asleep, and the headset stayed asleep. With an OpenXR app running, `screencap`
captured full stereo content while mounted. It returned a blank 4128x2208 frame
under `FAR` or `DISABLED`, where the only lit values were a few level-1 dither
pixels, and an empty result while asleep. Capturing the primary display
needed no display id or root. `session` cleanup, SIGTERM interruption, and
`recover` after a SIGKILLed session each ended asleep with the virtual
proximity override `DISABLED` and the physical detector re-enabled. Thermal,
KGSL, cpufreq, and VrApi metric sources were all readable as the shell user.

## Outer BLE HID (Pico Hands)

A Pico Hands dongle (`providers/usb-hid`, `bin/machine-control hid`) can be
paired hands-free to an already-authorized Quest over BLE using the `full`
profile (keyboard, mouse, consumer control, touchscreen, and gamepad):

```bash
platforms/quest/bin/quest begin --keep-awake
bin/machine-control hid ble pair <slot> --name quest --profile full --timeout-s 180
platforms/quest/bin/quest shell 'am start -n com.android.settings/.Settings\$BlueToothPairingActivity'
```

1. Confirm `Pico-HID-<slot>` appears in the 500x800 pairing panel (via
   `quest screenshot` or `dumpsys activity com.android.settings`) and tap its
   row with `quest shell "input tap <x> <y>"`. (Retry once if the first BLE
   connection attempt hits `HCI_ERR_CONN_FAILED_ESTABLISHMENT`.)
2. When `com.android.settings/.bluetooth.BluetoothPairingDialog` gains focus
   (`dumpsys window | grep mCurrentFocus`), tap the `Pair` button (or read exact
   bounds from `uiautomator dump`).
3. Verify bonding in `dumpsys bluetooth_manager` (`Bonded devices`) and
   `bin/machine-control hid ble slots` (`connected: true`, `cccd_mask: 62`),
   then run `platforms/quest/bin/quest end`.

**Live-tested 2026-12-13 (Quest 3, Pico Hands v0.9.2, `full` profile):** Quest
bound all five BLE HID devices (`Keyboard`, `Mouse`, `Consumer Control`,
`Touchscreen`, and `Gamepad`), delivered keyboard/mouse/gamepad events in
`getevent`, and routed both BLE mouse and gamepad input into Horizon OS system
dialogs. Blind approval of a USB-debugging RSA modal while the headset is asleep
or unobserved is not guaranteed.

## Environment

| Variable | Purpose |
| --- | --- |
| `QUEST_TESTBED_SERIAL` | Preferred Quest ADB serial |
| `ANDROID_SERIAL` | Standard ADB serial fallback |
| `QUEST_TESTBED_ADB` | Explicit ADB executable |
| `QUEST_TESTBED_MIN_BATTERY` | Default unpowered battery threshold |
| `QUEST_TESTBED_STATE_DIR` | Controller-local locks and private wireless endpoint state |
