# Pico Hands — Roadmap & Feature Notes

**Pico Hands** is `machine-control`'s Raspberry Pi Pico 2 W wireless USB + multi-device
BLE HID provider (`providers/usb-hid/`). It gives agents physical-layer input ("hands")
over LAN or an outbound `wss://` relay on devices that cannot accept software input yet
(BIOS/UEFI, OS installers, macOS Setup Assistant, locked devices, Android TV, iOS).

This note records the post-v0.4.0 feature backlog and milestone plan. Status
labels: *Implemented* means the code, host tests, and a clean `pico2_w`
build exist; live hardware verification is tracked separately.

## Feature Inventory

| # | Feature | Target Milestone | Status | Notes |
| --- | --- | --- | --- | --- |
| 1 | **Directed BLE reconnect advertising (`ADV_DIRECT_IND`)** | M6 (v0.5.0) | Verified (v0.5.0) | Low-duty-cycle `ADV_DIRECT_IND` (`0x04`) burst to the slot's bonded peer on `ble select` / reconnect before falling back to `ADV_IND` (avoids BTstack's high-duty `0x3C`/`role=0` phantom-connection bug). |
| 2 | **Software USB detach (`hid usb off\|on`)** | M6 (v0.5.0) | Verified (v0.5.0) | Toggle TinyUSB `tud_disconnect()` / `tud_connect()` so Pico Hands can draw USB power without exposing a USB HID device while targeting BLE hosts (or simulate hot-unplug). |
| 3 | **True HID touchscreen / digitizer (USB + BLE)** | M7 (v0.6.0) | Verified (v0.6.0) | Single-touch HID Digitizer (`0..32767` tip-switch + X/Y) for real taps, drags, and swipes on Android, Windows, ChromeOS, and iOS/iPadOS without cursor acceleration or AssistiveTouch. |
| 4 | **Atomic batch / macro sequences (`POST /batch`, `hid batch`)** | M6 (v0.5.0) | Verified (v0.5.0) | Execute multi-step key/mouse/consumer/wait sequences in one HTTP/relay call with deterministic firmware timing. |
| 5 | **Wi-Fi / relay OTA firmware updates (RP2350 A/B partitions)** | M8 (v0.7.0) | Verified (v0.7.0) | RP2350 A/B flash partitions with trial boot, active-SSID trial-boot hint, and automatic 16.7 s ROM watchdog rollback, preserving BLE slot storage (`0x3FC000`) and the BTstack TLV bank (`0x3FD000`). |
| 6 | **Expanded consumer/remote keys + HID gamepad** | M6 (keys) + M7 (gamepad) | Verified (v0.5.0 keys; v0.6.0 gamepad) | Full Consumer Control usages (`power`, `sleep`, `search`, `captions`, `play_pause`, `next`, `prev`, `stop`, `menu`, `mute`, brightness) plus a standard HID Gamepad report (D-pad, 16 buttons, dual analog sticks). |
| 7 | **GPIO hardware add-ons (IR blaster, optocoupler power/reset)** | Deferred (future) | Deferred | Not scheduled for the software-only Pico Hands milestones; kept as a future hardware extension when external GPIO wiring (IR LED / optocouplers) is desired. |
| 8 | **BLE/USB resilience, keep-awake, health telemetry, & Pico Hands branding** | M6 (v0.5.0) | Verified (v0.5.0) | Optional subtle keep-awake jiggler (`hid keepawake`), richer BLE diagnostics in `/status` + `hid doctor` (`ble_adv_mode`, `ble_last_connected_ms`, `ble_last_disconnect_reason`, `ble_connect_count`), and consistent **Pico Hands** naming across docs and CLI help. |
| 9 | **16 BLE host slots (v1→v2 migration), LED mode API/CLI, & pairing stale-connection drop** | M9 (v0.8.0) | Verified (v0.8.0) | Expand BLE slots from 6 to 16 (`0..15`) with automatic v1→v2 flash migration preserving slots `0..5` and bonds, flash-persisted onboard LED mode (`GET`/`POST /led`, `hid led [auto\|off\|on]`), and 8 s timeout dropping stale unpaired BLE connections during pairing mode so `ADV_PAIRING` resumes cleanly. |
| 10 | **Per-slot BLE HID profiles (`standard`, `desktop`, `full`), CCCD telemetry, & macOS fresh-pair timing fix** | M10 (v0.9.0 / v0.9.1 / v0.9.2) | Verified (v0.9.1 / v0.9.2) | Bisected fresh-pair iOS BLE HID rejection to `Usage (Game Pad)` (`0x01/0x05`) in the same `0x1812` service. Added per-slot flash-persisted `standard` (default for fresh pairings, iOS-safe: kbd + mouse + consumer + touch, 249 B) vs `full` (adds Gamepad, 317 B; automatically preserved for pre-0.9.0 bonds on OTA via inverted `slot_standard_mask`) Report Map switching on the single `ble_hid.gatt` DB (constant `GATT_DATABASE_HASH`, zero BTstack CCC wipes), `ble pair --profile`, `ble profile` (with `re_pair_required`, `409` mid-pairing), `409` BLE gamepad gating on `standard` slots, and `ble_cccd_mask` / `ble_last_send_status` telemetry in `/status` + `hid doctor`. `v0.9.1` defers peripheral-initiated `sm_request_pairing()` by 500 ms in pairing mode and defers the post-pairing flash sector write by 2000 ms (flushing immediately on disconnect) so macOS `BluetoothSettings` discovers `_HID_SERVICE_` (`0x1812`) before closing its temporary pairing `CBConnection`. `v0.9.2` adds opt-in `desktop` profile (161 B kbd + relative mouse + consumer prefix, omitting touch and gamepad so ChromeOS Linux 5.4 binds `hid-generic` instead of `hid-multitouch` and exposes `REL_X`/`REL_Y`), persisted via a backward-readable 20-byte `HBLX` extension trailer in the existing 768 B v2 page padding, with `409` BLE touch + gamepad gating across single and atomic `/batch` requests (USB unchanged). Hardware-verified through `v0.9.1` on iOS, macOS 27.2.1, Android 17, and Android TV 14, and on Lenovo ChromeOS R150 with `v0.9.2`. |
| 11 | **LAN Wake-on-LAN (`POST /wol`, `hid wol <mac>`)** | Deferred (future) | Deferred (awaiting test target) | Software-only (zero extra hardware): send a standard UDP magic packet (`0xFF×6 + MAC×16` on UDP port 9 via lwIP) directly from Pico Hands to wake a sleeping LAN host before BLE/USB control. Deferred until a good WOL-capable test device is available for end-to-end verification. |
| 12 | **Closed-loop visual control recipes & unattended device bootstrapping** | Deferred (future) | Deferred (TODO) | High-level `machine-control` recipes pairing Pico Hands (USB or BLE HID) with visual feedback (webcam pointed at screen, USB-HDMI capture card, VNC/Screen Sharing, remote screen capture, or XCTest) for end-to-end unattended OS/device bootstrapping from bare boot / installer / recovery through first login and remote-access setup. |

