# Wireless USB HID Dongle Provider

Status: **Current** — firmware v0.1.0 (keyboard, relative and absolute mouse,
Wi-Fi, mDNS, Bearer-authenticated HTTP) was live-tested on macOS and an
iPhone. **Proposal** — v0.2.0 adds a USB Consumer Control interface,
`POST /consumer/key`, and `hidctl consumer`/`drag`/`list`; it compiles and
its client is unit-tested, but it has no live evidence yet.

This is an **outer route**. A Raspberry Pi Pico 2 W plugs into the target's USB
port as an ordinary keyboard, mouse, and consumer-control device. It joins
2.4 GHz Wi-Fi and accepts authenticated HTTP/JSON commands from a controller.
The target needs no software, network, or prior configuration. This suits
initial bootstrap and recovery: BIOS/UEFI setup, OS installers, macOS Setup
Assistant, Windows OOBE, and locked-down or freshly reset devices.

The dongle only sends input; it cannot observe anything. Pair it with an
independent observation route. Once a target-native resident controller is
healthy, use that inner route instead (see
[`topics/inner-first-routing.md`](../../topics/inner-first-routing.md)).

## Architecture

```text
controller (hidctl / agent)
   │  HTTP/JSON + Bearer token over LAN (mDNS <hostname>.local)
   ▼
Pico 2 W firmware  (C / Pico SDK + TinyUSB + lwIP, no RTOS)
   │  lwIP raw TCP server → HID event ring buffer (512 events)
   │  main loop drains the queue with per-event delays
   ▼
USB device: 4 HID interfaces, nothing else
   itf 0  Boot Keyboard            EP 0x81  (boot protocol, bCountryCode 0x21)
   itf 1  Boot Relative Mouse      EP 0x82  (boot protocol)
   itf 2  Absolute Mouse           EP 0x83  (0..32767 on both axes)
   itf 3  Consumer Control         EP 0x84  (one 16-bit usage, 0x000..0x3FF)
   ▼
target host (any OS, firmware setup screen, or installer)
```

Design choices:

- **USB HID only.** There is no mass-storage, CDC serial, or vendor interface,
  so no drive or serial port appears on the target during setup.
- **Fast boot.** TinyUSB starts before Wi-Fi, so the keyboard enumerates in
  well under a second. It is usable in firmware setup screens.
- **Boot protocol.** The keyboard and relative mouse declare boot subclasses,
  so BIOS/UEFI firmware without a full HID parser can use them.
- **Non-blocking Wi-Fi.** Networks are tried in their configured order, with
  automatic fallback and reconnect. The firmware adds a CYW43439 multicast
  filter for mDNS (`01:00:5e:00:00:fb`) and re-announces every 45 s, so
  `<hostname>.local` keeps resolving after the initial TTL.
- **Safe on unplug.** Queued events are dropped while USB is unmounted, so
  stale input is not replayed later. A suspended host is woken with
  remote-wakeup before input is sent.

Files:

| Path | Purpose |
| --- | --- |
| `firmware/main.c` | Wi-Fi state machine, mDNS, HTTP server, auth, HID queue, LED |
| `firmware/usb_descriptors.c` | Device, configuration, report, and string descriptors |
| `firmware/tusb_config.h`, `lwipopts.h`, `CMakeLists.txt` | Build configuration |
| `scripts/init-secrets.py` | Creates/updates the local secrets file (mode `0600`) |
| `scripts/build-and-flash.py` | Generates the build-local config header, builds, flashes |
| `scripts/hidctl.py`, `bin/hidctl` | Stdlib-only CLI client |
| `tests/test_hidctl.py` | Client unit tests (no network or real secrets) |
| `relay/` | Node.js WebSocket/HTTP relay for off-LAN access; see [`relay/README.md`](relay/README.md) |

## Hardware

| Item | Notes |
| --- | --- |
| Raspberry Pi Pico 2 W | RP2350 + CYW43439 (2.4 GHz Wi-Fi, BLE 5.2). Headers not needed. |
| Micro-USB data cable or adapter | To the target. Use a USB-C, Lightning camera, or OTG adapter as required. |
| 2.4 GHz Wi-Fi network | The CYW43439 does not support 5 GHz. WPA/WPA2 PSK or open networks. |

The onboard green LED is the only indicator. A blank RP2350 board has no power
LED; in BOOTSEL mode the LED stays off.

## Toolchain setup

Required: the Pico SDK (2.x, with the `tinyusb`, `cyw43-driver`, `lwip`, and
`mbedtls` submodules), the official **Arm GNU Toolchain 14.3.rel1**
(`arm-none-eabi`), CMake, Ninja, and `picotool`.

