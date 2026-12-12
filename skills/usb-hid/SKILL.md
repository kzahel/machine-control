---
name: usb-hid
description: Drive a target through Pico Hands, a registered wireless HID dongle (Pico 2 W keyboard, mouse, consumer-control, touchscreen and gamepad over USB, or over Bluetooth LE to up to sixteen paired TVs/phones/computers, commanded over Wi-Fi) for bootstrap, BIOS/UEFI, OS installers, OOBE/Setup Assistant, TVs and locked-down devices. Use when no target-native controller is available or the task explicitly authorizes this outer route.
---

# Pico Hands (wireless USB + BLE HID dongle)

**Pico Hands** is the name of the `providers/usb-hid` dongle. Skill name,
commands, registry platform (`usb-hid`), and environment variables are
unchanged.

The dongle is plugged into the target's USB port and acts as an ordinary
keyboard, boot mouse, absolute pointer, and Consumer Control device, and
with firmware 0.6.0 also as a touchscreen and a gamepad. The
controller sends it authenticated HTTP/JSON commands over Wi-Fi, either
directly on the LAN or through an optional relay that the dongle reaches
with an outbound `wss://` connection. Firmware 0.4.0 and later can also send the same
keyboard, relative mouse, and consumer input over Bluetooth LE to one of
sixteen paired host slots (0.8.0+; six on 0.4.0–0.7.0) and switch slots remotely (see [BLE hosts](#ble-hosts));
0.6.0 adds the touchscreen and gamepad there too.
The client
and firmware are in [`providers/usb-hid`](../../providers/usb-hid/README.md);
use `providers/usb-hid/bin/hidctl` from this checkout, or the same client
through the common CLI as `bin/machine-control hid ...`.

## Two equivalent entry points

```sh
providers/usb-hid/bin/hidctl --dongle ID status
bin/machine-control --target ID hid status      # same hidctl, same output and exit code
```

`bin/machine-control hid` runs `hidctl` with the arguments after `hid`.
Global `--target ID` becomes `--dongle ID` and global `--registry PATH`
becomes `--registry PATH`, unless the same option follows `hid`.
`--claim`, `--workspace`, and `--inventory-provider` are not forwarded: the
dongle is an outer route, not a claimed target. `bin/machine-control hid
--help` works offline. Every `hidctl ...` example below can be written as
`bin/machine-control [--target ID] hid ...`.

## Choose the route

This is an **outer route**, for when the target cannot yet run or reach its
own controller:

- BIOS/UEFI setup, boot menus, and firmware dialogs;
- OS installers, Windows OOBE, macOS Setup Assistant, and first-boot wizards;
- freshly reset, locked-down, or kiosk devices; TVs and media players
  (Consumer Control);
- recovery when the resident controller is down.

When a target-native route is healthy, use it instead: the resident
controller, XCTest, ADB/UIAutomator, CDP, or Computer Use. Those routes give
semantics and verified effects. The dongle provides delivery only. Do not
switch to the dongle silently because an inner route failed. Report the
failure and use the dongle only when the task authorizes this outer route.
For a managed Machine Control target, the normal doctor and claim rules apply
to the target. Holding the dongle does not bypass a claim.

## Resolve the dongle

```sh
providers/usb-hid/bin/hidctl list                # registered dongles as JSON, no secrets
providers/usb-hid/bin/hidctl --dongle ID doctor  # read-only readiness JSON, no secrets
bin/machine-control hid list                     # the same through the common CLI
bin/machine-control --target ID hid doctor
```

`hidctl` finds dongles in the private testbed registry: `--registry`, then
`$USB_HID_REGISTRY`, then the default dotfiles registry. Only entries whose
`machine_control.platform` is `usb-hid` count. Select one with `--dongle ID`
or `$USB_HID_DONGLE`; a single registered dongle is selected automatically.
The Bearer token comes from a local secrets file. Its path is taken from
the entry's `machine_control.environment.USB_HID_SECRETS_FILE`, then from a
`credentials[]` item whose `environment` is `USB_HID_SECRETS_FILE`, then
from `~/.secrets/wireless-hid-dongle.json`. Do not ask for the token in chat,
and do not pass it on the command line.

Run `doctor` before you send input. It exits 0 only when every check passes;
`"ready": true` means the dongle answered an authenticated status request and
at least one output is connected; `transports` lists them (`usb`, `ble`) and
`ble_slot` is the active BLE slot. With firmware 0.5.0, `diagnostics` lists
plain-language problems (USB detached or unmounted, a BLE host advertising
but not connected and the last disconnect reason, keep-awake on, a held
touch contact or active gamepad, old firmware), and `usb_enabled`, `keepawake`, and `ble` (`ble_adv_mode`,
`ble_connect_count`, `ble_last_connected_ms`, `ble_last_disconnect_reason`)
summarize state. If its `secrets_file` check reports the file
missing, without a token, or readable by others, report that
credential-handoff gap; do not guess the token. Check individual parts with:

```sh
hidctl health      # reachable; "usb_mounted": true means the target enumerated it
hidctl status      # adds Wi-Fi, usb_suspended, queue_depth, events_sent, version
```

`usb_mounted: false` means the dongle is unplugged, the target is off, or
the target has not enumerated it yet, or USB was software-detached with
`hidctl usb off` (`usb_enabled: false`). Since firmware 0.4.0, input with no
connected USB or BLE host is refused with HTTP 409 (`no hid transport`,
`usb not mounted`, or `ble not connected`) instead of being queued.

## LAN or relay

When the secrets file or registry entry has a `relay_url`, every command
accepts `--via auto|lan|relay` (default `auto`, or `$USB_HID_VIA`):

- `auto` uses the relay directly on controllers provisioned with only a relay
  client token. Otherwise it tries the LAN with a 2.5 s connect timeout and falls
  back to the relay only when the LAN request was certainly not delivered
  (name resolution or connect failure, or any network failure of a GET).
  It prints a one-line note on stderr when it falls back. HTTP errors such
  as 400, 401, or 429 are returned as errors and never retried elsewhere.
- `lan` uses only the LAN; `relay` uses only `<relay_url>/d/<device_id>/...`.

```sh
hidctl devices                 # devices connected to the relay (no tokens printed)
hidctl --via relay status      # check the dongle through the relay
```

`doctor` adds `checks.relay` with `relay_configured`, `relay_url`,
`relay_health`, and `device_connected`. Relay errors such as
`503 device offline` mean the dongle is not connected to the relay; check
`hidctl --via lan status` for its `relay_state` and `relay_error`. A POST
that fails after the LAN connection was made is not retried over the relay,
because the dongle may already have queued it; observe the target before you
resend.

## Commands

Commands below omit the `providers/usb-hid/bin/` prefix and `--dongle ID`;
with the common CLI, replace `hidctl` with `bin/machine-control --target ID hid`.

```sh
hidctl doctor                           # readiness summary (exit 1 if any check fails)
hidctl devices                          # relay's connected devices (when relay_url is configured)
hidctl --via relay type 'text'          # any command: --via auto (default) | lan | relay
hidctl type 'text\n'                    # US QWERTY key positions; \n = Enter; --delay-ms 4..200
hidctl key cmd+space                    # modifiers: ctrl alt/opt shift cmd/gui/win (+ r* variants)
hidctl key ctrl+alt+del
hidctl key f2 --hold-ms 200             # longer hold for slow firmware key scanning
hidctl key shift --action down          # explicit hold ... then --action up or release
hidctl consumer vol_up                  # vol_up vol_down mute play_pause next prev stop home back search
hidctl consumer menu_pick               # menu menu_pick menu_up/down/left/right power sleep captions
hidctl consumer brightness_up           # brightness_up brightness_down, or any 0xHEX usage
hidctl move 120 -40                     # relative (works in BIOS)
hidctl abs 0.5 0.5 --norm               # absolute pointer, 0..1 normalized or 0..32767
hidctl click --x 0.25 --y 0.8 --norm [--button right] [--count 2]
hidctl drag --from-x 0.2 --from-y 0.5 --to-x 0.8 --to-y 0.5 --norm [--button left] [--steps 12]
hidctl scroll -3 [--pan 2]
hidctl release                          # clear queue; release all keys, buttons, consumer usage
hidctl batch --file steps.json          # atomic multi-step sequence (also --json '...' or stdin)
hidctl batch --dry-run --json '[...]'   # validate and print the request; send nothing
hidctl usb off                          # software-detach USB (host sees unplug); usb on re-attaches
hidctl led [auto|off|on]                # query or set onboard LED mode (persisted in flash; 0.8.0+)
hidctl keepawake on --interval-s 120    # ±1 px nudge after idle; keepawake off
hidctl touch tap 0.5 0.5 --norm         # real touchscreen tap (0..1 with --norm, or 0..32767); 0.6.0+
hidctl touch swipe 0.5 0.8 0.5 0.2 --norm [--duration-ms 250] [--steps 12]
hidctl touch down X Y / move X Y / up   # held contact; `up` lifts at the last position
hidctl gamepad press a [--hold-ms 100]  # a b x y lb rb lt rt select start home l3 r3 dpad_up ...
hidctl gamepad state --buttons lb --lx -127 --hat up   # hold a whole state; omitted fields neutral
hidctl gamepad release                  # neutral
hidctl ota status                       # A/B partitions, upload progress, trial state (0.7.0+)
hidctl ota build-and-flash              # build from source and flash wirelessly over OTA (waits)
hidctl bootsel                          # reboot dongle to its USB bootloader (reflash only)
hidctl reboot                           # restart the dongle
```

`--transport auto|usb|ble` (global, after a HID subcommand, or
`$USB_HID_TRANSPORT`) picks the output for `type`, `key`, `consumer`,
`release`, `move`, `click`, `scroll`, `abs`, `drag`, `batch` (default for
steps without their own `transport`), `keepawake`, `touch`, and `gamepad`. Without it the
firmware uses `auto`: USB when mounted, otherwise the BLE host on the active
slot. The response names the transport used. `abs`, `drag`, and
`click --x/--y` are USB-only.

### Batches

Prefer `batch` for a known multi-step sequence (open a launcher, wait, type,
press Enter): one request, firmware-timed gaps, and no half-sent sequence.
Steps: `key` (`key: "cmd+space"` or keycodes, `action`, `hold_ms`), `type`
(`text` ≤255 to fit the queue, `delay_ms`), `mouse_move`, `mouse_click` (`button` name or
mask, `count`), `mouse_abs` (`x`, `y`, `norm`, `click`; USB only),
`mouse_scroll` (`dy`, `dx`), `consumer` (`key` name or `usage`), `wait`
(`ms` ≤5000, total ≤30000), and with 0.6.0 `touch_tap`, `touch_down`,
`touch_move`, `touch_up`, `touch_swipe` (coordinates as in `touch`, `norm`),
`gamepad_state`, `gamepad_press`, and `gamepad_release` (button names,
`dpad_*`, `hat`, sticks `lx` `ly` `rx` `ry` ±127). At most 64 steps, 9216
bytes, and 511 expanded HID events (`--dry-run` prints `events`); each step
may set `transport`. Unknown or repeated fields are rejected.

```sh
hidctl batch --json '{"steps": [{"op": "key", "key": "cmd+space"}, {"op": "wait", "ms": 400},
  {"op": "type", "text": "Terminal\n"}]}'
```

An invalid step, an unavailable transport (409), or a full queue (429)
rejects the whole batch and nothing is sent. A `200` still means queued, not
done: observe the target after the batch and between batches. If a batch is
interrupted by an observation showing the wrong state, run `hidctl release`
(it clears the rest of the queue).

### USB detach and keep-awake

- `hidctl usb off` makes the target see the dongle unplugged while it stays
  powered and keeps serving BLE; `auto` then goes to BLE, and USB requests
  fail with 409 `usb disabled`. Use it when the dongle only draws power from
  one host but should type on a BLE host, or to simulate a hot unplug.
  `hidctl usb on` re-attaches; wait for `usb_mounted: true`. Every reboot
  starts attached.
- `hidctl keepawake on [--interval-s N] [--transport ...]` nudges the
  pointer +1/−1 px after `N` idle seconds (default 60) so a target does not
  sleep or lock during long observation. It does not wake a suspended USB
  host. Turn it off when done (`keepawake off`); every reboot starts off.

Normalized coordinates cover the target's whole absolute-pointer space. On a
multi-monitor or scaled target, calibrate them with a screenshot first.

### Touchscreen and gamepad (firmware 0.6.0)

- Prefer `touch` over `abs`/`click`/`drag` on Android, ChromeOS, and
  Windows tablets: it produces real taps and swipes with no cursor or
  pointer acceleration. Coordinates span the whole screen like `abs`.
  `swipe` is atomic (429 if the queue is too full). Its `duration_ms` is a
  scheduling target, not a guarantee: reports go out at the transport's
  polling rate (USB every 5 ms, BLE once per connection interval, often
  15-30 ms), so many steps over a short duration stretch out. Host support
  is not yet verified on hardware; observe the first tap.
- A held contact (`touch down`) or held gamepad state (`gamepad state`)
  stays on the transport that received it: `auto` follows it, and the other
  transport gets 409 until it is released. Unplug, `usb off`, a BLE
  disconnect, or `ble select` ends it. `hidctl release` lifts the contact
  and neutralizes the gamepad.
- Gamepad buttons follow Linux/Android order (`a` = button 1, `b` 2, `x` 4,
  `y` 5, `lb` 7, `rb` 8, `lt` 9, `rt` 10, `select` 11, `start` 12, `home`
  13, `l3` 14, `r3` 15; `btn1`..`btn16` for any). The d-pad is the hat. It is
  a generic HID gamepad: XInput-only Windows games and Apple's
  GameController framework may ignore it.

## Firmware updates (0.7.0)

A dongle needs one-time USB BOOTSEL provisioning before using OTA.
Check `hidctl doctor` for `ota.ready` and `hidctl ota status` for the
active and inactive partitions. Follow the provisioning guide with
physical access to the BOOTSEL button if the table is absent.
[Provisioning and update guide](../../providers/usb-hid/README.md#firmware-updates-over-wi-fi-or-relay)

```sh
hidctl ota flash <firmware.uf2> --dry-run       # read-only image size and target check
hidctl --via relay ota flash <firmware.uf2> --wait
hidctl ota abort                              # discard an incomplete upload
```

Flash only for an authorized firmware update. Use the `.uf2` or `.bin` built
with the dongle's local configuration. Firmware files contain Wi-Fi and API
credentials. A successful upload starts a trial boot. With `--wait`, the
CLI checks that the new partition came up and confirmed after Wi-Fi joined.
If the trial cannot confirm, the RP2350 watchdog returns to the prior app.
Both app partitions end below the paired BLE slots and bonds.

## BLE hosts

The dongle is also a BLE keyboard, relative mouse, and remote with sixteen
named host slots (`0`..`15`, firmware 0.8.0+; `0`..`5` on 0.4.0–0.7.0). Each
slot advertises as `Pico-HID-<slot>` from its own
Bluetooth address, so only the host bonded to the selected slot can connect.
Slot commands work over the LAN and through the relay.

```sh
hidctl ble slots                                    # active slot, link state, profiles, names, paired flags
hidctl ble pair 0 --name office-tv [--timeout-s 60] # clears slot 0's bond; default 'standard' profile (iOS-safe)
hidctl ble pair 3 --name chromebook --profile desktop # opt in to 'desktop' profile (161 B, ChromeOS relative mouse)
hidctl ble pair 5 --name phone --profile full       # opt in to 'full' profile (adds BLE gamepad; non-iOS)
hidctl ble profile phone full                       # switch an existing slot's profile (standard|desktop|full)
hidctl ble select office-tv                         # or `select 1`; drops the link and switches
hidctl --transport ble consumer home                # send to the BLE host even if USB is mounted
hidctl ble disconnect                               # drop the link; stop advertising
hidctl ble forget 1                                 # delete the bond, name, and profile
```

- **Per-slot BLE HID profiles (`v0.9.0+` / `desktop` in `v0.9.2+`):** Slots
  default to `standard` (keyboard + mouse + consumer + touch, 249 B report map
  — required for fresh iOS/iPadOS pairing because iOS suppresses Hardware
  Keyboard attachment if `Usage (Game Pad)` is present in the same BLE HID
  service). Pass `--profile desktop` (161 B prefix: keyboard + relative mouse +
  consumer, omitting touch and gamepad) for ChromeOS / older Linux kernels
  where `hid-multitouch` claims the 249 B map and hides `REL_X`/`REL_Y`; over
  BLE, `touch/*` and `gamepad/*` (including `/batch` steps) return `409` on
  `desktop` slots. Pass `--profile full` (317 B) when pairing
  Android/Linux/Windows/macOS hosts that need BLE gamepad input (USB touch and
  gamepad always work regardless of BLE profile).
  `hidctl ble profile <slot> <standard|desktop|full>` updates the stored
  profile (`409` while that slot is actively pairing or during unconfirmed OTA
  trial boots) and returns `re_pair_required: true` on already-paired slots
  because hosts cache the HID Report Map until forgotten on the host and
  re-paired. Existing pre-`0.9.0` bonds automatically retain `full` across OTA
  upgrades, and `0.9.0`/`0.9.1` bonds keep their stored profile.
- Pairing needs one acceptance on the host: open its Bluetooth settings
  (Android/Google TV: Remotes & Accessories → Pair; Apple TV: Remotes and
  Devices → Bluetooth; iPhone/iPad/macOS: Bluetooth), choose
  `Pico-HID-<slot>`, and confirm. No PIN. The LED double-blinks while the
  pairing window is open. Ask the human, or use an authorized target-native
  route, to accept the prompt; the dongle cannot.
- Any device in range can pair during the window ("Just Works"), so open it
  only when the intended host is ready, keep `--timeout-s` short, and check
  with `ble slots` that the slot is `paired` afterwards. Firmware 0.8.0+
  automatically drops a stale unpaired connection after 8 s during pairing
  mode and resumes pairing advertising for the rest of the window.
- `select` of an unpaired slot fails with 409. After `select`, wait for
  `ble_connected: true` in `status` (usually 1-3 s; a sleeping TV may need to
  wake) before sending input. Firmware 0.5.0 first sends a short directed
  advertising burst to the bonded host (`ble_adv_mode: "directed"`, about
  1.3 s) and then falls back to `undirected`; `ble_last_disconnect_reason`
  and `ble_connect_count` in `status` help diagnose a host that does not
  come back.
- One host can be bound to only one slot; pairing it on another slot marks
  the old slot unpaired. If a host still lists an old `Pico-HID-<slot>`
  after `ble pair` or `ble forget`, remove that entry on the host first.
- BLE has no absolute mouse pointer (use `touch` with 0.6.0) and does not
  work in BIOS/UEFI or installers; use USB for bootstrap.
- A host bonded under 0.5.0 may need a re-pair before touch or gamepad
  input works over BLE after updating to 0.6.0 (the report map changed).

LED (useful when a human or camera can see the dongle; default `led auto`):
rapid double-blink = BLE pairing window open; fast blink = joining Wi-Fi; slow
blink = Wi-Fi up but no USB or BLE host connected; solid with brief flickers =
ready, input being sent. Firmware 0.8.0+ adds `hidctl led off` (always off,
stealth mode) and `hidctl led on` (always solid on), persisted in flash across
reboots and OTA updates.

## Observe every effect

The dongle cannot see the target. A `{"ok": true}` response means only that
the event was **queued**. Pair every meaningful step with an independent
observation, and use the strongest one available:

- iPhone/iPad: `xcrun devicectl device capture screenshot` or an XCTest
  snapshot through `bin/machine-control --target ...`.
- Android/Quest: ADB `screencap` and UIAutomator through the Machine Control
  Android/Quest platforms.
- A VM or a Mac with a running controller: that controller's capture or
  semantic snapshot, or the hypervisor console capture.
- Bare metal, BIOS/UEFI, installers: an HDMI capture device or camera route
  if the task provides one.

Read the observation before you take the next step. If there is no
observation route, say so. Do not report a typed password, confirmed dialog,
or changed setting as done without evidence.

## Safety rules

- Never print, echo, or log the token, relay tokens, Wi-Fi passwords, or the
  secrets file. Do not `cat` the secrets file. `hidctl list`, `devices`, and
  `doctor` are safe to show.
- After an error, interruption, `--action down`, `touch down`, or
  `gamepad state`, run `hidctl release` (or `touch up` / `gamepad release`)
  before anything else, so no key, button, contact, or stick stays held on
  the target.
- Before typing a password, credential, or destructive confirmation, check
  that the intended field has focus. Typed text goes to whatever has focus.
  Load stored target credentials through their supported secret transport;
  do not put them in chat or shell history.
- Run `hidctl release` (or `--transport ble release`) before `ble select`
  or `ble disconnect` when a key may be held, so the old host does not keep
  it.
- `bootsel` takes the dongle off the target until it is reflashed or
  replugged. Use it only for an authorized firmware update.
- For a managed target, record a private
  [usage note](../../docs/usage-journal.md) when control is hard, for example
  accepted input with no observed effect or repeated retries.

## OS quirks

- **macOS** shows Keyboard Setup Assistant the first time it sees the public
  VID/PID. Dismiss it, or press the key right of left Shift (`key z`) and the
  key left of right Shift (`key /`). A local VID/PID override in the private
  secrets file avoids the prompt; never commit one.
- **iPhone:** keyboard and consumer keys work as-is. A pointer requires
  Settings → Accessibility → Touch → AssistiveTouch. `cmd+h` goes to the Home
  Screen. iPadOS supports a pointer without that setting.
- **BIOS/UEFI** uses only the boot keyboard and boot relative mouse. Use
  `key`, `type`, and `move`, not `abs`, `click --x`, or `consumer`. Firmware
  key scanning can be slow; raise `--hold-ms`/`--delay-ms`.
- **Layout:** `type` uses US QWERTY key positions on USB and BLE. The target's
  active input source determines the text. Verify a disposable sample before
  relying on literal text entry. On other layouts, use `key` steps translated
  for that layout. See [keyboard layout and text entry](../../providers/usb-hid/README.md#keyboard-layout-and-text-entry).
- **Steam Deck:** pair with the BLE `desktop` profile for keyboard and relative
  mouse in Gaming Mode. Use the [Steam Deck guide](../../platforms/steamdeck/README.md#pico-hands-over-bluetooth)
  to verify the bond and observe input with Gamescope screenshots.
- **TVs/media players:** use `consumer` (Home, Back, menu navigation,
  volume). Pointer support varies; over BLE the mouse works on Android/Google
  TV, webOS, and Tizen, and Apple TV ignores it.
- **iPhone over BLE** behaves like USB: keyboard and consumer keys work;
  the pointer needs AssistiveTouch.