## Milestone Plan

### M6 (v0.5.0) — Directed BLE, USB Detach, Batch Sequences, Remote Keys, Resilience & Naming

Status: **Hardware-verified (v0.5.0)** — 244 provider tests, 366 client tests,
19 relay tests, warning-free `pico2_w` build, bounded Codex Sol 6.2 review
(`APPROVE`), and live hardware verification on `pico-hid-1` (software USB
detach/reattach with zero macOS Keyboard Setup Assistant popup, LAN + relay
atomic batch, keep-awake, enriched `hid doctor`, and 3-way BLE switching across
macOS, iOS, and Sony BRAVIA TV). The BLE slot table layout and CRC at `0x3FC000`
are unchanged, so paired slots survived flashing intact. Notes from implementation
and live bring-up:

- Directed advertising uses low-duty-cycle `ADV_DIRECT_IND` (`0x04`) with a
  timer fallback rather than high-duty `0x01`, because CYW43439's `0x3C`
  high-duty timeout reports `role=0` and causes Pico SDK's BTstack (built
  without `ENABLE_LE_CENTRAL`) to leak a phantom `hci_connection_t` that
  exhausts `MAX_NR_HCI_CONNECTIONS 1`. Identity address types `2`/`3` map to
  wire `0`/`1`, and fallback is deferred out of the HCI event callback via a
  0 ms BTstack timer.