```sh
# Pico SDK (default location used by the build script)
git clone --branch 2.3.1 https://github.com/raspberrypi/pico-sdk ~/.local/share/pico-sdk
git -C ~/.local/share/pico-sdk submodule update --init

# Arm GNU Toolchain: download the official tarball for your host from
# https://developer.arm.com/downloads/-/arm-gnu-toolchain-downloads and
# extract it to ~/.local/share/arm-gnu-toolchain-14.3.rel1-<host>-arm-none-eabi
# (or set PICO_TOOLCHAIN_PATH).

# macOS
brew install cmake ninja picotool
```

Do **not** use Homebrew's `arm-none-eabi-gcc` formula. It omits `newlib`, so
Pico SDK builds fail. Use the official Arm tarball.
`build-and-flash.py` sets `PICO_SDK_PATH=~/.local/share/pico-sdk` and finds
`~/.local/share/arm-gnu-toolchain-14.3.rel1-*-arm-none-eabi` unless those
environment variables are already set.

## Secrets and build configuration

All private values live in one local JSON file outside Git. Its path is
`$USB_HID_SECRETS_FILE`, or `~/.secrets/wireless-hid-dongle.json` by default,
with mode `0600`:

```json
{
  "hostname": "pico-hid",
  "port": 80,
  "country": "WORLDWIDE",
  "token": "<64 hex chars from init-secrets.py>",
  "networks": [
    {"ssid": "<first choice>", "password": "<...>"},
    {"ssid": "<fallback>", "password": "<...>"}
  ],
  "usb_vid": "0x2E8A",
  "usb_pid": "0x4010",
  "usb_manufacturer": "MachineControl",
  "usb_product": "Wireless HID Dongle"
}
```

The `usb_*` keys are optional; the defaults are shown. `country` accepts
`WORLDWIDE`, `US`, `GB`/`UK`, `DE`, `FR`, `CH`, `AT`, `IT`, and `PL`.

```sh
# Create or update the secrets file. Wi-Fi passwords are read from a hidden prompt
# or the macOS Keychain; the token is generated. Nothing secret is printed.
scripts/init-secrets.py --ssid "<ssid>" [--ssid "<fallback ssid>"] [--from-keychain] [--country US]
scripts/init-secrets.py --rotate-token     # new token; rebuild and reflash afterwards

# Compile check with placeholder values (no secrets read, no flashing)
scripts/build-and-flash.py --dummy-build --clean

# Build and flash
scripts/build-and-flash.py
```

The build writes the values into
`firmware/build/generated/generated_config.h` (mode `0600`). The whole
`firmware/build/` directory is gitignored. The token and Wi-Fi credentials are
compiled into the UF2, so treat a built UF2 as secret.

Flashing first tries `picotool load -f`. That works when the board is already
in BOOTSEL mode; the HID firmware has no picotool reset interface. If it
fails, the script sends `POST /reboot/bootsel` over Wi-Fi to the running
firmware and retries. As a last resort, hold BOOTSEL while plugging the board
in.

## CLI (`bin/hidctl`)

`bin/hidctl` wraps `scripts/hidctl.py` and needs only Python 3.9+. It finds
the dongle as follows:

- **Registry:** `--registry`, then `$USB_HID_REGISTRY`, then the default
  private dotfiles registry locations. Only entries whose
  `machine_control.platform` is `usb-hid` are considered.
- **Dongle:** `--dongle`, then `$USB_HID_DONGLE`. If only one dongle is
  registered, it is selected automatically. An entry matches by its `id`,
  `machine_control.alias`, or `USB_HID_DONGLE`.
- **Secrets file:** `--secrets`, then `$USB_HID_SECRETS_FILE`, then the
  entry's `machine_control.environment.USB_HID_SECRETS_FILE`, then the
  `file` of the entry's `credentials[]` item whose `environment` is
  `USB_HID_SECRETS_FILE`, then `~/.secrets/wireless-hid-dongle.json`. `~`
  is expanded. `list` and `doctor` report the source used as
  `secrets_source`.
- **Host:** `--host`, then the entry's `hardware.mdns_host`, then
  `<hostname>.local` from the secrets file, then `pico-hid.local`.
- **Relay:** the entry's `hardware.relay_url` is shown by `list` and
  `doctor`. Commands do not use it yet; they always go over the LAN.

If no registry is found, `hidctl` uses the default secrets file.

A registry entry looks like this (private inventory, not in this repository):

