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
| 3 | **True HID touchscreen / digitizer (USB + BLE)** | M7 (v0.6.0) | Planned | Single-touch HID Digitizer (`0..32767` tip-switch + X/Y) for real taps, drags, and swipes on Android, Windows, ChromeOS, and iOS/iPadOS without cursor acceleration or AssistiveTouch. |
| 4 | **Atomic batch / macro sequences (`POST /batch`, `hid batch`)** | M6 (v0.5.0) | Verified (v0.5.0) | Execute multi-step key/mouse/consumer/wait sequences in one HTTP/relay call with deterministic firmware timing. |
| 5 | **Wi-Fi / relay OTA firmware updates (RP2350 A/B partitions)** | M8 (v0.7.0) | Planned | RP2350 A/B flash partitions with `try_before_you_confirm` (`rom_explicit_buy`) automatic rollback, preserving BLE slot storage (`0x3FC000`) and the BTstack TLV bank (`0x3FD000`). |
| 6 | **Expanded consumer/remote keys + HID gamepad** | M6 (keys) + M7 (gamepad) | Keys verified (v0.5.0); gamepad planned | Full Consumer Control usages (`power`, `sleep`, `search`, `captions`, `play_pause`, `next`, `prev`, `stop`, `menu`, `mute`, brightness) plus a standard HID Gamepad report (D-pad, 16 buttons, dual analog sticks). |
| 7 | **GPIO hardware add-ons (IR blaster, optocoupler power/reset, LAN WoL)** | Deferred (future) | Deferred | Not scheduled for the software-only Pico Hands milestones; kept as a future hardware extension when external GPIO wiring (IR LED / optocouplers) is desired. |
| 8 | **BLE/USB resilience, keep-awake, health telemetry, & Pico Hands branding** | M6 (v0.5.0) | Verified (v0.5.0) | Optional subtle keep-awake jiggler (`hid keepawake`), richer BLE diagnostics in `/status` + `hid doctor` (`ble_adv_mode`, `ble_last_connected_ms`, `ble_last_disconnect_reason`, `ble_connect_count`), and consistent **Pico Hands** naming across docs and CLI help. |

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
- Firmware:
  - HID Touchscreen / Digitizer (`0..32767` single-touch contact, tip-switch, in-range, contact count) on USB and BLE, with `POST /touch/tap`, `/touch/down`, `/touch/move`, `/touch/up`, `/touch/swipe` (interpolated steps) and batch support.
  - Standard HID Gamepad (D-pad hat, 16 buttons, 2 analog sticks) on USB and BLE, with `POST /gamepad/state`, `/gamepad/press`, `/gamepad/release` and batch support.
  - Preserve Boot Keyboard / Boot Mouse interfaces untouched so BIOS/UEFI and macOS ANSI recognition stay clean (zero Keyboard Setup Assistant popups).
- CLI & docs: `hid touch ...`, `hid gamepad ...`, updated `README.md` and `SKILL.md`.
- Verification: unit/host tests, clean `pico2_w` build, bounded review, live flash + USB HID descriptor verification (`ioreg`) + BLE verification.

### M8 (v0.7.0) — Wi-Fi / Relay OTA Firmware Updates (RP2350 A/B Partitions)
- Flash layout (`firmware/partition_table.json`):
  - Partition 0 (Slot A) and Partition 1 (Slot B) sized to ~1.9 MB each with A/B `link` metadata, leaving `0x3FC000..0x400000` (BLE slots + BTstack TLV) completely untouched outside both app partitions.
- Firmware OTA engine:
  - `GET /ota/status`, `POST /ota/begin`, `POST /ota/chunk` (4 KB flash-sector writes via `flash_safe_execute` + streaming SHA-256), `POST /ota/commit` (verifies SHA-256 and IMAGE_DEF, triggers `rom_reboot(REBOOT2_FLAG_REBOOT_TYPE_FLASH_UPDATE, ...)` into `try_before_you_confirm`).
  - Automatic `rom_explicit_buy()` confirmation once the new boot passes Wi-Fi / runtime health; automatic RP2350 ROM rollback to the prior slot if it fails.
- CLI & provisioning:
  - `hid ota status` and `hid ota flash <file.uf2|file.bin>` working over both LAN and relay (4 KB chunks fit comfortably within relay HTTP limits).
  - `build-and-flash.py --provision-ota` for initial one-time USB partition-table setup (verified offline with `picotool partition create` + `picotool info -a`; first live partition-table flash on a deployed dongle should be done with physical access to the BOOTSEL button).
