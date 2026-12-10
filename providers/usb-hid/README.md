# Wireless USB HID Dongle Provider

Status: **Current** — firmware v0.1.0 (keyboard, relative and absolute mouse,
Wi-Fi, mDNS, Bearer-authenticated HTTP) was live-tested on macOS and an
iPhone. **Proposal** — v0.2.0 adds a USB Consumer Control interface,
`POST /consumer/key`, and `hidctl consumer`/`drag`/`list`; it compiles and
its client is unit-tested, but it has no live evidence yet. **Proposal** —
v0.3.0 adds an outbound `wss://` relay client in the firmware and
`hidctl --via auto|lan|relay` plus `hidctl devices`. The firmware compiles and
links for `pico2_w`; the relay client's WebSocket upgrade, framing, request
handling, and reconnect logic are tested on the host against stub lwIP
(`tests/test_relay_client_host.py`). On the host, Mbed TLS built with the
firmware's `mbedtls_config.h` and pinned roots completed a TLS 1.2 handshake
with a live Let's Encrypt relay endpoint (4-certificate ECDSA chain: leaf,
YE1, Root YE, and ISRG Root X2 cross-signed by X1); X1 alone and X2 alone
each verified it, and an unrelated root and a wrong host name were rejected.
It has not yet run against a live relay on hardware. **Proposal** — v0.4.0
adds a BLE HID-over-GATT output (keyboard, relative mouse, consumer control)
with six named, flash-persisted host slots, remote slot switching
(`/ble/*`, `hidctl ble ...`), and per-command `transport` selection
(`auto`/`usb`/`ble`). It compiles and links with Wi-Fi, Mbed TLS, TinyUSB,
and BTstack together, and the client and static firmware checks are
unit-tested; it has not run on hardware or paired with a real host yet.

This is an **outer route**. A Raspberry Pi Pico 2 W plugs into the target's USB
port as an ordinary keyboard, mouse, and consumer-control device. It joins
2.4 GHz Wi-Fi and accepts authenticated HTTP/JSON commands from a controller.
The target needs no software, network, or prior configuration. This suits
initial bootstrap and recovery: BIOS/UEFI setup, OS installers, macOS Setup
Assistant, Windows OOBE, and locked-down or freshly reset devices.