```json
{
  "id": "dongle-1",
  "machine_control": {
    "alias": "dongle-1",
    "platform": "usb-hid",
    "profile": "pico2w-wireless-hid",
    "environment": {
      "USB_HID_DONGLE": "dongle-1",
      "USB_HID_SECRETS_FILE": "~/.secrets/wireless-hid-dongle.json"
    }
  },
  "hardware": {
    "board": "pico2_w",
    "mdns_host": "pico-hid.local",
    "relay_url": "https://relay.example.invalid"
  },
  "credentials": [
    {"id": "wireless-hid-dongle", "kind": "json", "required": true,
     "file": "~/.secrets/wireless-hid-dongle.json", "environment": "USB_HID_SECRETS_FILE"}
  ],
  "probe": {"type": "command", "argv": ["bin/hidctl", "health"], "ready_states": ["ok"]}
}
```

```sh
bin/hidctl list                                   # discovered dongles as JSON; never tokens/passwords
bin/hidctl doctor                                 # read-only readiness JSON; exit 0 only if all checks pass
bin/hidctl health                                 # unauthenticated liveness
bin/hidctl status                                 # Wi-Fi, USB mount/suspend, queue, firmware version
bin/hidctl type 'hello world\n'                   # US-ASCII; \n => Enter
bin/hidctl key cmd+space                          # combos: ctrl+alt+del, shift+tab, f12, 0x65 ...
bin/hidctl key shift --action down                # hold; pair with --action up or `release`
bin/hidctl consumer vol_up                        # or 0xE9; see names below
bin/hidctl move 120 -40                           # relative mouse
bin/hidctl abs 0.5 0.5 --norm                     # absolute pointer (0..1 or 0..32767)
bin/hidctl click --x 0.25 --y 0.8 --norm --count 2
bin/hidctl drag --from-x 0.2 --from-y 0.5 --to-x 0.8 --to-y 0.5 --norm [--button left] [--steps 12]
bin/hidctl scroll -3 [--pan 2]
bin/hidctl release                                # clear queue; release keys, buttons, consumer usage
bin/hidctl bootsel                                # reboot into the USB bootloader for reflashing
bin/hidctl reboot
```

Consumer names: `vol_up` 0x00E9, `vol_down` 0x00EA, `mute` 0x00E2,
`play_pause` 0x00CD, `next` 0x00B5, `prev` 0x00B6, `home` 0x0223 (AC Home),
`back` 0x0224 (AC Back), `power` 0x0030, `menu` 0x0040, `menu_pick` 0x0041,
`menu_up` 0x0042, `menu_down` 0x0043, `menu_left` 0x0044, `menu_right`
0x0045. Any usage from 0x0001 to 0x03FF can be given as hex.

`doctor` makes these read-only checks and prints one JSON object:

- `checks.registry`: the matched entry, or a note that local defaults were
  used.
- `checks.secrets_file`: whether the file exists, its octal mode, whether
  group/other have no access (`private`), whether the current user owns it,
  whether it contains a token, and how many networks it lists. No value from
  the file is printed.
- `checks.health`: whether `GET /health` answered, plus the firmware version
  and `usb_mounted`.
- `checks.status`: an authenticated `GET /status`, reduced to version, USB
  state, RSSI, IP, queue depth, event count, uptime, and `wifi_connected`.
  The SSID, MAC, and board UID are left out. This check is skipped when the
  dongle is unreachable or no token is configured.

`ok` is true only when every check passes. `ready` is true when the
authenticated status works and USB is mounted. If the dongle cannot be
resolved, for example when several are registered and none is selected,
`doctor` prints `{"ok": false, "error": ...}`. In every failure case it exits
1.

`drag` posts a sequence of `/mouse/abs` events: move to the start with no
button, press there, take `--steps` interpolated moves with the button held,
then release at the end. If any request fails partway, the client sends a
best-effort button release before it exits with an error.

## HTTP/JSON API

Every response is JSON and closes the connection. Except for `GET /health`,
every endpoint requires `Authorization: Bearer <token>`; the token is compared
in constant time. Errors use `{"ok": false, "error": "..."}` with status 400
(bad request), 401 (unauthorized), 404, 413 (request over 2 KiB), or 429
(queue full).
A `200` response means the event was **queued**, not that the target acted on
it. Check the effect with a separate observation route.