- `POST /usb/enable` is applied from the main loop: release reports, then
  `tud_disconnect()`. `usb_mounted` is gated on a fresh `tud_mount_cb()`
  after re-attach because TinyUSB keeps its configured state until the next
  bus reset.
- Batch, USB detach, and keep-awake state is RAM only; every boot starts with
  USB attached and keep-awake off.
- The BLE Device Information PnP version is now `0x0500`; USB `bcdDevice`
  stays `0x0100` so hosts do not see a changed USB device identity.

- Firmware:
  - Directed `ADV_DIRECT_IND` reconnect burst (~1.28 s) on `ble select` / reconnect with automatic `ADV_IND` fallback; expose `ble_adv_mode`, `ble_last_connected_ms`, `ble_last_disconnect_reason`, `ble_connect_count`.
  - `POST /usb/enable` (`{"enabled": true|false}`) calling `tud_connect()` / `tud_disconnect()`, clearing queued USB events on detach, reporting `usb_enabled` in `/status`.
  - `POST /batch` executing an ordered list of HID steps (`key`, `type`, `mouse_move`, `mouse_click`, `mouse_abs`, `mouse_scroll`, `consumer`, `wait`) into the event queue in one request.
  - Expanded Consumer Control key map (`power`, `sleep`, `search`, `captions`, `play_pause`, `next`, `prev`, `stop`, `menu`, `home`, `back`, `mute`, `vol_up`, `vol_down`, `brightness_up`, `brightness_down`).
  - `POST /keepawake` (`{"enabled": true|false, "interval_s": 60}`) for subtle ±1 px keep-awake nudges (reported in `/status`).
- CLI & docs: `hid usb on|off`, `hid batch`, `hid keepawake on|off`, expanded `hid consumer`, enriched `hid doctor`, and **Pico Hands** naming across `README.md`, `SKILL.md`, and CLI descriptions.
- Verification: unit/host tests, clean `pico2_w` build, bounded review, live flash + hardware verification on USB + BLE (macOS, iOS, Sony BRAVIA TV).

### M7 (v0.6.0) — HID Touchscreen Digitizer (USB + BLE) & HID Gamepad

Status: **Hardware-verified (v0.6.0)** — 322 provider tests, 366 client tests,
19 relay tests, warning-free `pico2_w` build (`-Wall -Wextra` clean), bounded
Codex Sol 6.2 review (`APPROVE`), and live hardware verification on `pico-hid-1`
(all 6 USB HID interfaces enumerated in macOS `ioreg` including Touchscreen
`0x0D/0x04` and Gamepad `0x01/0x05` with zero Keyboard Setup Assistant popups,
live gamepad/touch/batch reports over LAN and relay, and existing BLE bonds
reconnecting across macOS and iOS). Implementation notes:

- USB: touchscreen on interface 4 (EP `0x85`, 7-byte input on Report ID 1,
  1-byte Contact Count Maximum feature = 1 on Report ID 2 via `GET_REPORT`,
  per-axis physical extent 0..3000 in 0.1 mm for Windows' touchscreen
  profile) and gamepad on interface 5
  (EP `0x86`, 7-byte input); `CFG_TUD_HID` 6. Interfaces 0..3, their
  descriptors, and `bcdDevice` `0x0100` are unchanged. USB descriptors are
  90 (touch) and 66 (gamepad) bytes.
- BLE: Report IDs 4 (touch input + feature) and 5 (gamepad input) are
  appended to the report map (161 → 317 bytes; IDs 1..3 byte-identical) and
  as GATT characteristics after the HID Control Point, so earlier handles do
  not move. The database hash changes; a host bonded under v0.5.0 may need a
  re-pair to see the new reports. PnP version `0x0600`.
