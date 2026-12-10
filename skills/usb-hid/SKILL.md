---
name: usb-hid
description: Drive a target through a registered wireless USB HID dongle (Pico 2 W keyboard, mouse and consumer-control over Wi-Fi) for bootstrap, BIOS/UEFI, OS installers, OOBE/Setup Assistant and locked-down devices. Use when no target-native controller is available or the task explicitly authorizes this outer route.
---

# Wireless USB HID dongle

The dongle is plugged into the target's USB port and acts as an ordinary
keyboard, boot mouse, absolute pointer, and Consumer Control device. The
controller sends it authenticated HTTP/JSON commands over Wi-Fi, either
directly on the LAN or through an optional relay that the dongle reaches
with an outbound `wss://` connection. The client
and firmware are in [`providers/usb-hid`](../../providers/usb-hid/README.md);
use `providers/usb-hid/bin/hidctl` from this checkout.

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
the target has USB mounted. If its `secrets_file` check reports the file
missing, without a token, or readable by others, report that
credential-handoff gap; do not guess the token. Check individual parts with:

```sh
hidctl health      # reachable; "usb_mounted": true means the target enumerated it
hidctl status      # adds Wi-Fi, usb_suspended, queue_depth, events_sent, version
```

`usb_mounted: false` means the dongle is unplugged, the target is off, or
the target has not enumerated it yet. Input sent in that state is dropped.

## LAN or relay

When the secrets file or registry entry has a `relay_url`, every command
accepts `--via auto|lan|relay` (default `auto`, or `$USB_HID_VIA`):

- `auto` tries the dongle on the LAN with a 2.5 s connect timeout and falls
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

Commands below omit the `providers/usb-hid/bin/` prefix and `--dongle ID`.

```sh
hidctl doctor                           # readiness summary (exit 1 if any check fails)
hidctl devices                          # relay's connected devices (when relay_url is configured)
hidctl --via relay type 'text'          # any command: --via auto (default) | lan | relay
hidctl type 'text\n'                    # US-ASCII only; \n = Enter; --delay-ms 4..200
hidctl key cmd+space                    # modifiers: ctrl alt/opt shift cmd/gui/win (+ r* variants)
hidctl key ctrl+alt+del
hidctl key f2 --hold-ms 200             # longer hold for slow firmware key scanning
hidctl key shift --action down          # explicit hold ... then --action up or release
hidctl consumer vol_up                  # vol_up vol_down mute play_pause next prev home back
hidctl consumer menu_pick               # power menu menu_pick menu_up/down/left/right, or 0xHEX
hidctl move 120 -40                     # relative (works in BIOS)
hidctl abs 0.5 0.5 --norm               # absolute pointer, 0..1 normalized or 0..32767
hidctl click --x 0.25 --y 0.8 --norm [--button right] [--count 2]
hidctl drag --from-x 0.2 --from-y 0.5 --to-x 0.8 --to-y 0.5 --norm [--button left] [--steps 12]
hidctl scroll -3 [--pan 2]
hidctl release                          # clear queue; release all keys, buttons, consumer usage
hidctl bootsel                          # reboot dongle to its USB bootloader (reflash only)
hidctl reboot                           # restart the dongle
```

Normalized coordinates cover the target's whole absolute-pointer space. On a
multi-monitor or scaled target, calibrate them with a screenshot first.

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
- After an error, interruption, or `--action down`, run `hidctl release`
  before anything else, so no key or button stays held on the target.
- Before typing a password, credential, or destructive confirmation, check
  that the intended field has focus. Typed text goes to whatever has focus.
  Load stored target credentials through their supported secret transport;
  do not put them in chat or shell history.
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
- **Layout:** `type` assumes a US layout on the target. On other layouts,
  use `key` with explicit keys and observe the result.
- **TVs/media players:** use `consumer` (Home, Back, menu navigation,
  volume). Pointer support varies.