| Method & path | Body | Effect |
| --- | --- | --- |
| `GET /health` | — | `{"ok", "hostname", "version", "usb_mounted"}`; no auth |
| `GET /status` | — | adds `uid`, `mac`, `ssid`, `ip`, `rssi`, `usb_suspended`, `kbd_leds`, `queue_depth`, `events_sent`, `uptime_ms` |
| `POST /kbd/type` | `{"text": str ≤239, "delay_ms": 4..200 = 12}` | US-ASCII press/release per character; returns `chars`; non-ASCII skipped |
| `POST /kbd/key` | `{"modifiers": u8, "keys": [≤6 usages], "action": "tap"\|"down"\|"up", "hold_ms": 4..2000 = 20}` | Boot keyboard report |
| `POST /kbd/release` | `{}` | Clears the queue; sends keyboard, mouse-button, and consumer (`0x0000`) releases |
| `POST /consumer/key` | `{"usage": 1..0x3FF, "hold_ms": 4..2000 = 40}` | Consumer usage press, hold, release (`0x0000`); returns `usage` |
| `POST /mouse/move` | `{"dx", "dy", "wheel", "pan", "buttons"?}` | Relative; large deltas split into ±127 steps (≤64); returns `steps` |
| `POST /mouse/abs` | `{"x": 0..32767, "y": 0..32767, "buttons"?, "wheel"?, "pan"?}` | Absolute pointer; `buttons` updates held-button state |
| `POST /mouse/click` | `{"button": mask = 1, "count": 1..3, "x"?, "y"?}` | Click; with x and y, moves the absolute pointer first |
| `POST /mouse/scroll` | `{"wheel": ±127, "pan": ±127}` | Relative wheel/pan |
| `POST /reboot/bootsel` | `{}` | Reboots into the RP2350 USB bootloader after 200 ms |
| `POST /reboot` | `{}` | Watchdog reboot after 200 ms |

Button mask: `1` left, `2` right, `4` middle, `8` back, `16` forward. The
modifier byte uses the standard boot-keyboard bits (`0x01` LCtrl, `0x02`
LShift, `0x04` LAlt, `0x08` LGUI, `0x10`–`0x80` right-hand modifiers).

## LED patterns

| Pattern | Meaning |
| --- | --- |
| Fast blink (150 ms) | Searching for or connecting to a configured Wi-Fi network |
| Slow blink (900 ms) | Wi-Fi connected; USB host not mounted |
| Solid on, 40 ms dip on input | Wi-Fi connected and USB HID mounted — ready |
| Off | BOOTSEL mode, unpowered, or firmware not running |

## OS quirks

- **macOS Keyboard Setup Assistant.** A non-Apple VID such as the public
  default `0x2E8A:0x4010` opens "Your keyboard cannot be identified" on the
  first plug-in, even with `bCountryCode = 0x21` (US-ANSI). Dismiss it once,
  or complete it with the dongle (`key z`, then `key /`). An alternative for
  a **local build only** is to set `usb_vid`/`usb_pid` in the private secrets
  file to the IDs of an existing ANSI keyboard so macOS does not ask. Do not
  commit such an override here; it impersonates another vendor's product.
- **iPhone / iPad.** Keyboard and consumer keys work over a Lightning camera
  adapter or USB-C. On iPhone, a pointer requires Settings → Accessibility →
  Touch → **AssistiveTouch**; iPadOS needs no setting. On iOS, `cmd+h` goes
  to the Home Screen and consumer `home` is a fallback.
- **BIOS/UEFI.** Firmware uses the boot keyboard and boot relative mouse
  reports. The absolute mouse and consumer interfaces are usually ignored
  until an OS driver loads. Use `key`/`type` and relative `move`; some
  firmware scans keys slowly, so raise `--hold-ms` or `--delay-ms`.
- **Keyboard layout.** `type` assumes a US layout on the target. Other layouts
  remap symbols. Use `key` with explicit usages for layout-sensitive input.
- **TVs and media devices.** Consumer Control (volume, play/pause, Home/Back,
  menu navigation) is the most widely supported input. Pointer support
  varies by device.

## Security

- The token, Wi-Fi credentials, and any VID/PID override stay in the
  controller's local secrets file and the gitignored build header. `hidctl`
  never prints them; `list` reports only `token_configured` and
  `secrets_file_exists`.
- The LAN transport is plain HTTP, so anyone on the same Wi-Fi network who can
  capture traffic can read the Bearer token. Use trusted networks. Rotate the
  token (`init-secrets.py --rotate-token`, rebuild, reflash) if it may have
  leaked.
- Anyone holding the token can type on the target as its keyboard. Treat it
  like the target's console access.

## Tests

```sh
python3 -m unittest discover -s providers/usb-hid/tests -v
providers/usb-hid/scripts/build-and-flash.py --dummy-build --clean
```

`bin/check` runs the unit tests. The firmware compile check requires the
toolchain above and is not part of `bin/check`.