- Commanded touch/gamepad state is bound to the transport and link epoch
  that received it: `auto` follows a held contact or non-neutral gamepad,
  the other transport gets 409, and a USB detach, BLE disconnect, or slot
  change ends it. `/kbd/release` and USB detach send a lift at the last
  position the host saw and a neutral gamepad report. Keep-awake skips
  nudges while a contact is down.
- The slot table at `0x3FC000` (layout, CRC) is unchanged.
- Queued BLE input is stamped with the verified-connection epoch and
  re-checked under the async-context lock before sending; `/kbd/release`
  invalidates already-popped input per transport; a quick `usb off`/`on`
  completes the detach cycle first; request objects reject duplicate
  (decoded) and unknown fields; `hidctl batch` refuses batches over the 511
  usable queue slots.
- Cross-OS live verification findings (tested on `v0.8.0` over BLE):
  - **Android 17 (Pixel 9, fresh `v0.7.0`/`v0.8.0` pairing):** Full acceptance — `InputReader` registers `KEYBOARD | ALPHAKEY | TOUCH | CURSOR | DPAD | GAMEPAD | JOYSTICK | EXTERNAL`; `touch tap`/`swipe` and `gamepad press`/`state`/`release` all deliver exact kernel events (`BTN_TOUCH`, `BTN_TOOL_FINGER`, `ABS_X/Y`, `BTN_GAMEPAD`, `ABS_HAT0Y`).
  - **macOS (`v0.9.1` fresh pairing verified):** Fresh macOS 27.2.1 pairing caught a timing race where immediate `sm_request_pairing()` at LE connect + immediate ~50 ms flash sector erase after `SM_EVENT_PAIRING_COMPLETE` prevented macOS `bluetoothd` from finishing `0x1812` primary service discovery before `BluetoothSettings` invalidated its temporary pairing `CBConnection` (~25 ms post-SMP). Deferring pairing-mode `sm_request_pairing()` by 500 ms and post-pairing flash writes by 2000 ms (flushing immediately on disconnect) resolved it cleanly: first-click pairing attaches `IOHIDDevice` (`ble_cccd_mask: 62`, zero Keyboard Setup Assistant popup), delivers live keyboard input, and auto-reconnects across slot switches.
  - **iOS (iPhone SE, fixed in `v0.9.0`):** Fresh `v0.8.0` pairing (317-byte combined Report Map) caused iOS to suppress Hardware Keyboard attachment; 2x2 hardware bisect isolated the trigger to `Usage (Game Pad)` (`0x01/0x05`, Report ID 5) in the same `0x1812` service (Keyboard + Mouse + Consumer + Touchscreen at 249 bytes attaches cleanly). Fixed in `v0.9.0` via per-slot BLE profiles (`standard` default for fresh pairings, `full` opt-in and preserved across OTA for pre-0.9.0 bonds); live-verified fresh iOS pairing (Safari typing + `cmd+h` Home + `409` BLE gamepad gating) alongside Android 17 OTA-preserved `full` touch + gamepad.
  - **ChromeOS (Linux 5.4, verified in `v0.9.2`):** Live 249-byte `standard` BLE HID map bound `hid-multitouch` and exposed no `REL_X`/`REL_Y`; temporary UHID A/B with exact VID/PID proved the existing 161-byte keyboard + relative mouse + consumer prefix (omitting touch) binds `hid-generic` and exposes both axes. Added opt-in per-slot `desktop` profile (`161 B`) in `v0.9.2` via a backward-readable `HBLX` trailer in the existing 768 B v2 flash padding (preserving `0.9.1` rollback readability) with `409` BLE touch + gamepad gating across single and atomic `/batch` requests. A live relay OTA from `v0.9.1` preserved all six existing bonds. Re-pairing with `desktop` exposed a 161-byte map via `hid-generic` and delivered exact `REL_X`/`REL_Y` deltas. Cam Link showed the Pico mouse opening Launcher and Pico keyboard input launching and using Calculator. The Chromebook reconnected to the same profile after a Pico reboot.
  - **Open:** Windows touchscreen/gamepad acceptance on hardware.