The same dongle can also act as a Bluetooth LE keyboard, mouse, and remote
for up to six paired hosts (TVs, phones, tablets, computers) and switch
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
USB device: 4 HID interfaces, nothing else    BLE HOGP peripheral (BTstack on the CYW43439)
   itf 0  Boot Keyboard     EP 0x81              Report ID 1  Keyboard (+ LED output)
   itf 1  Boot Rel. Mouse   EP 0x82              Report ID 2  Relative mouse (buttons, dx, dy, wheel, pan)
   itf 2  Absolute Mouse    EP 0x83              Report ID 3  Consumer Control (16-bit usage)
   itf 3  Consumer Control  EP 0x84              + GAP, GATT, Battery (100 %), Device Information
   ▼                                             6 host slots, one Random Static address each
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
  same async context as lwIP. Each of six slots advertises from its own
  deterministic Random Static address, so a host bonded to another slot
  never sees an address it knows and cannot take the link. See
  [BLE host slots](#ble-host-slots).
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
| `firmware/ble_hid.c`, `ble_hid.h` | BLE HOGP peripheral, six flash-persisted host slots, pairing/selection policy |
| `firmware/ble_hid.gatt` | GATT profile (GAP, GATT, Battery, Device Information, HID); compiled to `ble_hid_db.h` |
| `firmware/btstack_config.h` | BTstack configuration (LE peripheral, Secure Connections, CYW43 flow control) |
| `firmware/tusb_config.h`, `lwipopts.h`, `CMakeLists.txt` | Build configuration |
| `scripts/init-secrets.py` | Creates/updates the local secrets file (mode `0600`) |
| `scripts/build-and-flash.py` | Generates the build-local config header, builds, flashes |
| `scripts/hidctl.py`, `bin/hidctl` | Stdlib-only CLI client |
| `tests/test_hidctl.py` | Client and build-script unit tests (loopback servers only, no real secrets) |
| `tests/test_relay_client_host.py`, `tests/firmware_host/` | Host build of `relay_client.c` against stub lwIP, driven through ctypes |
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
compiled into the UF2, so treat a built UF2 as secret.

Flashing first tries `picotool load -f`. That works when the board is already
in BOOTSEL mode; the HID firmware has no picotool reset interface. If it
fails, the script sends `POST /reboot/bootsel` over Wi-Fi to the running
firmware and retries. If that LAN request fails and `relay_url` is
configured, it sends the same request through the relay. As a last resort,
hold BOOTSEL while plugging the board in.

`--dummy-build` uses placeholder values that include a relay URL, so the
compile check builds and links the TLS and WebSocket code. The build prints
the ELF's `text`/`data`/`bss` with `arm-none-eabi-size`. The v0.4.0 dummy
build (relay, TLS, TinyUSB, and BTstack all linked) reports `text` 655,464
and `bss` 93,496 bytes; the image is 651,372 bytes of flash (UF2 1,303,552
bytes) and statically allocated RAM ends 99 KB into the 520 KB SRAM. The
v0.3.0 build was about 537 KB of `text`; BTstack and the CYW43439 Bluetooth
firmware add about 118 KB. The 220 KB CYW43439 Wi-Fi firmware blob is part
of `text`. A TLS connection also
allocates from the heap: 16 KB receive and 4 KB send record buffers plus the
handshake working set (an estimate of 25-40 KB in total; not yet measured on
hardware).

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
the device authenticated the relay by its certificate. A relay request over
2048 bytes gets `413`; the dongle's own handlers limit `type` text to 239
characters anyway. `/status` reports `relay_configured`, `relay_connected`,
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
Report ID 3 consumer control (one 16-bit usage, 0x000..0x3FF). It also
serves GAP (appearance: keyboard), GATT (database hash), a Battery Service
fixed at 100 %, and Device Information with the same VID/PID as USB in the
PnP ID. Absolute pointing is USB-only.

Pairing uses LE Secure Connections with bonding and the `NoInputNoOutput`
I/O capability ("Just Works"): the host shows a pair/connect prompt, and no
PIN is typed. Report characteristics require an encrypted link with a
16-byte key.

**Slots.** There are six slots, `0`..`5`. Each slot stores a name (1-31 of
`A-Z a-z 0-9 space . _ -`, not all digits), whether it is paired, and the
bonded host's identity address. Each slot advertises as
`Pico-HID-<slot>` from its own Random Static address, derived from the
RP2350 unique board ID and the slot index (top two bits `11`), so the
addresses are stable across reboots and reflashing. Bonding keys live in
BTstack's LE Device DB; the slot table maps each bond to its slot.

| Operation | Behavior |
| --- | --- |
| `pair <slot> [--name N] [--timeout-s 60]` | Drops any BLE link, deletes the slot's previous bond, makes it the active slot, and advertises discoverably for 1-300 s. The first host to complete pairing is bound to the slot; pairing then ends. On timeout the dongle stops advertising (the slot is unpaired). |
| `select <slot\|name>` | Requires a paired slot (`409 slot not paired` otherwise). Drops the current link, switches to the slot's address, and advertises for reconnection; only that slot's bonded host can complete a connection. Persists the active slot. Selecting the slot that is already connected does nothing. |
| `disconnect` | Drops the link and stops advertising until the next `select` or `pair`. After a reboot the active slot advertises again. |
| `forget <slot\|name>` | Deletes the slot's bond and clears its name. If it is the active slot, the link drops and advertising stops. |

Outside pairing mode, the dongle rejects new pairing requests and
disconnects any connection that does not encrypt with the active slot's
bond within 10 s. After a host disconnects (for example a TV going to
standby), the dongle keeps advertising on the same slot so the host can
reconnect. A bond made outside pairing mode is deleted. While pairing mode
is active the LED shows a rapid double-blink once per second (see
[LED patterns](#led-patterns)).

BTstack keeps one bond per host identity. Pairing a host that is already
bound to another slot moves it: the other slot is marked unpaired.

**Flash layout** (pico2_w, 4 MiB):

| Range | Use |
| --- | --- |
| `0x000000`.. | Firmware image (about 640 KB in v0.4.0) |
| `0x3FC000`-`0x3FCFFF` | BLE slot table: one 4 KB sector, `PICO_FLASH_BANK_STORAGE_OFFSET - FLASH_SECTOR_SIZE` |
| `0x3FD000`-`0x3FEFFF` | BTstack TLV flash bank (bonds), the SDK default `PICO_FLASH_BANK_STORAGE_OFFSET` |
| `0x3FF000`-`0x3FFFFF` | Left free by the SDK for RP2350 erratum E10 |

The slot table is one 256-byte record with a magic number, version, length,
and CRC-32; a record that fails any check loads as six empty slots.
Compile-time asserts keep the sector below the TLV bank, and at boot the
firmware refuses to write it if the image would reach it. Writes are
deferred to the main loop and run through `flash_safe_execute()`, never
from the BTstack or lwIP context, and are skipped when nothing changed.

`/status` reports `ble_enabled`, `ble_connected` (connected, encrypted, and
verified as the slot's host), `ble_slot`, `ble_pairing`, and `ble_state`
(`off`, `idle`, `advertising`, `pairing`, `connected`, `ready`).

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
  `auto` tries the LAN with a 2.5 s connect timeout (name resolution
  included). It falls back to `<relay_url>/d/<device_id>/<path>` with the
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
  `abs`, and `drag` send it as `"transport"`; otherwise the firmware uses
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

bin/hidctl ble slots                              # six slots, active slot, link and pairing state
bin/hidctl ble pair 0 --name office-tv            # advertise "Pico-HID-0" for 60 s; accept on the TV
bin/hidctl ble pair 1 --name iphone-se --timeout-s 120
bin/hidctl ble select office-tv                   # or a slot number; works through the relay too
bin/hidctl --transport ble consumer home          # force BLE even while USB is mounted
bin/hidctl ble disconnect                         # drop the link and stop advertising
bin/hidctl ble forget 1                           # delete the bond and the name
```

Consumer names: `vol_up` 0x00E9, `vol_down` 0x00EA, `mute` 0x00E2,
`play_pause` 0x00CD, `next` 0x00B5, `prev` 0x00B6, `home` 0x0223 (AC Home),
`back` 0x0224 (AC Back), `power` 0x0030, `menu` 0x0040, `menu_pick` 0x0041,
`menu_up` 0x0042, `menu_down` 0x0043, `menu_left` 0x0044, `menu_right`
0x0045. Any usage from 0x0001 to 0x03FF can be given as hex.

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
```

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
  dongle is unreachable or no token is configured. With firmware 0.3.0 it
  also carries `relay_configured`, `relay_connected`, `relay_state`, and
  `relay_error`; with 0.4.0, `ble_enabled`, `ble_connected`, `ble_slot`,
  `ble_pairing`, and `ble_state`. `checks.health.route` says whether `lan` or `relay`
  answered.
- `checks.relay`: `{"ok": true, "relay_configured": false}` without a
  relay. Otherwise `relay_configured`, `relay_url`, `device_id`,
  `client_token_configured`, `relay_health` (unauthenticated `GET /health`
  on the relay), and `device_connected` (from the authenticated
  `GET /devices`). It passes only when the relay answers and lists this
  device as connected.

`ok` is true only when every check passes. `ready` is true when the
authenticated status works and at least one output is connected;
`transports` lists them (`["usb"]`, `["ble"]`, or both) and `ble_slot` is
the active BLE slot. If the dongle cannot be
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
...`, `slot not paired`, `name already used by another slot`), 413 (request
over 2 KiB), 429 (queue full), or 503 (`ble unavailable`).

Input endpoints accept an optional `"transport": "auto" | "usb" | "ble"`.
`auto` (the default) uses USB when it is mounted, otherwise the BLE host on
the active slot. The choice is made when the request is accepted, and the
response names it (`"transport": "usb"`). If the chosen route has no
connected host, the request fails with 409 instead of being queued (0.3.0
accepted and silently dropped input while USB was unmounted).
`/kbd/release` with `auto` releases on every connected transport and never
fails for lack of one. `/mouse/abs` and `/mouse/click` with `x`/`y` are
USB-only: `"transport": "ble"` gets 400 `absolute mouse requires usb
transport`.
A `200` response means the event was **queued**, not that the target acted on
it. Check the effect with a separate observation route.

| Method & path | Body | Effect |
| --- | --- | --- |
| `GET /health` | — | `{"ok", "hostname", "version", "usb_mounted"}`; no auth |
| `GET /status` | — | adds `uid`, `mac`, `ssid`, `ip`, `rssi`, `usb_suspended`, `kbd_leds`, `queue_depth`, `events_sent`, `uptime_ms`, `relay_configured`, `relay_connected`, `relay_state`, `relay_error`, `ble_enabled`, `ble_connected`, `ble_slot`, `ble_pairing`, `ble_state` |
| `POST /kbd/type` | `{"text": str ≤239, "delay_ms": 4..200 = 12}` | US-ASCII press/release per character; returns `chars`; non-ASCII skipped |
| `POST /kbd/key` | `{"modifiers": u8, "keys": [≤6 usages], "action": "tap"\|"down"\|"up", "hold_ms": 4..2000 = 20}` | Boot keyboard report |
| `POST /kbd/release` | `{"transport"?}` | Clears the queue; sends keyboard, mouse-button, and consumer (`0x0000`) releases; returns `usb`/`ble` booleans for where they went |
| `POST /consumer/key` | `{"usage": 1..0x3FF, "hold_ms": 4..2000 = 40}` | Consumer usage press, hold, release (`0x0000`); returns `usage` |
| `POST /mouse/move` | `{"dx", "dy", "wheel", "pan", "buttons"?}` | Relative; large deltas split into ±127 steps (≤64); returns `steps` |
| `POST /mouse/abs` | `{"x": 0..32767, "y": 0..32767, "buttons"?, "wheel"?, "pan"?}` | Absolute pointer; `buttons` updates held-button state |
| `POST /mouse/click` | `{"button": mask = 1, "count": 1..3, "x"?, "y"?}` | Click; with x and y, moves the absolute pointer first |
| `POST /mouse/scroll` | `{"wheel": ±127, "pan": ±127}` | Relative wheel/pan |
| `GET /ble/slots` | — | `{"ok", "enabled", "active_slot", "connected", "pairing", "pairing_remaining_s", "state", "error", "slots": [{"slot", "name", "paired", "active", "addr"}]}`; `addr` is the slot's own BLE address, never the host's |
| `POST /ble/pair` | `{"slot": 0..5, "name"?: str, "timeout_s": 1..300 = 60}` | Starts pairing on the slot (see [BLE host slots](#ble-host-slots)); returns the slot, `timeout_s`, and `advertising_as` |
| `POST /ble/select` | `{"slot": 0..5}` or `{"name": str}` | Switches to a paired slot; 404 for an unknown name, 409 if unpaired |
| `POST /ble/disconnect` | `{}` | Drops the BLE link and stops advertising |
| `POST /ble/forget` | `{"slot": 0..5}` or `{"name": str}` | Deletes the slot's bond and name |
| `POST /reboot/bootsel` | `{}` | Reboots into the RP2350 USB bootloader after 200 ms |
| `POST /reboot` | `{}` | Watchdog reboot after 200 ms |

Button mask: `1` left, `2` right, `4` middle, `8` back, `16` forward. The
modifier byte uses the standard boot-keyboard bits (`0x01` LCtrl, `0x02`
LShift, `0x04` LAlt, `0x08` LGUI, `0x10`–`0x80` right-hand modifiers).

## LED patterns

| Pattern | Meaning |
| --- | --- |
| Rapid double-blink, once per second | BLE pairing mode (takes precedence over the others) |
| Fast blink (150 ms) | Searching for or connecting to a configured Wi-Fi network |
| Slow blink (900 ms) | Wi-Fi connected; neither a USB host nor a BLE host is connected |
| Solid on, 40 ms dip on input | Wi-Fi connected and a USB host or a verified BLE host connected — ready |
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

`FirmwareBleConfigTests` parses the BLE report map in `ble_hid.c` and checks
the report sizes, the GATT report references and encryption flags, and the
slot-sector placement. `test_cli_wiring.py` runs `bin/machine-control hid`
against a temporary registry and a loopback server to check `--help`,
`list`, and `--target` to `--dongle` forwarding. `bin/check` runs the unit tests. `test_relay_client_host.py` compiles
`firmware/relay_client.c` with the host C compiler, stub lwIP/Pico headers,
and the SDK's Mbed TLS SHA-1/base64 sources; it is skipped when no compiler
or Pico SDK is found. The firmware compile check requires the toolchain
above and is not part of `bin/check`.
