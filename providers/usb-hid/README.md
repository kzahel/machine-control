# Pico Hands — Wireless USB + BLE HID Provider

**Pico Hands** is this repository's Raspberry Pi Pico 2 W wireless USB + BLE
HID provider (`providers/usb-hid/`). The name is a label only: the commands
(`bin/hidctl`, `bin/machine-control hid`), the registry platform `usb-hid`,
the `USB_HID_*` environment variables, the secrets file, USB VID/PID, BLE
names (`Pico-HID-<slot>`), and target IDs are unchanged.

Status:

- **Current** — firmware v0.1.0–v0.5.0 is hardware-verified: USB keyboard,
  relative/absolute mouse and Consumer Control, Wi-Fi/mDNS and the
  Bearer-authenticated HTTP API, the outbound `wss://` relay route
  (`hidctl --via auto|lan|relay`), BLE HID-over-GATT with six named,
  flash-persisted host slots and per-command `transport` selection, and
  (v0.5.0, milestone M6) directed BLE reconnect advertising, BLE health
  telemetry, software USB detach, atomic batch sequences, expanded Consumer
  Control names, keep-awake, and a richer `hid doctor`.
- **Current** — v0.6.0 (milestone M7) adds a hardware-verified
  single-touch HID touchscreen digitizer and a standard HID gamepad on both
  USB (interfaces 4 and 5) and BLE (Report IDs 4 and 5), with
  `POST /touch/*`, `POST /gamepad/*`, matching batch ops, and
  `hid touch` / `hid gamepad` (see
  [Touchscreen and gamepad](#touchscreen-and-gamepad)).
- **Current** — v0.7.0 (milestone M8) is hardware-verified: [A/B firmware updates](#firmware-updates-over-wi-fi-or-relay)
  over Wi-Fi and the relay with automatic RP2350 ROM watchdog rollback.
- **Current** — v0.8.0 (milestone M9) expands BLE host slots from 6 to 16
  (`0`..`15`) with automatic v1→v2 flash migration preserving existing slots
  and bonds, adds flash-persisted onboard LED control (`GET`/`POST /led`,
  `hid led [auto|off|on]`), and auto-drops stale unpaired BLE connections
  after 8 s during pairing mode so advertising resumes cleanly.
  [Roadmap](ROADMAP.md)

This is an **outer route**. A Raspberry Pi Pico 2 W plugs into the target's USB
port as an ordinary keyboard, mouse, consumer-control device, touchscreen,
and gamepad. It joins
2.4 GHz Wi-Fi and accepts authenticated HTTP/JSON commands from a controller.
The target needs no software, network, or prior configuration. This suits
initial bootstrap and recovery: BIOS/UEFI setup, OS installers, macOS Setup
Assistant, Windows OOBE, and locked-down or freshly reset devices.

The same dongle can also act as a Bluetooth LE keyboard, mouse, remote,
touchscreen, and gamepad for up to sixteen paired hosts (TVs, phones, tablets, computers) and switch
between them remotely. BLE needs a one-time pairing acceptance on each host
and does not work in BIOS/UEFI or installers, so USB remains the bootstrap
route.

The dongle only sends input; it cannot observe anything. Pair it with an
independent observation route. Once a target-native resident controller is
healthy, use that inner route instead (see
[`topics/inner-first-routing.md`](../../topics/inner-first-routing.md)).

## Architecture

```text
controller (hidctl / agent)
   │  LAN: HTTP/JSON + Bearer token (mDNS <hostname>.local)
   │  or relay: HTTPS /d/<device_id>/... ──▶ relay ◀── outbound wss:// from the dongle
   ▼
Pico 2 W firmware  (C / Pico SDK + TinyUSB + lwIP, no RTOS)
   │  LAN HTTP server and relay client → dispatch_api_request()
   │  → HID event ring buffer (512 events)
   │  main loop drains the queue with per-event delays; each event carries a
   │  transport: usb, ble, or auto (USB when mounted, else the BLE host)
   ▼                                          ▼
USB device: 6 HID interfaces, nothing else    BLE HOGP peripheral (BTstack on the CYW43439)
   itf 0  Boot Keyboard     EP 0x81              Report ID 1  Keyboard (+ LED output)
   itf 1  Boot Rel. Mouse   EP 0x82              Report ID 2  Relative mouse (buttons, dx, dy, wheel, pan)
   itf 2  Absolute Mouse    EP 0x83              Report ID 3  Consumer Control (16-bit usage)
   itf 3  Consumer Control  EP 0x84              Report ID 4  Touchscreen (+ Contact Count Maximum feature)
   itf 4  Touchscreen       EP 0x85              Report ID 5  Gamepad
   itf 5  Gamepad           EP 0x86              + GAP, GATT, Battery (100 %), Device Information
   ▼                                             16 host slots, one Random Static address each
target host (any OS, firmware setup,          ▼
installer)                                    paired TV / phone / tablet / computer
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
- **Safe on unplug.** Queued events for USB are dropped while USB is
  unmounted, and queued BLE events are dropped when the BLE link drops or the
  slot changes, so stale input is not replayed later. A suspended host is woken with
  remote-wakeup before input is sent.
- **One dispatcher.** The LAN HTTP server and the relay client both call
  `dispatch_api_request()`, so both routes run the same handlers against the
  same queue.
- **BLE slots.** BTstack shares the CYW43439 with Wi-Fi and runs in the
  same async context as lwIP. Each of sixteen slots advertises from its own
  deterministic Random Static address, so a host bonded to another slot
  never sees an address it knows and cannot take the link. See
  [BLE host slots](#ble-host-slots).
- **Software USB detach.** `POST /usb/enable {"enabled": false}` releases
  anything held on the USB interfaces, drops queued USB input, and pulls the
  D+ pull-up low, so the host sees an unplug while the dongle keeps drawing
  USB power and serving BLE. `auto` then routes to BLE.
- **Atomic batches.** `POST /batch` validates every step, resolves each
  step's transport, and checks queue capacity before enqueueing anything, so
  a bad or oversized batch is rejected without partial input. `wait` steps
  hold the queue for exact firmware-timed gaps.
- **Touch and gamepad.** The touchscreen (a single-contact HID digitizer)
  and the gamepad are separate interfaces appended after interfaces 0..3 and
  Report IDs 1..3, which are byte-for-byte unchanged, so BIOS/UEFI and macOS
  keyboard recognition see the same boot keyboard and mouse. USB and BLE
  share one descriptor and report packer (`firmware/hid_report_desc.h`). A
  held touch contact or non-neutral gamepad state belongs to the transport
  and link that received it; see
  [Touchscreen and gamepad](#touchscreen-and-gamepad).
- **Optional relay.** When `relay_url` is configured, the firmware keeps an
  outbound WebSocket to the relay (see [Relay client](#relay-client)), so the
  dongle is reachable from outside its LAN without inbound ports.

Files:

| Path | Purpose |
| --- | --- |
| `firmware/main.c` | Wi-Fi state machine, mDNS, HTTP server, auth, `dispatch_api_request()`, HID queue, LED |
| `firmware/relay_client.c`, `relay_client.h` | Outbound `wss://` relay client: DNS, TLS, WebSocket upgrade and framing, reconnect |
| `firmware/mbedtls_config.h` | Lean Mbed TLS 3.6 configuration for the relay client |
| `firmware/usb_descriptors.c` | Device, configuration, report, and string descriptors |
| `firmware/hid_report_desc.h` | Touchscreen and gamepad report descriptors and report packers shared by USB and BLE |
| `firmware/ble_hid.c`, `ble_hid.h` | BLE HOGP peripheral, sixteen flash-persisted host slots, LED mode store, pairing/selection policy |
| `firmware/ota.c`, `ota.h`, `partition_table.json` | A/B partition discovery, staged writes, and boot confirmation |
| `firmware/ble_hid.gatt` | GATT profile (GAP, GATT, Battery, Device Information, HID); compiled to `ble_hid_db.h` |
| `firmware/btstack_config.h` | BTstack configuration (LE peripheral, Secure Connections, CYW43 flow control) |
| `firmware/tusb_config.h`, `lwipopts.h`, `CMakeLists.txt` | Build configuration |
| `scripts/init-secrets.py` | Creates/updates the local secrets file (mode `0600`) |
| `scripts/build-and-flash.py` | Generates the build-local config header, builds, flashes |
| `scripts/hidctl.py`, `bin/hidctl` | Stdlib-only CLI client |
| `tests/test_hidctl.py` | Client and build-script unit tests (loopback servers only, no real secrets) |
| `tests/test_relay_client_host.py`, `tests/firmware_host/` | Host build of `relay_client.c` against stub lwIP, driven through ctypes |
| `tests/test_firmware_main_host.py`, `tests/firmware_host/main_harness.c`, `main_stubs/` | Host build of `main.c` (batch, touch, gamepad, USB detach, keep-awake, consumer names, `/status`, descriptors) against stub TinyUSB/lwIP/CYW43/BLE |
| `tests/hid_desc_util.py` | Compiles the BLE report map with the host C compiler and parses HID report descriptors for the tests |
| `ROADMAP.md` | Pico Hands feature backlog and milestone plan |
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

Required: the Pico SDK (2.x, with the `tinyusb`, `cyw43-driver`, `lwip`,
`mbedtls`, and `btstack` submodules), the official **Arm GNU Toolchain 14.3.rel1**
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

Optional relay keys (all omitted means no relay; the firmware then contains
no TLS code):

| Key | Meaning |
| --- | --- |
| `relay_url` | `https://host[:port][/prefix]` (or `http://` for a plain test relay). `wss://`/`ws://` are accepted as aliases. |
| `device_id` | Relay device ID; default `hostname`, then `pico-hid-1`. Must match `^[A-Za-z0-9._-]{1,64}$`. |
| `relay_device_token` (or `device_token`) | Compiled into the firmware for `Authorization` on the WebSocket upgrade. Default `token`. |
| `relay_client_token` (or `client_token`) | Used by `hidctl` and the BOOTSEL fallback for relay calls. Default `token`. |
| `relay_ca_pem` or `relay_ca_file` | PEM certificates to trust instead of the pinned ISRG Root X1/X2 (for a private CA or a future Let's Encrypt root). |

`init-secrets.py --relay-url URL [--device-id ID]` adds these and generates
separate random device and client tokens; `--rotate-relay-tokens` replaces
them, and `--relay-secrets-out PATH` writes or updates the relay's own
secrets file (`{"client_token", "devices": {id: token}}`, mode `0600`) to
copy to the relay host.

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
compiled into the firmware, so treat built firmware files as secret.

Flashing first tries `picotool load -f`. That works when the board is already
in BOOTSEL mode; the HID firmware has no picotool reset interface. If it
fails, the script sends `POST /reboot/bootsel` over Wi-Fi to the running
firmware and retries. If that LAN request fails and `relay_url` is
configured, it sends the same request through the relay. As a last resort,
hold BOOTSEL while plugging the board in.

`--dummy-build` uses placeholder values that include a relay URL, so the
compile check builds and links the TLS and WebSocket code. The build prints
the ELF's `text`/`data`/`bss` with `arm-none-eabi-size`. The v0.6.0 dummy
build (relay, TLS, TinyUSB, and BTstack all linked) reports `text` 682,408
and `bss` 106,784 bytes; the image is 678,316 bytes of flash (UF2 1,357,312
bytes) and statically allocated RAM ends about 112 KB into the 520 KB SRAM.
Touch, gamepad, and their two USB interfaces add about 15 KB of `text` and
1.5 KB of `bss` over v0.5.0 (`text` 667,672, `bss` 105,280). The larger
relay message buffer for 8 KB batches and the batch parser accounted for
most of the 12 KB `bss` increase from v0.4.0 to v0.5.0 (v0.4.0: `text`
655,464, `bss` 93,496). Each LAN HTTP connection allocates its 12 KB request/response
buffers from the heap while it is open. The v0.3.0 build was about 537 KB of
`text`; BTstack and the CYW43439 Bluetooth firmware add about 118 KB. The 220 KB CYW43439 Wi-Fi firmware blob is part
of `text`. A TLS connection also
allocates from the heap: 16 KB receive and 4 KB send record buffers plus the
handshake working set (an estimate of 25-40 KB in total; not yet measured on
hardware).

## Firmware updates over Wi-Fi or relay

### One-time USB BOOTSEL provisioning

An existing unpartitioned dongle needs physical access to the BOOTSEL
button. Build with the dongle's normal local secrets so the provisioned
firmware can join Wi-Fi. Hold BOOTSEL while connecting the dongle by USB
and leave only the intended RP2350 in BOOTSEL mode.

```sh
scripts/build-and-flash.py --provision-ota --build-only  # build and verify both files offline
scripts/build-and-flash.py --provision-ota --dry-run     # also print the USB commands
scripts/build-and-flash.py --provision-ota              # install table and Slot A over USB
bin/hidctl ota status                                  # expect active 0, target 1
```

Picotool generates `firmware/build/partition_table.uf2` with its BTstack
compatibility check enabled and verifies the table hash. Provisioning
writes the table and the Slot A image at their physical offsets, verifies
both writes, then reboots. The layout uses these half-open flash offsets.

| Region | Offsets | Size |
| --- | --- | --- |
| RP2350 partition table area | `0x000000..0x002000` | 8 KiB |
| Partition 0, Slot A | `0x002000..0x1FE000` | 2032 KiB |
| Partition 1, Slot B (linked to A) | `0x1FE000..0x3FA000` | 2032 KiB |
| Reserved and persistent data | `0x3FA000..0x400000` | 24 KiB |

The reserved region includes the BLE slot sector at `0x3FC000`, BTstack's
bond storage at `0x3FD000..0x3FF000`, and the RP2350-E10 reserved sector.

### Subsequent updates

```sh
# One-liner: build from source and push wirelessly over LAN or relay OTA (waits for confirmation)
bin/hidctl ota build-and-flash                 # or: bin/machine-control hid --via relay ota build-and-flash
bin/hidctl ota build-and-flash --dry-run       # build and run a read-only target check
scripts/build-and-flash.py --ota               # equivalent from the build script

# Or build and upload in two steps:
scripts/build-and-flash.py --build-only
bin/hidctl ota flash firmware/build/pico_wireless_hid.uf2 --dry-run
bin/hidctl --via relay ota flash firmware/build/pico_wireless_hid.uf2 --wait
bin/hidctl ota abort   # discard an incomplete upload
```

The CLI accepts a `.uf2` or `.bin` built for this dongle. Dry-run reads
`/ota/status` and checks capacity. Actual uploads send sequential chunks of
up to 4096 raw bytes and retry a busy sector write. Flash work runs in the
main loop while the LAN and relay handlers stage chunks. The firmware holds
the boot sector until the exact uploaded byte count, SHA-256, and PICOBIN
metadata have been verified. It marks the inactive image for trial before
publishing the boot sector.

Commit requests a flash-update boot. The new firmware confirms from the
main loop once USB initialization and Wi-Fi association with an IP address
succeed. The ROM watchdog returns to the prior image if the trial cannot
confirm within about 16.7 seconds. The ROM may remove the old app header
**after** confirmation when the new image loses the ROM's version comparison.
`--wait` checks both status routes for the new partition with no confirmation
pending. Its default timeout is 30 seconds.

The existing Bearer token authorizes firmware updates as well as HID input.
SHA-256 verifies the transfer. Use firmware built from the intended source
and with the dongle's Wi-Fi and relay settings.

Compiled `.uf2` images embed the build-time Wi-Fi credentials and the relay
device token. LAN OTA therefore sends them over plain HTTP on the local
network, and relay OTA sends them through the configured relay (encrypted on
the wire only when the relay uses `https://` / `wss://`, and cleartext if
configured with `http://` / `ws://`). This is the same trust boundary as
Bearer-authenticated LAN and relay control, so use TLS relays and update only
over networks and relays you trust.

## Relay client

With `relay_url` set, the firmware connects out to the relay described in
[`relay/README.md`](relay/README.md):

1. resolve the host with lwIP DNS;
2. connect with lwIP `altcp_tls` over Mbed TLS: TLS 1.2, SNI, and a
   required certificate chain to the pinned ISRG Root X1 or X2 (or the
   `relay_ca_pem` override) with host name verification;
3. send `GET <prefix>/ws/device/<device_id>` with `Upgrade: websocket`, a
   random `Sec-WebSocket-Key`, and `Authorization: Bearer <device token>`,
   and check `Sec-WebSocket-Accept`;
4. answer request frames `{"id","method","path","body"}` with masked reply
   frames `{"id","status","body"}`, where `body` is the handler's JSON;
   answer pings with pongs; and
5. on any error, a close frame, or 65 s without traffic (the relay pings
   every 25 s), close and reconnect after an exponential backoff from 2 s to
   30 s with jitter. A session that lasted at least 30 s resets the backoff.

All of this runs from the main loop and lwIP callbacks without blocking, so
USB and HID reports keep flowing. Requests through the relay are treated as
authenticated: the relay has already checked the caller's client token, and
the device authenticated the relay by its certificate. A relay request
message over 10,240 bytes gets `413`; that leaves room for an 8 KB
`POST /batch` body plus the request framing (the relay's own default
`MAX_BODY_BYTES` is 9216). `/status` reports `relay_configured`, `relay_connected`,
`relay_state` (`disabled`, `idle`, `resolving`, `connecting`, `upgrading`,
`connected`, `closing`, `backoff`), and `relay_error` (the last failure
reason, never a secret).

Certificate validity dates are not checked, because the dongle has no
trusted clock. Chain, signature, and host name checks are enforced. TLS 1.3
is not enabled (it would need Mbed TLS's PSA core); Caddy, nginx, and Go
servers accept TLS 1.2.

## BLE host slots

The firmware is a BLE HID-over-GATT peripheral (HOGP) with one composite HID
service: Report ID 1 keyboard (8 bytes, plus a 1-byte LED output report),
Report ID 2 relative mouse (5 bytes: buttons, dx, dy, wheel, pan), and
Report ID 3 consumer control (one 16-bit usage, 0x000..0x3FF), Report ID 4
touchscreen (7-byte input plus a 1-byte Contact Count Maximum feature report
that reads 1), and Report ID 5 gamepad (7 bytes). It also serves GAP
(appearance: keyboard), GATT (database hash), a Battery Service fixed at
100 %, and Device Information with the same VID/PID as USB in the PnP ID.
The absolute mouse is USB-only; the touchscreen works on both transports.

v0.6.0 appends the three Report ID 4 and 5 characteristics after the HID
Control Point, so every earlier attribute handle is unchanged, but the
report map and the GATT database hash change. A host bonded under v0.5.0
should re-read the database when it sees the new hash; if touch or gamepad
input does nothing on such a host while keyboard input works, remove the
device on the host and `ble pair` the slot again.

Pairing uses LE Secure Connections with bonding and the `NoInputNoOutput`
I/O capability ("Just Works"): the host shows a pair/connect prompt, and no
PIN is typed. Report characteristics require an encrypted link with a
16-byte key.

**Slots.** There are sixteen slots, `0`..`15`. Each slot stores a name (1-31 of
`A-Z a-z 0-9 space . _ -`, not all digits), whether it is paired, and the
bonded host's identity address. Each slot advertises as
`Pico-HID-<slot>` from its own Random Static address, derived from the
RP2350 unique board ID and the slot index (top two bits `11`), so the
addresses are stable across reboots and reflashing. Bonding keys live in
BTstack's LE Device DB (16 entries); the slot table maps each bond to its slot.

| Operation | Behavior |
| --- | --- |
| `pair <slot> [--name N] [--timeout-s 60] [--profile standard\|desktop\|full]` | Drops any BLE link, deletes the slot's previous bond, makes it the active slot, sets its BLE HID profile (default `standard`: keyboard + mouse + consumer + touch, 249 B report map, iOS/iPadOS-safe; opt-in `desktop`: keyboard + relative mouse + consumer only, 161 B prefix omitting touch and gamepad so ChromeOS / older Linux kernels bind `hid-generic` instead of `hid-multitouch` and expose `REL_X`/`REL_Y`; opt-in `full`: adds Report ID 5 gamepad, 317 B, for non-iOS hosts), and advertises discoverably for 1-300 s. The first host to complete pairing is bound to the slot; pairing then ends. On timeout the dongle stops advertising (the slot is unpaired). |
| `profile <slot\|name> <standard\|desktop\|full>` | Updates a slot's persisted BLE HID profile without clearing its bond (rejected with `409` while the slot is actively pairing or while an OTA trial is `pending_buy`). Returns `"re_pair_required": true` if the slot is already paired and the profile changed: hosts cache the HID Report Map at pairing time, so forget and re-pair on the host for a profile change to take effect. BLE requests for reports omitted by the active slot's profile (touch on `desktop`; gamepad on `standard` or `desktop`) are rejected with `409` on both single endpoints and atomic `/batch` requests (USB HID interfaces are unaffected). Existing pre-`0.9.0` bonds automatically retain `full` on OTA upgrade, existing `0.9.0`/`0.9.1` bonds keep their stored `standard`/`full` choice, and fresh pairings default to `standard`. All profiles share one GATT database (`ble_hid.gatt`), keeping `GATT_DATABASE_HASH` and persisted CCCDs intact across slots and OTA updates. |
| `select <slot\|name>` | Requires a paired slot (`409 slot not paired` otherwise). Drops the current link, switches to the slot's address and profile, and advertises for reconnection; only that slot's bonded host can complete a connection. Persists the active slot. Selecting the slot that is already connected does nothing. |
| `disconnect` | Drops the link and stops advertising until the next `select` or `pair`. After a reboot the active slot advertises again. |
| `forget <slot\|name>` | Deletes the slot's bond, clears its name, and resets its profile to `standard`. If it is the active slot, the link drops and advertising stops. |

**ChromeOS relative mouse (`desktop` profile, v0.9.2+):** On ChromeOS devices
whose kernel binds composite BLE HID descriptors containing a Digitizer /
Touch Screen collection to `hid-multitouch` (observed on ChromeOS Linux 5.4),
the 249-byte `standard` map does not expose relative pointer axes
(`REL_X`/`REL_Y`). Pair ChromeOS slots with `--profile desktop` (the 161-byte
keyboard + relative mouse + consumer prefix, omitting touch and gamepad) so the
kernel binds `hid-generic` and exposes both pointer axes:

```sh
bin/machine-control --target <dongle> hid ble pair <slot> --name <label> --profile desktop
```

If a Chromebook was previously paired on `standard`, forget the old
`Pico-HID-<slot>` entry in ChromeOS Bluetooth settings and re-pair with
`--profile desktop` (or update with `hid ble profile <slot> desktop` and then
forget/re-pair) because ChromeOS caches the HID Report Map at pairing time.
Over BLE, `touch/*` and `gamepad/*` (and matching `/batch` steps) return `409`
while a `desktop` slot is active; USB touchscreen and gamepad remain available
whenever USB is attached.

Outside pairing mode, the dongle rejects new pairing requests and
disconnects any connection that does not encrypt with the active slot's
bond within 10 s. During pairing mode (v0.8.0+), if a peer connects and does
not complete pairing within 8 s (for example a previously-bonded nearby host
that reconnects and sits unencrypted), the dongle drops that stale link and
resumes pairing advertising for the remainder of the pairing window. After a
host disconnects (for example a TV going to
standby), the dongle keeps advertising on the same slot so the host can
reconnect.

**Directed reconnect.** Whenever reconnect advertising starts for a paired
slot — at boot, on `select`, and after the slot's host disconnects — and the
stored host identity address is public (type 0) or random static (type 1),
the dongle first sends a high-duty-cycle directed burst (`ADV_DIRECT_IND`)
addressed to that host. Hosts that ignore undirected advertising while idle
(some TVs, Windows, Linux) reconnect faster. The controller ends the burst
after at most 1.28 s with connection-complete status `0x3C`; a 1.4 s timer
is a backstop. A `0x3C` counts only after the controller has acknowledged
this burst's parameters and enable, so a late timeout from the previous
slot's burst cannot cut a newly selected slot's burst short (a 1 s timer
covers a missing acknowledgment). Either way the dongle continues with ordinary undirected
`ADV_IND`. A host that uses resolvable private addresses (such as iOS) may
not answer the directed burst; it reconnects through the undirected
fallback as before. A bond made outside pairing mode is deleted. While pairing mode
is active the LED shows a rapid double-blink once per second (see
[LED patterns](#led-patterns)).

BTstack keeps one bond per host identity. Pairing a host that is already
bound to another slot moves it: the other slot is marked unpaired.

**Flash layout** (pico2_w, 4 MiB):

| Range | Use |
| --- | --- |
| `0x000000`.. | Firmware image (about 680 KB in v0.6.0) |
| `0x3FC000`-`0x3FCFFF` | BLE slot table: one 4 KB sector, `PICO_FLASH_BANK_STORAGE_OFFSET - FLASH_SECTOR_SIZE` |
| `0x3FD000`-`0x3FEFFF` | BTstack TLV flash bank (bonds), the SDK default `PICO_FLASH_BANK_STORAGE_OFFSET` |
| `0x3FF000`-`0x3FFFFF` | Left free by the SDK for RP2350 erratum E10 |

The slot table (v2, v0.8.0+) is a 656-byte base record (`magic = "HBLS"`,
version `2`, length `656`, active slot, persisted LED mode `auto`/`off`/`on`,
`slot_standard_mask`, sixteen slot entries, and CRC-32) written across three
256-byte flash pages (768 bytes total). From v0.9.2, an optional 20-byte
CRC-protected extension trailer (`magic = "HBLX"`, version `1`,
`slot_desktop_mask`, bound `base_crc32`, and its own CRC-32) is stored in bytes
`656..675` of the existing page-2 padding (still 768 bytes / 3 flash pages,
zero sector or partition layout change). Each `desktop` slot also keeps its
`slot_standard_mask` bit set, so:

- **Upgrade from v0.4.0–v0.7.0 (v1 6-slot, 256 B):** automatically migrates
  slots `0`..`5` (paired slots retain `full`, unpaired default to `standard`),
  leaves slots `6`..`15` empty with LED mode `auto`, preserves deterministic
  Random Static addresses byte-for-byte, and defers writing flash until an OTA
  trial boot is confirmed (`!pending_buy`).
- **Upgrade from v0.8.0 / v0.9.0 / v0.9.1 (v2, no `HBLX` trailer):** loads the
  656-byte v2 record with `slot_desktop_mask = 0` and zero boot-time flash
  writes; pre-`0.9.0` bonds (`slot_standard_mask == 0`) remain `full` and
  `0.9.0`/`0.9.1` `standard`/`full` slots stay unchanged.
- **OTA trial rollback & manual downgrade to v0.8.0–v0.9.1:** while an OTA
  trial boot is `pending_buy`, flash writes are deferred and `ble pair`,
  `ble profile`, and `ble forget` return `409`, so a watchdog rollback always
  sees the untouched pre-OTA sector. Even after confirmation, bytes `0..655`
  remain a valid v2 `slot_store_t` with a valid CRC-32, so downgrading to
  v0.8.0–v0.9.1 preserves all 16 slots, names, LED mode, and bonds (`desktop`
  slots degrade cleanly to `standard` on v0.9.0/v0.9.1).

A base record that fails any check loads as sixteen empty `standard` slots with
LED mode `auto`; a corrupted or mismatched `HBLX` trailer is ignored without
discarding the valid v2 slots.
Compile-time asserts keep the sector below the TLV bank, and at boot the
firmware refuses to write it if the image would reach it. Writes are
deferred to the main loop and run through `flash_safe_execute()`, never
from the BTstack or lwIP context, and are skipped when nothing changed.

`/status` reports `ble_enabled`, `ble_connected` (connected, encrypted, and
verified as the slot's host), `ble_slot`, `ble_pairing`, and `ble_state`
(`off`, `idle`, `advertising`, `pairing`, `connected`, `ready`). From 0.5.0
it also reports BLE health: `ble_adv_mode` (`off`, `pairing`, `directed`,
`undirected`), `ble_last_connected_ms` (uptime of the last verified
connection, 0 if none), `ble_last_disconnect_reason` (HCI reason code of the
last disconnection, 0 if none), and `ble_connect_count` (verified
connections since boot). `GET /ble/slots` carries the same values as
`adv_mode`, `last_connected_ms`, `last_disconnect_reason`, and
`connect_count`.

The v0.5.0–v0.7.0 changes leave the v1 slot table format untouched; v0.8.0
migrates v1→v2 automatically on first boot so existing paired slots survive
reflashing and OTA updates intact.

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
- **Relay:** the entry's `hardware.relay_url`, then `relay_url` from the
  secrets file. The device ID and client token come from the secrets file
  (see above).
- **Route:** `--via auto|lan|relay`, then `$USB_HID_VIA`, default `auto`.
  A controller configured with only a relay client token uses the relay
  directly. Otherwise `auto` tries the LAN with a 2.5 s connect timeout
  (name resolution included). It falls back to `<relay_url>/d/<device_id>/<path>` with the
  client token only when the LAN request was certainly not delivered: name
  resolution failure, connection refused or unreachable, connect timeout, or
  any network failure of a `GET`. A `POST` that fails after connecting is
  reported, not retried, because the dongle may have queued it. HTTP errors
  from the dongle (400, 401, 429, ...) never trigger a fallback. Once the
  LAN has failed, the rest of that invocation (for example a `drag`) uses
  the relay, with one note on stderr. Without a relay configuration, `auto`
  is the same as `lan`.
- **Transport:** `--transport auto|usb|ble`, then `$USB_HID_TRANSPORT`. When
  set, `type`, `key`, `consumer`, `release`, `move`, `click`, `scroll`,
  `abs`, `drag`, `batch`, `keepawake`, `touch`, and `gamepad` send it as `"transport"`; otherwise the firmware uses
  `auto` (USB when mounted, else the connected BLE host). The flag may also
  follow the subcommand (`hidctl type hi --transport ble`). `abs`, `drag`,
  and `click --x/--y` refuse `ble` before sending anything.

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
bin/hidctl devices                                # GET <relay_url>/devices; never prints tokens
bin/hidctl --via relay status                     # any command, forced through the relay (or --via lan)
bin/hidctl health                                 # unauthenticated liveness
bin/hidctl status                                 # Wi-Fi, USB mount/suspend, queue, firmware version
bin/hidctl type 'hello world\n'                   # US QWERTY key positions; \n => Enter
bin/hidctl key cmd+space                          # combos: ctrl+alt+del, shift+tab, f12, 0x65 ...
bin/hidctl key shift --action down                # hold; pair with --action up or `release`
bin/hidctl consumer vol_up                        # or 0xE9; see names below
bin/hidctl move 120 -40                           # relative mouse
bin/hidctl abs 0.5 0.5 --norm                     # absolute pointer (0..1 or 0..32767)
bin/hidctl click --x 0.25 --y 0.8 --norm --count 2
bin/hidctl drag --from-x 0.2 --from-y 0.5 --to-x 0.8 --to-y 0.5 --norm [--button left] [--steps 12]
bin/hidctl scroll -3 [--pan 2]
bin/hidctl release                                # clear queue; release keys, buttons, consumer usage
bin/hidctl usb off                                # software-detach USB (host sees unplug); auto -> BLE
bin/hidctl usb on                                 # re-attach; the host re-enumerates
bin/hidctl led                                    # query onboard LED mode (auto|off|on) and state
bin/hidctl led off                                # stealth mode: LED always off (persisted in flash)
bin/hidctl led on                                 # LED always solid on (persisted in flash)
bin/hidctl led auto                               # restore status blink patterns
bin/hidctl keepawake on --interval-s 120          # ±1 px nudge after 120 s idle; keepawake off
bin/hidctl batch --file macro.json                # atomic sequence; also --json '...' or stdin
bin/hidctl batch --dry-run --json '[{"op": "key", "key": "cmd+space"}]'   # print the normalized body
bin/hidctl touch tap 0.5 0.5 --norm               # touchscreen tap (0..1 with --norm, or 0..32767)
bin/hidctl touch swipe 0.5 0.8 0.5 0.2 --norm --duration-ms 300 --steps 16
bin/hidctl touch down 1000 2000                   # then: touch move 1500 2000; touch up
bin/hidctl gamepad press a                        # press, hold 100 ms, release; also dpad_up, start select
bin/hidctl gamepad state --buttons lb --lx -127   # hold a whole state until changed or released
bin/hidctl gamepad release                        # back to neutral
bin/hidctl ota status                             # partition, staging progress, and trial state
bin/hidctl bootsel                                # reboot into the USB bootloader for reflashing
bin/hidctl reboot

bin/hidctl ble slots                              # sixteen slots, active slot, profiles, link and pairing state
bin/hidctl ble pair 0 --name office-tv            # advertise "Pico-HID-0" (default 'standard' profile, iOS-safe)
bin/hidctl ble pair 5 --name phone --profile full # opt in to 'full' profile (adds BLE gamepad; non-iOS hosts)
bin/hidctl ble profile phone full                 # switch an existing slot between 'standard' and 'full'
bin/hidctl ble select office-tv                   # or a slot number; works through the relay too
bin/hidctl --transport ble consumer home          # force BLE even while USB is mounted
bin/hidctl ble disconnect                         # drop the link and stop advertising
bin/hidctl ble forget 1                           # delete the bond, name, and profile
```

### Keyboard layout and text entry

Pico Hands behaves like a hardware keyboard over both USB and Bluetooth.
`hid type` and the batch `type` step turn ASCII into USB HID key usages and
modifiers using a fixed **US QWERTY** table. For example, `P` sends Shift and
the key at the US `P` position. That produces `P` in US QWERTY and `L` in US
Dvorak. `hid key p` likewise selects that physical key position.

The target's active input source interprets the reports. Check the source in
the focused app or at the sign-in screen, especially if the OS remembers a
layout per window or per keyboard. Caps Lock, dead keys, Compose, input
methods, and app shortcuts can also affect the result. Enter, Escape, arrows,
and mouse input work independently of the letter layout, though the current
app still decides what those inputs do.

For exact text, select US QWERTY on the target or translate the desired text
to physical keys and modifiers for its active layout, then use `hid key` or a
batch of `key` steps. For example, `hid key shift+r` sends the position that
produces `P` in US Dvorak. `type` always uses its built-in US QWERTY table.
For Unicode, use a target-native text API where available.

A successful `type` response reports the number of characters queued in
`chars`. Observe the target to confirm the received text. Batch `type` rejects
unsupported characters before queuing any input.

To diagnose a mismatch, focus an empty, disposable text field and send a
short sample such as `Pico Hands 824 Yz @[] -_ +?` with no trailing Enter.
Compare the visible characters and record the target input source, transport,
and firmware version. A raw key event confirms key delivery; visible text
also checks the layout and input method.

| Target | Active input source | Observed over BLE, firmware 0.9.2 |
| --- | --- | --- |
| Windows 11 | US Dvorak | The `Pico Hands` prefix appeared as `Lcjr Dabeo`. All 18 keystrokes arrived. |
| ChromeOS R150 | US QWERTY | `calculator` appeared as entered in Launcher. Pico key presses entered `6*7` in Calculator. |

Direct layout-library checks on Ubuntu 26.04 (`libxkbcommon`) and macOS 26.6.2
(`UCKeyTranslate`) used the same US QWERTY key positions and Shift modifiers
for `Pico Hands 824 Yz @[] -_ +?`. Both mapped US QWERTY to the original sample
and US Dvorak to `Lcjr Dabeo 824 F; @/= [{ }Z`. Both German maps produced `Zy`
for `Yz` and `"ü+` for `@[]`. The German XKB map returned a dead-grave keysym
for the US `+` keystroke. The input method and following key affect what a
dead key inserts in an app.

### Consumer keys

Consumer names (firmware and `hidctl` share one table; case-insensitive,
`-` equals `_`): `vol_up` 0x00E9, `vol_down` 0x00EA, `mute` 0x00E2,
`play_pause` 0x00CD, `next` 0x00B5, `prev` 0x00B6, `stop` 0x00B7, `home`
0x0223 (AC Home), `back` 0x0224 (AC Back), `search` 0x0221 (AC Search),
`menu` 0x0040, `menu_pick` 0x0041, `menu_up` 0x0042, `menu_down` 0x0043,
`menu_left` 0x0044, `menu_right` 0x0045, `power` 0x0030, `sleep` 0x0032,
`captions` 0x0061 (Closed Caption), `brightness_up` 0x006F,
`brightness_down` 0x0070. Any usage from 0x0001 to 0x03FF can be given as
hex. Hosts decide which usages they honor.

### Batch sequences

`hid batch` sends one `POST /batch` with up to 64 steps. Input is a JSON
object `{"transport"?: "auto|usb|ble", "steps": [...]}` or a bare list of
steps, from `--json`, `--file` (`-` for stdin), or stdin. The batch-level
`transport` wins over `--transport`; a step's own `transport` wins over
both. `hidctl` validates the batch and translates conveniences before
sending; `--dry-run` prints the result without contacting the dongle.

| `op` | Fields (firmware) | `hidctl` conveniences | Events |
| --- | --- | --- | --- |
| `key` | `key` (keycode) or `keys` (≤6 keycodes), `modifiers`, `action` `tap`\|`down`\|`up`, `hold_ms` 4..2000 = 20 | `key: "cmd+space"`, `keys: ["ctrl", "c"]` | 2 (tap) or 1 |
| `type` | `text` (≤512 US-ASCII; ≤255 fit the queue), `delay_ms` 4..200 = 12 | — | 2 per character |
| `mouse_move` | `dx`, `dy`, `wheel`, `pan` (±8128), `buttons`? | — | ±127 per report |
| `mouse_click` | `button` mask 1..31 = 1, `count` 1..3, `hold_ms` 4..2000 = 25 | `button: "right"` | 2 per click |
| `mouse_abs` | `x`, `y` 0..32767, `click`, `button`, `buttons`? (USB only) | `norm: true` with 0..1 coordinates, button names | 1, or 3 with `click` |
| `mouse_scroll` | `dy` (wheel), `dx` (pan), ±127 | — | 1 |
| `consumer` | `key` (name) or `usage` 1..0x3FF, `hold_ms` 4..2000 = 40 | `usage: "0x0223"` | 2 |
| `wait` | `ms` 0..5000; all waits ≤ 30000 | — | 1 (0 for `ms: 0`) |
| `touch_tap` | `x`, `y` 0..32767, `hold_ms` 1..5000 = 40 | `norm: true` with 0..1 coordinates | 2 |
| `touch_down` | `x`, `y` | `norm` | 1 |
| `touch_move` | `x`, `y` (409 without a contact down) | `norm` | 1 |
| `touch_up` | `x`?, `y`? (default: last position) | `norm` | 1 |
| `touch_swipe` | `x1`, `y1`, `x2`, `y2`, `duration_ms` 20..5000 = 250, `steps` 2..40 = 12 | `norm` | `steps` + 2 |
| `gamepad_state` | `buttons` 0..65535, `hat` 0..8, `lx` `ly` `rx` `ry` ±127; omitted fields neutral | button names, `dpad_*`, hat names | 1 |
| `gamepad_press` | `buttons` and/or `hat` 0..7, `hold_ms` 1..5000 = 100 | button names, `dpad_*`, hat names | 2 |
| `gamepad_release` | — | — | 1 |

```json
{"transport": "usb", "steps": [
  {"op": "key", "key": "cmd+space"},
  {"op": "wait", "ms": 300},
  {"op": "type", "text": "Terminal\n"},
  {"op": "consumer", "key": "vol_down", "transport": "ble"}
]}
```

The firmware rejects the whole batch with 400 (`"steps[N]: ..."` plus
`"step": N`) for any invalid step, 409 when a step's transport has no
connected host, and 429 (`events`, `free`) when the batch would not fit in
the 511-event queue; nothing is enqueued in those cases. `hidctl` computes
the same expansion (the Events column) and refuses a batch of more than 511
events, which no dongle could ever accept; `--dry-run` reports the count as
`events`. Every object must use each field name once (also counting escaped
spellings such as `"tr\u0061nsport"`) and only the fields listed for its
`op` plus `op` and `transport`; anything else is a 400. A `200` reply
(`steps`, `events`, `wait_ms`, `usb`, `ble`) means the whole batch was
queued. Steps run in order with the same per-report timing as the single
endpoints; `/kbd/release` still clears the queue mid-batch (only the
released transport's input when it names one). Touch contact
and gamepad state carry from step to step and into later requests, so a
batch may start with `touch_move` after an earlier `touch_down`. Bodies of at
least 8 KB fit over both routes (LAN request buffer 10 KiB; relay default
`MAX_BODY_BYTES` 9216); `hidctl` refuses bodies over 9216 bytes.

### USB detach and keep-awake

`hid usb off` makes the host see the USB HID device unplug while the dongle
stays powered from the port and keeps serving Wi-Fi and BLE. It releases
held keys, buttons, and consumer usages first, drops queued USB input, and
makes `auto` choose BLE. USB requests then fail with 409 `usb disabled`.
`hid usb on` reconnects; USB input is accepted again after the host
re-enumerates. An `on` that arrives before the detach has finished still
lets it complete (release reports, disconnect, a 50 ms pause) before the
device re-attaches, so the host always sees a full unplug. The setting is
not persisted: every boot starts attached.

`hid keepawake on [--interval-s N] [--transport auto|usb|ble]` makes the
dongle send a relative mouse move of +1 px and, 20 ms later, −1 px when no
real input has been sent for `N` seconds (5..3600, default 60) and the queue
is empty. It repeats every `N` seconds while idle. Nudges go only to a ready
transport, never wake a suspended USB host (a nudge pending when the host
suspends is dropped), are skipped while that transport's host holds a mouse
button, do not count as activity for the idle timer or `events_sent`, and
are counted in `keepawake_nudges`. Fields that are omitted keep their
previous values; any `POST /keepawake` discards a nudge still queued under
the previous settings. Keep-awake is off after every boot.

### Touchscreen and gamepad

**Touchscreen.** One contact (Contact Identifier 0) on a HID Digitizer
Touch Screen, with absolute X and Y 0..32767 that the host maps to the
whole screen. Unlike the absolute mouse it produces real touches: no
cursor, pointer acceleration, or AssistiveTouch. `hid touch` takes
coordinates like `hid abs`: integers 0..32767, or 0..1 fractions with
`--norm`.

- `tap X Y [--hold-ms 1..5000]` puts the contact down, holds it (default
  40 ms), and lifts it.
- `down X Y`, `move X Y`, `up [X Y]` drive a held contact. `move` without a
  contact is 409 `no touch contact down`. `up` lifts at the last position
  unless X Y are given, and is harmless when nothing is down.
- `swipe X1 Y1 X2 Y2 [--duration-ms 20..5000] [--steps 2..40]` puts the
  contact down at the start, sends `steps` (default 12) evenly interpolated
  moves ending exactly at the end point, spaced so the last move arrives
  `duration_ms` (default 250) after the down, and lifts 8 ms later. It costs
  `steps` + 2 queue events and is refused whole with 429 when they do not
  fit. `duration_ms` is a scheduling target: each report waits for the
  transport's next polling opportunity (USB interrupt endpoints every 5 ms,
  BLE once per connection interval, typically 15-30 ms), so a short or
  many-step swipe can take longer, and moves closer together than the
  polling interval are delivered no faster than it allows.

**Gamepad.** 16 buttons, a hat switch, and two 8-bit sticks (X/Y left, Z/Rz
right, -127..127; negative Y is up). Triggers are digital buttons.

- `press BUTTON... [--hold-ms 1..5000]` adds the buttons and/or a d-pad
  direction to the current state for `hold_ms` (default 100), then restores
  that state.
- `state [--buttons ...] [--hat ...] [--lx N] [--ly N] [--rx N] [--ry N]`
  sets the whole state; omitted fields are neutral (no buttons, hat
  centered, sticks 0). It stays until changed or released.
- `release` returns to neutral.

Button names map to HID buttons in Linux/Android evdev order: `a` 1, `b` 2,
`c` 3, `x` 4, `y` 5, `z` 6, `lb`/`l1` 7, `rb`/`r1` 8, `lt`/`l2` 9,
`rt`/`r2` 10, `select`/`back` 11, `start`/`menu` 12, `home`/`guide` 13, `l3`
14, `r3` 15, and `btn1`..`btn16` for any button. `dpad_up`, `dpad_down`,
`dpad_left`, and `dpad_right` set the hat; two of them make a diagonal.
Hat values are 0..7 for N, NE, E, SE, S, SW, W, NW and 8 for centered (also
`up`, `up_right`, ..., `center`). `--buttons` and batch `buttons` take names
joined by `+` or `,`, or a `0xMASK`; a JSON integer is a mask, and a bare
decimal string is refused as ambiguous.

**Which transport holds it.** A held contact or non-neutral gamepad state
belongs to the transport and link that received it. While it is held,
`auto` requests for that device go to the same transport, and a request
for the other transport gets 409 (`touch contact held on ble (release it
there first)`). A USB detach, BLE disconnect, or slot change ends it,
because the host drops the device's state with the link. `hid release`
(`/kbd/release`) lifts the contact at the last position the host saw and
returns the gamepad to neutral on the transports it releases, and
`hid usb off` does the same before detaching. Keep-awake skips its nudges
while a contact is down. `/status` reports `touch_down` and
`gamepad_active`.

Host support is not yet verified on hardware. Android, ChromeOS, Linux, and
Windows have native HID touchscreen and generic HID gamepad drivers.
For Windows' touchscreen profile the USB touchscreen interface declares
Report IDs (input 1, Contact Count Maximum feature 2, answered through
`GET_REPORT`) and both transports' descriptors give X and Y a physical
extent (0..3000 in 0.1 mm units); over BLE the touchscreen input and
feature reports both use Report ID 4. Windows games that use only XInput do not see a
generic HID gamepad. Apple's GameController framework on macOS, iOS, and
tvOS accepts only supported controller models, and iOS/iPadOS may not
accept an external HID touchscreen at all.

### Through the common CLI

`bin/machine-control hid ...` (from the repository root) runs the same
`hidctl` in-process with the same arguments, output, and exit codes. Global
selection carries over only where it has a `hidctl` meaning:

- `--target ALIAS` becomes `--dongle ALIAS` unless `--dongle` follows `hid`.
- `--registry PATH` becomes `--registry PATH` unless `--registry` follows
  `hid`. The file is read as a `hidctl` testbed registry (entries with
  `machine_control.platform` `usb-hid`).
- `--inventory-provider`, `--claim`, and `--workspace` are not forwarded; the
  dongle is an outer hardware route, not a claimed machine target. Without
  `--registry`, `hidctl` uses its normal resolution above.

`bin/machine-control hid --help` works offline and needs no `--target`.

```sh
bin/machine-control hid --help
bin/machine-control hid list
bin/machine-control --target dongle-1 hid doctor
bin/machine-control --target dongle-1 hid ble slots
bin/machine-control --target dongle-1 hid ble select office-tv
bin/machine-control --target dongle-1 hid --transport ble consumer home
bin/machine-control --registry /path/to/registry.json --target dongle-1 hid key cmd+space
bin/machine-control --target dongle-1 hid usb off
bin/machine-control --target dongle-1 hid batch --file macro.json
bin/machine-control --target dongle-1 hid keepawake on --interval-s 120
bin/machine-control --target dongle-1 hid touch tap 0.5 0.5 --norm
bin/machine-control --target dongle-1 hid gamepad press a
```

`doctor` makes these read-only checks and prints one JSON object:

- `checks.registry`: the matched entry, or a note that local defaults were
  used.
- `checks.secrets_file`: whether the file exists, its octal mode, whether
  group/other have no access (`private`), whether the current user owns it,
  whether it contains LAN and relay client tokens, and how many networks it
  lists. The token for the selected route is sufficient. No value from the
  file is printed.
- `checks.health`: whether `GET /health` answered, plus the firmware version
  and `usb_mounted`.
- `checks.status`: an authenticated `GET /status`, reduced to version, USB
  state, RSSI, IP, queue depth, event count, uptime, and `wifi_connected`.
  The SSID, MAC, and board UID are left out. This check is skipped when the
  dongle is unreachable or no token is configured. With firmware 0.3.0 it
  also carries `relay_configured`, `relay_connected`, `relay_state`, and
  `relay_error`; with 0.4.0, `ble_enabled`, `ble_connected`, `ble_slot`,
  `ble_pairing`, and `ble_state`; with 0.5.0, `usb_enabled`, `ble_adv_mode`,
  `ble_connect_count`, `ble_last_connected_ms`, `ble_last_disconnect_reason`,
  `keepawake_enabled`, `keepawake_interval_s`, `keepawake_transport`, and
  `keepawake_nudges`; with 0.6.0, `touch_down` and `gamepad_active`.
  Firmware 0.7.0 adds `ota_partition_table`, `ota_active_partition`,
  `ota_pending_buy`, and `ota_ready`. Doctor summarizes these in `ota`.
  Firmware 0.8.0 adds `led_mode` and `led_on`.
  `checks.health.route` says whether `lan` or `relay` answered.
- `checks.relay`: `{"ok": true, "relay_configured": false}` without a
  relay. Otherwise `relay_configured`, `relay_url`, `device_id`,
  `client_token_configured`, `relay_health` (unauthenticated `GET /health`
  on the relay), and `device_connected` (from the authenticated
  `GET /devices`). It passes only when the relay answers and lists this
  device as connected.

`ok` is true only when every check passes. `ready` is true when the
authenticated status works and at least one output is connected;
`transports` lists them (`["usb"]`, `["ble"]`, or both) and `ble_slot` is
the active BLE slot. With 0.5.0 firmware the report also has top-level
`usb_enabled`, `keepawake` (`enabled`, `interval_s`, `transport`), and
`ble` (`ble_state`, `ble_adv_mode`, `ble_connect_count`,
`ble_last_connected_ms`, `ble_last_disconnect_reason`, and a
`last_disconnect_reason_name` for common HCI codes); with 0.8.0, `led_mode`
and `led_on`. `diagnostics` is a list
of plain-language notes: USB detached or not mounted, a suspended host, BLE
pairing or advertising without a connected host and the last disconnect
reason, keep-awake being on, a held touch contact or active gamepad, or
firmware older than 0.5.0 or 0.6.0. If the dongle cannot be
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
(bad request), 401 (unauthorized), 404, 409 (the requested transport or slot
is not available: `usb not mounted`, `ble not connected`, `no hid transport
...`, `usb disabled ...`, `slot not paired`, `name already used by another
slot`, `no touch contact down`, `touch contact held on <transport>`,
`gamepad state held on <transport>`), 413 (LAN request over 10 KiB including headers), 429 (queue full), or
503 (`ble unavailable`).

Input endpoints accept an optional `"transport": "auto" | "usb" | "ble"`.
`auto` (the default) uses USB when it is mounted, otherwise the BLE host on
the active slot. The choice is made when the request is accepted, and the
response names it (`"transport": "usb"`). If the chosen route has no
connected host, the request fails with 409 instead of being queued (0.3.0
accepted and silently dropped input while USB was unmounted).
`/kbd/release` with `auto` releases on every connected transport and never
fails for lack of one. With `usb` or `ble` it drops only that transport's
queued input (input queued for the other transport still runs) and falls
back to releasing everywhere only if the other transport's queued input
leaves no room for the release reports. Input dropped by a release never
fires later, even an event the main loop had already taken from the queue,
and BLE input queued for one connection is never sent after a slot switch,
pairing, disconnect, or reconnect. `/mouse/abs` and `/mouse/click` with `x`/`y` are
USB-only: `"transport": "ble"` gets 400 `absolute mouse requires usb
transport`.
A `200` response means the event was **queued**, not that the target acted on
it. Check the effect with a separate observation route.

| Method & path | Body | Effect |
| --- | --- | --- |
| `GET /health` | — | `{"ok", "hostname", "version", "usb_mounted"}`; no auth |
| `GET /status` | — | adds `uid`, `mac`, `ssid`, `ip`, `rssi`, `usb_suspended`, `usb_enabled`, `kbd_leds`, `queue_depth`, `events_sent`, `uptime_ms`, `relay_configured`, `relay_connected`, `relay_state`, `relay_error`, `ble_enabled`, `ble_connected`, `ble_slot`, `ble_pairing`, `ble_state`, `ble_adv_mode`, `ble_last_connected_ms`, `ble_last_disconnect_reason`, `ble_connect_count`, `keepawake_enabled`, `keepawake_interval_s`, `keepawake_transport`, `keepawake_nudges`, `touch_down`, `gamepad_active`, `ota_partition_table`, `ota_active_partition`, `ota_pending_buy`, `ota_ready`, `led_mode`, `led_on`. `usb_mounted` is false while USB is software-detached |
| `POST /kbd/type` | `{"text": str ≤239, "delay_ms": 4..200 = 12}` | US-ASCII press/release per character; returns `chars`; non-ASCII skipped |
| `POST /kbd/key` | `{"modifiers": u8, "keys": [≤6 usages], "action": "tap"\|"down"\|"up", "hold_ms": 4..2000 = 20}` | Boot keyboard report |
| `POST /kbd/release` | `{"transport"?}` | Clears the queue (only the named transport's input with `usb`/`ble`); sends keyboard, mouse-button, and consumer (`0x0000`) releases, plus an absolute-pointer button, touch lift, and gamepad neutral where those are held; returns `usb`/`ble` booleans for where they went |
| `POST /consumer/key` | `{"usage": 1..0x3FF}` or `{"key": "vol_up"}`, `"hold_ms": 4..2000 = 40` | Consumer usage press, hold, release (`0x0000`); returns `usage` |
| `POST /mouse/move` | `{"dx", "dy", "wheel", "pan", "buttons"?}` | Relative; large deltas split into ±127 steps (≤64); returns `steps` |
| `POST /mouse/abs` | `{"x": 0..32767, "y": 0..32767, "buttons"?, "wheel"?, "pan"?}` | Absolute pointer; `buttons` updates held-button state |
| `POST /mouse/click` | `{"button": mask = 1, "count": 1..3, "x"?, "y"?}` | Click; with x and y, moves the absolute pointer first |
| `POST /mouse/scroll` | `{"wheel": ±127, "pan": ±127}` | Relative wheel/pan |
| `POST /batch` | `{"transport"?, "steps": [≤64 steps]}` | Validates everything, then queues the whole sequence (see [Batch sequences](#batch-sequences)); returns `steps`, `events`, `wait_ms`, `usb`, `ble` |
| `POST /touch/tap` | `{"x", "y": 0..32767, "hold_ms": 1..5000 = 40}` | Touch down, hold, lift |
| `POST /touch/down` | `{"x", "y"}` | Puts the contact down (or moves it if already down) |
| `POST /touch/move` | `{"x", "y"}` | Moves the held contact; 409 without one |
| `POST /touch/up` | `{"x"?, "y"?}` | Lifts the contact, by default at its last position |
| `POST /touch/swipe` | `{"x1", "y1", "x2", "y2", "duration_ms": 20..5000 = 250, "steps": 2..40 = 12}` | Down, interpolated moves, lift; 429 (`events`, `free`) if it does not fit |
| `POST /gamepad/state` | `{"buttons"?: 0..65535, "hat"?: 0..8, "lx"?, "ly"?, "rx"?, "ry"?: ±127}` | Sets the whole state; omitted fields neutral |
| `POST /gamepad/press` | `{"buttons"?, "hat"?: 0..7, "hold_ms": 1..5000 = 100}` | Adds buttons/hat for `hold_ms`, then restores the state |
| `POST /gamepad/release` | `{}` | Neutral (no buttons, hat 8, sticks 0) |
| `POST /usb/enable` | `{"enabled": bool}` | Software attach/detach of the USB device; returns `usb_enabled` and `dropped` (queued USB events removed) |
| `GET /led` | — | Returns `{"ok": true, "mode": "auto"\|"off"\|"on", "led_on": bool}` |
| `POST /led` | `{"mode": "auto"\|"off"\|"on"}` | Sets and flash-persists onboard LED mode; returns `{"ok": true, "mode", "led_on"}` |
| `POST /keepawake` | `{"enabled": bool, "interval_s"?: 5..3600, "transport"?}` | Keep-awake nudges; returns the `keepawake_*` fields |
| `GET /ble/slots` | — | `{"ok", "enabled", "active_slot", "connected", "pairing", "pairing_remaining_s", "state", "error", "adv_mode", "last_connected_ms", "last_disconnect_reason", "connect_count", "slots": [{"slot", "name", "paired", "active", "addr"}]}`; `addr` is the slot's own BLE address, never the host's |
| `POST /ble/pair` | `{"slot": 0..15, "name"?: str, "timeout_s": 1..300 = 60}` | Starts pairing on the slot (see [BLE host slots](#ble-host-slots)); returns the slot, `timeout_s`, and `advertising_as` |
| `POST /ble/select` | `{"slot": 0..15}` or `{"name": str}` | Switches to a paired slot; 404 for an unknown name, 409 if unpaired |
| `POST /ble/disconnect` | `{}` | Drops the BLE link and stops advertising |
| `POST /ble/forget` | `{"slot": 0..15}` or `{"name": str}` | Deletes the slot's bond and name |
| `POST /reboot/bootsel` | `{}` | Reboots into the RP2350 USB bootloader after 200 ms |
| `POST /reboot` | `{}` | Watchdog reboot after 200 ms |
| `GET /ota/status` | — | A/B partition discovery, trial status, expected image size and SHA-256, received and written bytes, and transfer state |
| `POST /ota/begin` | `{"size": N, "sha256": "<64 hex characters>"}` | Start staging an image of 256 bytes or more in the inactive slot |
| `POST /ota/chunk` | `{"offset": N, "data": "<base64>"}` | Stage 1–4096 bytes at the current received offset. Retry 409 `ota write busy` |
| `POST /ota/commit` | `{}` | Acknowledge a verified upload and schedule the flash-update boot. Retry 409 `ota write busy` while the final write is pending |
| `POST /ota/abort` | `{}` | Clear the upload before commit |

Button mask: `1` left, `2` right, `4` middle, `8` back, `16` forward. The
modifier byte uses the standard boot-keyboard bits (`0x01` LCtrl, `0x02`
LShift, `0x04` LAlt, `0x08` LGUI, `0x10`–`0x80` right-hand modifiers).

The touch and gamepad endpoints run the same validation as their batch ops
(errors without the `steps[N]: ` prefix) and reply `{"ok", "events",
"transport", ...}` with the resulting state: `down`, `x`, `y` for touch, and
`buttons`, `hat`, `lx`, `ly`, `rx`, `ry` for the gamepad.

## LED patterns

By default (`led auto`), the onboard green LED shows status:

| Pattern | Meaning |
| --- | --- |
| Rapid double-blink, once per second | BLE pairing mode (takes precedence over the others) |
| Fast blink (150 ms) | Searching for or connecting to a configured Wi-Fi network |
| Slow blink (900 ms) | Wi-Fi connected; neither a USB host nor a BLE host is connected |
| Solid on, 40 ms dip on input | Wi-Fi connected and a USB host or a verified BLE host connected — ready |
| Off | BOOTSEL mode, unpowered, `led off` stealth mode, or firmware not running |

With firmware 0.8.0+, `hid led off` keeps the LED always off (stealth mode,
useful on a wall charger), `hid led on` keeps it solid on, and `hid led auto`
restores the patterns above. The preference is stored in the slot flash sector
and survives reboots and wireless OTA updates.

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
- **Keyboard layout.** See [keyboard layout and text entry](#keyboard-layout-and-text-entry).
- **TVs and media devices.** Consumer Control (volume, play/pause, Home/Back,
  menu navigation) is the most widely supported input. Pointer support
  varies by device.
- **BLE pairing on TVs and phones.** Start `ble pair`, then open the host's
  Bluetooth settings and choose `Pico-HID-<slot>`: Android TV / Google TV
  (Settings → Remotes & Accessories → Pair), LG webOS and Samsung Tizen
  (Bluetooth device list), Apple TV (Settings → Remotes and Devices →
  Bluetooth), iPhone/iPad (Settings → Bluetooth), macOS (System Settings →
  Bluetooth). Confirm the prompt; no PIN is needed. If a host still lists an
  old `Pico-HID-<slot>` after `ble pair` or `ble forget`, remove it on the
  host before pairing again.
- **BLE input support.** Keyboard and consumer keys work on most TVs, phones,
  and computers. The BLE mouse works on Android/Google TV, webOS, Tizen,
  Android, macOS, Windows, Linux, iPadOS, and iPhone with AssistiveTouch on;
  Apple TV ignores pointers. There is no absolute pointer over BLE.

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
- With a relay, the relay client token grants the same power from anywhere
  the relay is reachable, and whoever operates the relay can inject input.
  Requests forwarded by the relay skip the dongle's own token check. Keep
  device and client tokens separate (`init-secrets.py` does), and rotate them
  with `--rotate-relay-tokens` if one leaks. The device token is compiled
  into the UF2.
- BLE "Just Works" pairing has no protection against an active
  man-in-the-middle during the pairing window. Any device in radio range can
  pair while `ble pair` is running, so start it only when the intended host
  is ready and keep the timeout short. Outside that window, new pairings are
  refused and only the selected slot's bonded host is accepted. Anyone
  holding the API token can start pairing.
- The relay connection is authenticated by TLS against pinned roots and the
  relay host name. Validity dates are not checked (no trusted clock), so an
  expired certificate for the right name and chain is accepted.

## Tests

```sh
python3 -m unittest discover -s providers/usb-hid/tests -v
providers/usb-hid/scripts/build-and-flash.py --dummy-build --clean
(cd providers/usb-hid/relay && npm ci && npm test)
```

`FirmwareBleConfigTests` compiles the BLE report map from `ble_hid.c` (via
`tests/hid_desc_util.py`) and checks the report sizes, the GATT report
references and encryption flags, and the slot-sector placement. `test_cli_wiring.py` runs `bin/machine-control hid`
against a temporary registry and a loopback server to check `--help`,
`list`, `--target` to `--dongle` forwarding, and the `usb`, `batch`,
`keepawake`, `touch`, `gamepad`, and `ota` commands. `bin/check` runs the unit tests. `test_relay_client_host.py` compiles
`firmware/relay_client.c` with the host C compiler, stub lwIP/Pico headers,
and the SDK's Mbed TLS SHA-1/base64 sources; it is skipped when no compiler
or Pico SDK is found. `test_firmware_main_host.py` compiles the real
`firmware/main.c` and `ota.c` against `tests/firmware_host/main_stubs/` (only a host C
compiler is needed) and drives `dispatch_api_request()` and the main-loop
tasks with a fake clock and fake USB/BLE hosts: batch validation and
atomicity, OTA staging and trial confirmation, queue capacity, wait timing, per-step transports, USB detach and
re-attach, keep-awake timing, consumer names, the `/status` fields, touch
taps and swipe interpolation, gamepad state and presses, transport pinning
and release of held touch/gamepad state, and the touchscreen and gamepad
descriptors (USB descriptors, the BLE report map with Report IDs 1..3
byte-identical to v0.5.0, and the USB interface layout). The
firmware compile check requires the toolchain above and is not part of
`bin/check`.