- Firmware:
  - HID Touchscreen / Digitizer (`0..32767` single-touch contact, tip-switch, in-range, contact count) on USB and BLE, with `POST /touch/tap`, `/touch/down`, `/touch/move`, `/touch/up`, `/touch/swipe` (interpolated steps) and batch support.
  - Standard HID Gamepad (D-pad hat, 16 buttons, 2 analog sticks) on USB and BLE, with `POST /gamepad/state`, `/gamepad/press`, `/gamepad/release` and batch support.
  - Preserve Boot Keyboard / Boot Mouse interfaces untouched so BIOS/UEFI and macOS ANSI recognition stay clean (zero Keyboard Setup Assistant popups).
- CLI & docs: `hid touch ...`, `hid gamepad ...`, updated `README.md` and `SKILL.md`.
- Verification: unit/host tests, clean `pico2_w` build, bounded review, live flash + USB HID descriptor verification (`ioreg`) + BLE verification.

### M8 (v0.7.0) — Wi-Fi / Relay OTA Firmware Updates (RP2350 A/B Partitions)

Status: **Hardware-verified (v0.7.0)** — 352 provider tests, 366 client tests,
20 relay tests, warning-free `pico2_w` build (`-Wall -Wextra` clean),
cross-provider Opus 5.5 High + Codex Sol 6.2 reviews, real `picotool 2.3.1`
partition-table verification (`hash: verified`, zero BTstack overlap), and full
live A/B OTA + rollback verification on `pico-hid-1`:
- Provisioned RP2350 A/B partition table (`--provision-ota`) with zero BLE slot
  loss (all 3 paired BLE slots survived) and zero macOS Keyboard Setup
  Assistant popups.
- Verified two-way live relay OTA (`Slot B -> Slot A` in 25.2 s, `Slot A -> Slot B`
  in 23.9 s over the `wss://` relay, both `bought: true`) and direct-IP
  LAN OTA (`+7.51 s` back online & bought).
- Added a `reboot_params[1]` active-SSID 24-bit FNV-1a hash hint (`ota_wifi_ssid_hint`)
  carried across `REBOOT2_FLAG_REBOOT_TYPE_FLASH_UPDATE` so multi-SSID devices
  reconnect to the active network first during TBYB trial boot (leaving >9 s of
  headroom before the ~16.7 s RP2350 ROM watchdog).
- Verified automatic RP2350 ROM watchdog rollback using a deliberately
  broken-Wi-Fi trial image: device went offline at `+0.26 s`, triggered the
  ~16.7 s ROM watchdog (`boot_offset = 16.94 s`), and automatically returned
  online on the previous bought slot at `+23.22 s` (`diagnostics: []`, BLE
  slots intact).

- Slot A at `0x002000..0x1FE000` and Slot B at `0x1FE000..0x3FA000`
  each hold 2032 KiB. Picotool verifies the paired table with its BTstack
  compatibility check enabled. BLE slots and bonds sit outside both apps.
- Firmware stages authenticated uploads in the main loop, verifies SHA-256
  and RP2350 ARM PICOBIN metadata, and flash-update boots the inactive
  partition as a trial. The new boot calls `rom_explicit_buy()` after USB
  initialization and Wi-Fi are ready. The ROM watchdog handles rollback.
- `hid ota status|flash|abort` works over the LAN and relay APIs.
  `build-and-flash.py --provision-ota` builds the table and installs the
  initial Slot A image from USB BOOTSEL. [Provisioning and update guide](README.md#firmware-updates-over-wi-fi-or-relay)

### M9 (v0.8.0) — 16 BLE Host Slots, LED Mode Persistence, & Stale Pairing-Connection Drop

Status: **Hardware-verified (v0.8.0)** — 377 provider tests (including a real
`ble_hid.c` host test harness), 22 relay tests, warning-free `pico2_w` build
(`-Wall -Wextra` clean), cross-provider Codex Sol 6.2 High reviews (2 passes),
and live wireless OTA verification over the `wss://` relay on standalone
wall-powered hardware (`29.2 s` OTA `v0.7.0 -> v0.8.0`, automatic `v1 -> v2`
migration preserving all existing bonds and MAC addresses byte-for-byte,
16-slot JSON over LAN and relay, `hid led off|on|auto` persisted across reboot,
and stale-peer disconnect during pairing).

- **16 BLE host slots (`0..15`) with automatic v1→v2 flash migration:**
  - `BLE_SLOT_COUNT` raised from `6` to `16` alongside `MAX_NR_LE_DEVICE_DB_ENTRIES`
    and `NVM_NUM_DEVICE_DB_ENTRIES` (`16`), plus `NVN_NUM_GATT_SERVER_CCC` raised
    from `20` to `96` (`16` hosts × `6` CCC descriptors: 5 HID reports + Battery
    Level; ~2.7 KB live TLV inside the existing 4 KB BTstack bank, keeping
    `0x3FC000` / `0x3FD000` and `partition_table.json` unchanged).
  - `slot_store_t` bumped to version `2` (656 bytes, written across three
    256-byte flash pages = 768 bytes within the 4 KB sector at `0x3FC000`).
    On boot from v1 flash (256-byte, 6-slot record), `store_load()` copies
    `active_slot` and slots `0..5`, initializes slots `6..15` empty with
    `led_mode = auto`, preserves deterministic Random Static MAC addresses for
    slots `0..5` byte-for-byte so existing bonds survive OTA untouched, and
    defers flushing v2 (and blocks `ble pair`/`forget` with 409) while
    `ota_status()->pending_buy` is true so an OTA watchdog rollback to v0.7.0
    never encounters an unreadable v2 sector.
  - Response buffers raised (`API_RESP_BUF_SIZE` / `RELAY_RESP_CAP` = `3072`,
    `HTTP_RESP_BUF_SIZE` = `3328`) so `GET /ble/slots` with 16 max-length
    (31-char) names never truncates over LAN or relay; the relay caps
    concurrent `/ble/slots` requests per device at 2 (`429`) and forwards
    `POST /led` bodies raw.
- **Onboard LED mode (`auto | off | on`) with flash persistence:**
  - Stored in the v2 `slot_store_t` (`led_mode` byte) so preference survives
    reboots and OTA updates without another flash sector, decoupled from BLE
    radio init (`503` if persistent flash is unavailable).
  - Authenticated `GET /led` and `POST /led` (`{"mode": "auto"|"off"|"on"}`)
    with strict JSON validation, exposed in `GET /status` and `hid doctor`
    (`led_mode`, applied `led_on`), and driven by `hid led [auto|off|on]`.
- **Auto-drop stale unpaired BLE connections during pairing mode:**
  - While `pairing == true`, an idle peer that connects without genuine peer
    SMP progress (`SM_EVENT_JUST_WORKS_REQUEST` / `SM_EVENT_NUMERIC_COMPARISON_REQUEST`
    / `SM_EVENT_PAIRING_COMPLETE`) within `BLE_PAIR_STALE_CONN_TIMEOUT_MS`
    (8000 ms) is disconnected via `gap_disconnect()`, and failed
    `SM_EVENT_PAIRING_COMPLETE` disconnects immediately, cleanly resuming
    `ADV_PAIRING` advertising for the rest of the pairing window.
- **Versioning:** `FW_VERSION` = `"0.8.0"`, BLE Device Info PnP version =
  `0x0800`; USB `bcdDevice` remains `0x0100` so hosts never re-trigger setup
  prompts.
- **Ergonomics (post-M9):** Added `hid ota build-and-flash` (and
  `build-and-flash.py --ota`) one-liner that preflights `/ota/status`, builds
  `pico_wireless_hid.uf2` with compiler output on stderr, uploads over LAN or
  relay, and waits for trial confirmation while printing pure JSON on stdout.
