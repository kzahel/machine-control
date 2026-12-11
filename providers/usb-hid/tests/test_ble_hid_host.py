"""Host-side tests for firmware/ble_hid.c.

Compiles the real ble_hid.c with the host C compiler against ble_stubs/ and
drives it through ctypes to verify:
- v1 (6-slot, 256 B) -> v2 (16-slot, 656 B, 3 flash pages) migration
  preserving active_slot, slots 0..5, and deterministic Random Static MACs
- 16-slot JSON serialization with max-length (31-char) names fitting LAN and
  relay response buffers (3072 B)
- Onboard LED mode persistence across flash writes and simulated reboots
- Stale unpaired BLE connection timeout (8000 ms) during pairing mode,
  disconnecting the stale peer and cleanly resuming ADV_PAIRING with the
  remaining pairing window, plus timer cancellation on pairing success,
  normal disconnect, or pairing cancellation
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROVIDER = HERE.parent
HARNESS = HERE / "firmware_host"
FIRMWARE = PROVIDER / "firmware"
CC = shutil.which(os.environ.get("CC", "cc")) or shutil.which("gcc") or shutil.which("clang")

SLOT_STORE_MAGIC = 0x534C4248
SLOT_STORE_V1_VERSION = 1
SLOT_STORE_VERSION = 2
SLOT_REC_SIZE = 40
BLE_SLOT_COUNT = 16
BLE_PAIR_STALE_CONN_TIMEOUT_MS = 8000

_build_dir: tempfile.TemporaryDirectory | None = None
_lib_path: Path | None = None
_lib_counter = 0


def setUpModule() -> None:
    global _build_dir, _lib_path
    if os.name == "nt":
        raise unittest.SkipTest("host harness builds a POSIX shared library")
    if CC is None:
        raise unittest.SkipTest("no host C compiler")
    _build_dir = tempfile.TemporaryDirectory()
    _lib_path = Path(_build_dir.name) / "ble_harness.so"
    cmd = [
        CC, "-shared", "-fPIC", "-O1", "-g", "-std=gnu11", "-Wall", "-Wextra",
        "-Wno-unused-parameter", "-Wno-unused-function",
        f"-I{HARNESS / 'ble_stubs'}", f"-I{FIRMWARE}",
        "-o", str(_lib_path), str(HARNESS / "ble_harness.c"),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError(f"ble_harness build failed:\n{res.stderr}")
    own = [line for line in res.stderr.splitlines() if re.search(r"firmware/ble_hid\.c:.*warning", line)]
    if own:
        raise AssertionError("ble_hid.c warnings:\n" + "\n".join(own))


def tearDownModule() -> None:
    if _build_dir is not None:
        _build_dir.cleanup()


def load_fresh_lib() -> ctypes.CDLL:
    global _lib_counter
    _lib_counter += 1
    copy = _lib_path.with_name(f"ble_harness_{_lib_counter}.so")
    shutil.copyfile(_lib_path, copy)
    lib = ctypes.CDLL(str(copy))
    for name in ("t_state_name", "t_adv_mode_name", "t_slots_json_str", "t_active_profile_name"):
        getattr(lib, name).restype = ctypes.c_char_p
    lib.t_start_pairing_ex.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_int]
    lib.t_set_slot_profile.argtypes = [ctypes.c_int, ctypes.c_int]
    lib.t_send_gamepad.argtypes = [ctypes.c_uint16]
    lib.t_inject_cccd_enable.argtypes = [ctypes.c_uint16, ctypes.c_uint8, ctypes.c_uint8]
    lib.t_flash_write_raw.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    lib.t_flash_read_raw.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    lib.t_flash_read_raw.restype = ctypes.c_size_t
    lib.t_crc32.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    lib.t_crc32.restype = ctypes.c_uint32
    lib.t_flash_last_program_len.restype = ctypes.c_size_t
    lib.t_set_uid.argtypes = [ctypes.c_char_p]
    lib.t_task.argtypes = [ctypes.c_int]
    lib.t_advance_ms.argtypes = [ctypes.c_uint32]
    lib.t_start_pairing.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
    lib.t_select_slot.argtypes = [ctypes.c_int]
    lib.t_forget_slot.argtypes = [ctypes.c_int]
    lib.t_set_led_mode.argtypes = [ctypes.c_int]
    lib.t_slots_json.argtypes = [ctypes.c_int]
    lib.t_populate_slot_for_test.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_char_p]
    lib.t_set_le_db_identity.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p]
    lib.t_inject_le_connect.argtypes = [ctypes.c_uint16]
    lib.t_inject_disconnect.argtypes = [ctypes.c_uint16, ctypes.c_uint8]
    lib.t_inject_pairing_started.argtypes = [ctypes.c_uint16]
    lib.t_inject_just_works_req.argtypes = [ctypes.c_uint16]
    lib.t_inject_pairing_complete.argtypes = [ctypes.c_uint16, ctypes.c_uint8]
    lib.t_flash_erase_all()
    return lib


def fnv1a_slot_addr(uid: bytes, slot: int) -> str:
    """Reference v1 deterministic Random Static address derivation (must stay byte-identical)."""
    h = 0xCBF29CE484222325
    mask = (1 << 64) - 1
    for b in b"mc-usb-hid/ble-slot/v1" + uid:
        h = ((h ^ b) * 0x100000001B3) & mask
    salt = 0
    while True:
        x = ((h ^ (slot & 0xFF)) * 0x100000001B3) & mask
        x = ((x ^ (salt & 0xFF)) * 0x100000001B3) & mask
        out = bytearray((x >> (8 * i)) & 0xFF for i in range(6))
        out[0] |= 0xC0
        all_one = (out[0] & 0x3F) == 0x3F and all(b == 0xFF for b in out[1:])
        all_zero = (out[0] & 0x3F) == 0 and all(b == 0x00 for b in out[1:])
        if not all_one and not all_zero:
            return ":".join(f"{b:02x}" for b in out)
        salt += 1


def build_v1_store(active_slot: int, slots: list[tuple[str, bool, int, bytes]]) -> bytes:
    """Pack a valid v0.4.0-v0.7.0 6-slot slot_store_v1_t (256 bytes)."""
    assert len(slots) == 6
    buf = bytearray()
    buf += struct.pack("<IHHBBBB", SLOT_STORE_MAGIC, SLOT_STORE_V1_VERSION, 256, active_slot, 0, 0, 0)
    for name, paired, addr_type, peer_addr in slots:
        raw_name = name.encode("ascii")[:31].ljust(32, b"\x00")
        assert len(peer_addr) == 6
        buf += raw_name + struct.pack("<BB", 1 if paired else 0, addr_type) + peer_addr
    crc = zlib.crc32(buf) & 0xFFFFFFFF
    buf += struct.pack("<I", crc)
    assert len(buf) == 256
    return bytes(buf)


class BleSlotMigrationAndPersistenceTests(unittest.TestCase):
    def test_struct_and_flash_sizes(self) -> None:
        lib = load_fresh_lib()
        self.assertEqual(lib.t_sizeof_slot_store_v1(), 256)
        self.assertEqual(lib.t_sizeof_slot_store_v2(), 656)
        self.assertEqual(lib.t_slot_store_flash_size(), 768)  # 3 * FLASH_PAGE_SIZE

    def test_v1_to_v2_migration_preserves_slots_and_macs(self) -> None:
        lib = load_fresh_lib()
        uid = bytes([0xE6, 0x61, 0x41, 0x03, 0xE7, 0x12, 0x34, 0x56])
        lib.t_set_uid(uid)

        v1_slots = [
            ("living-room-tv", True, 0, bytes([0x10, 0x20, 0x30, 0x40, 0x50, 0x01])),
            ("work-laptop", True, 1, bytes([0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0x02])),
            ("", False, 0, bytes(6)),
            ("tablet-main", True, 0, bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x03])),
            ("phone-test", True, 1, bytes([0x99, 0x88, 0x77, 0x66, 0x55, 0x04])),
            ("spare-slot", False, 0, bytes(6)),
        ]
        v1_raw = build_v1_store(active_slot=3, slots=v1_slots)
        lib.t_flash_write_raw(v1_raw, len(v1_raw))

        self.assertEqual(lib.t_init(), 1)
        # Migration loaded slots 0..5, set active_slot=3, led_mode=auto (0), and dirtied store.
        self.assertEqual(lib.t_active_slot(), 3)
        self.assertEqual(lib.t_get_led_mode(), 0)
        self.assertEqual(lib.t_store_dirty(), 1)

        n = lib.t_slots_json(3072)
        self.assertGreater(n, 0)
        data = json.loads(lib.t_slots_json_str().decode())
        self.assertEqual(data["active_slot"], 3)
        self.assertEqual(len(data["slots"]), 16)

        # Slots 0..5 match v1 data AND deterministic v1 Random Static MACs byte-for-byte.
        seen_addrs = set()
        for i in range(6):
            slot = data["slots"][i]
            self.assertEqual(slot["slot"], i)
            self.assertEqual(slot["name"], v1_slots[i][0])
            self.assertEqual(slot["paired"], v1_slots[i][1])
            self.assertEqual(slot["active"], i == 3)
            self.assertEqual(slot["addr"], fnv1a_slot_addr(uid, i))
            seen_addrs.add(slot["addr"])

        # Slots 6..15 start empty/unpaired with unique deterministic Random Static MACs.
        for i in range(6, 16):
            slot = data["slots"][i]
            self.assertEqual(slot["slot"], i)
            self.assertEqual(slot["name"], "")
            self.assertFalse(slot["paired"])
            self.assertFalse(slot["active"])
            self.assertEqual(slot["addr"], fnv1a_slot_addr(uid, i))
            self.assertGreaterEqual(int(slot["addr"][:2], 16) & 0xC0, 0xC0)
            seen_addrs.add(slot["addr"])
        self.assertEqual(len(seen_addrs), 16)

        # Main loop persists v2 across 3 flash pages (768 bytes) once allowed.
        lib.t_task(1)
        self.assertEqual(lib.t_store_dirty(), 0)
        self.assertEqual(lib.t_flash_erase_count(), 1)
        self.assertEqual(lib.t_flash_program_count(), 1)
        self.assertEqual(lib.t_flash_last_program_len(), 768)

        # Verify persisted raw v2 header and CRC in flash.
        flash_buf = ctypes.create_string_buffer(768)
        lib.t_flash_read_raw(flash_buf, 768)
        magic, ver, length, active, led_mode = struct.unpack_from("<IHHBB", flash_buf.raw, 0)
        self.assertEqual((magic, ver, length, active, led_mode), (SLOT_STORE_MAGIC, SLOT_STORE_VERSION, 656, 3, 0))
        stored_crc, = struct.unpack_from("<I", flash_buf.raw, 652)
        self.assertEqual(stored_crc, zlib.crc32(flash_buf.raw[:652]) & 0xFFFFFFFF)

        # Reboot reload from flash loads v2 cleanly without marking dirty or re-writing flash.
        lib.t_reset_ram_for_reboot()
        self.assertEqual(lib.t_init(), 1)
        self.assertEqual(lib.t_store_dirty(), 0)
        self.assertEqual(lib.t_active_slot(), 3)
        self.assertEqual(lib.t_get_led_mode(), 0)
        lib.t_task(1)
        self.assertEqual(lib.t_flash_erase_count(), 0)
        self.assertGreater(lib.t_slots_json(3072), 0)
        reloaded = json.loads(lib.t_slots_json_str().decode())
        self.assertEqual(reloaded["slots"][0]["name"], "living-room-tv")
        self.assertTrue(reloaded["slots"][3]["paired"])
        self.assertEqual(reloaded["slots"][3]["name"], "tablet-main")
        self.assertEqual(lib.t_lock_depth(), 0)

    def test_corrupted_v1_falls_back_to_defaults(self) -> None:
        lib = load_fresh_lib()
        v1_slots = [("tv", True, 0, bytes(6))] + [("", False, 0, bytes(6))] * 5
        bad = bytearray(build_v1_store(active_slot=0, slots=v1_slots))
        bad[20] ^= 0xFF  # break CRC
        lib.t_flash_write_raw(bytes(bad), len(bad))
        self.assertEqual(lib.t_init(), 1)
        self.assertEqual(lib.t_store_dirty(), 0)
        self.assertGreater(lib.t_slots_json(3072), 0)
        data = json.loads(lib.t_slots_json_str().decode())
        self.assertTrue(all(not s["paired"] and s["name"] == "" for s in data["slots"]))
        self.assertEqual(lib.t_get_led_mode(), 0)

    def test_16_slots_max_length_names_fit_in_3072_buffer(self) -> None:
        lib = load_fresh_lib()
        self.assertEqual(lib.t_init(), 1)
        for i in range(16):
            name = f"slot-{i:02d}-" + ("A" * 23)
            self.assertEqual(len(name), 31)
            lib.t_populate_slot_for_test(i, name.encode(), 1, 0, bytes([1, 2, 3, 4, 5, i]))
        # Old 1536 buffer would fail; new 3072 buffer fits comfortably.
        self.assertLess(lib.t_slots_json(1536), 0)
        n = lib.t_slots_json(3072)
        self.assertGreater(n, 1536)
        self.assertLess(n, 3072 - 1)  # room for trailing '\n' and '\0'
        parsed = json.loads(lib.t_slots_json_str().decode())
        self.assertEqual(len(parsed["slots"]), 16)
        for i in range(16):
            self.assertEqual(parsed["slots"][i]["name"], f"slot-{i:02d}-" + ("A" * 23))
            self.assertTrue(parsed["slots"][i]["paired"])

    def test_led_mode_persists_across_reboot_when_ble_disconnected(self) -> None:
        lib = load_fresh_lib()
        self.assertEqual(lib.t_init(), 1)
        self.assertEqual(lib.t_is_connected(), 0)
        self.assertEqual(lib.t_get_led_mode(), 0)

        # Invalid modes rejected without dirtying flash.
        self.assertEqual(lib.t_set_led_mode(3), 0)
        self.assertEqual(lib.t_set_led_mode(255), 0)
        self.assertEqual(lib.t_store_dirty(), 0)

        # Setting off persists via ble_hid_task(true) even with no BLE link.
        self.assertEqual(lib.t_set_led_mode(1), 1)
        self.assertEqual(lib.t_store_dirty(), 1)
        lib.t_task(1)
        self.assertEqual(lib.t_flash_erase_count(), 1)
        self.assertEqual(lib.t_store_dirty(), 0)

        # Re-setting the same mode does not dirty or re-erase flash.
        self.assertEqual(lib.t_set_led_mode(1), 1)
        self.assertEqual(lib.t_store_dirty(), 0)
        lib.t_task(1)
        self.assertEqual(lib.t_flash_erase_count(), 1)

        # Reboot reload restores led_mode == 1 ("off").
        lib.t_reset_ram_for_reboot()
        self.assertEqual(lib.t_init(), 1)
        self.assertEqual(lib.t_get_led_mode(), 1)

        # Switch to "on" (2), persist, and reboot reload.
        self.assertEqual(lib.t_set_led_mode(2), 1)
        lib.t_task(1)
        lib.t_reset_ram_for_reboot()
        self.assertEqual(lib.t_init(), 1)
        self.assertEqual(lib.t_get_led_mode(), 2)
        self.assertEqual(lib.t_lock_depth(), 0)

    def test_v1_to_v2_migration_deferred_while_ota_trial_pending_buy(self) -> None:
        lib = load_fresh_lib()
        v1_slots = [
            ("living-room-tv", True, 0, bytes([0x10, 0x20, 0x30, 0x40, 0x50, 0x01])),
            ("", False, 0, bytes(6)),
            ("work-mac", True, 1, bytes([0x22, 0x33, 0x44, 0x55, 0x66, 0x02])),
            ("", False, 0, bytes(6)),
            ("", False, 0, bytes(6)),
            ("", False, 0, bytes(6)),
        ]
        v1_raw = build_v1_store(active_slot=2, slots=v1_slots)
        lib.t_flash_write_raw(v1_raw, len(v1_raw))

        self.assertEqual(lib.t_init(), 1)
        self.assertEqual(lib.t_store_dirty(), 1)

        # While OTA trial boot is pending buy (persist_allowed=false), zero flash
        # erases/writes occur, leaving the v1 sector intact for rollback.
        lib.t_task(0)
        self.assertEqual(lib.t_flash_erase_count(), 0)
        self.assertEqual(lib.t_flash_program_count(), 0)
        self.assertEqual(lib.t_store_dirty(), 1)

        # LED mode mutation during trial boot also defers flash writes.
        self.assertEqual(lib.t_set_led_mode(2), 1)
        lib.t_task(0)
        self.assertEqual(lib.t_flash_erase_count(), 0)
        self.assertEqual(lib.t_flash_program_count(), 0)
        self.assertEqual(lib.t_store_dirty(), 1)

        # Raw flash still contains the original v1 record byte-for-byte.
        raw_now = ctypes.create_string_buffer(256)
        lib.t_flash_read_raw(raw_now, 256)
        self.assertEqual(raw_now.raw, v1_raw)

        # Once OTA trial is bought (persist_allowed=true), v2 flushes cleanly.
        lib.t_task(1)
        self.assertEqual(lib.t_flash_erase_count(), 1)
        self.assertEqual(lib.t_flash_program_count(), 1)
        self.assertEqual(lib.t_flash_last_program_len(), 768)
        self.assertEqual(lib.t_store_dirty(), 0)

        flash_buf = ctypes.create_string_buffer(768)
        lib.t_flash_read_raw(flash_buf, 768)
        magic, ver, length, active, led_mode = struct.unpack_from("<IHHBB", flash_buf.raw, 0)
        self.assertEqual((magic, ver, length, active, led_mode), (SLOT_STORE_MAGIC, SLOT_STORE_VERSION, 656, 2, 2))
        self.assertEqual(lib.t_lock_depth(), 0)

    def test_led_store_persists_without_ble_init(self) -> None:
        lib = load_fresh_lib()
        v1_slots = [("tv", True, 0, bytes([1, 2, 3, 4, 5, 6]))] + [("", False, 0, bytes(6))] * 5
        v1_raw = build_v1_store(active_slot=0, slots=v1_slots)
        lib.t_flash_write_raw(v1_raw, len(v1_raw))

        # Initialise only the flash store (simulating CYW43/BLE init failure).
        lib.t_store_init()
        self.assertEqual(lib.t_store_writable(), 1)
        self.assertEqual(lib.t_store_dirty(), 1)
        self.assertEqual(lib.t_get_led_mode(), 0)

        # Deferred while persist_allowed=false.
        lib.t_task(0)
        self.assertEqual(lib.t_flash_erase_count(), 0)

        # LED mode updates and flushes cleanly even though ble_hid_init() never ran.
        self.assertEqual(lib.t_set_led_mode(1), 1)
        lib.t_task(1)
        self.assertEqual(lib.t_flash_erase_count(), 1)
        self.assertEqual(lib.t_flash_program_count(), 1)
        self.assertEqual(lib.t_store_dirty(), 0)

        # Reboot reload without BLE init restores LED mode and v1 slot data.
        lib.t_reset_ram_for_reboot()
        lib.t_store_init()
        self.assertEqual(lib.t_get_led_mode(), 1)
        self.assertEqual(lib.t_store_dirty(), 0)
        self.assertEqual(lib.t_lock_depth(), 0)


class BlePairingStaleConnectionTests(unittest.TestCase):
    def boot_hci(self) -> ctypes.CDLL:
        lib = load_fresh_lib()
        self.assertEqual(lib.t_init(), 1)
        lib.t_hci_working()
        return lib

    def test_stale_unpaired_connection_auto_dropped_and_pairing_resumes(self) -> None:
        lib = self.boot_hci()
        self.assertEqual(lib.t_start_pairing(10, b"new-device", 60), 0)
        self.assertEqual(lib.t_state_name().decode(), "pairing")
        self.assertEqual(lib.t_adv_mode_name().decode(), "pairing")
        self.assertEqual(lib.t_last_adv_flags(), 0x05)  # LE Limited Discoverable
        self.assertEqual(lib.t_pairing_timer_active(), 1)
        adv_before = lib.t_adv_enable_calls()

        # Stale previously-bonded host connects during pairing mode and sits unencrypted.
        lib.t_inject_le_connect(0x0041)
        self.assertEqual(lib.t_state_name().decode(), "connected")
        self.assertEqual(lib.t_adv_mode_name().decode(), "off")
        self.assertEqual(lib.t_is_pairing(), 1)
        self.assertEqual(lib.t_pair_stale_timer_active(), 1)
        self.assertEqual(lib.t_verify_timer_active(), 0)
        self.assertEqual(lib.t_disconnect_calls(), 0)

        # Just before timeout (7999 ms): still connected.
        lib.t_advance_ms(BLE_PAIR_STALE_CONN_TIMEOUT_MS - 1)
        self.assertEqual(lib.t_disconnect_calls(), 0)

        # At 8000 ms: stale peer is automatically disconnected.
        lib.t_advance_ms(1)
        self.assertEqual(lib.t_disconnect_calls(), 1)
        self.assertEqual(lib.t_last_disconnect_handle(), 0x0041)

        # Disconnection completes: ADV_PAIRING resumes with remaining pairing window!
        lib.t_inject_disconnect(0x0041, 0x16)
        self.assertEqual(lib.t_is_pairing(), 1)
        self.assertEqual(lib.t_state_name().decode(), "pairing")
        self.assertEqual(lib.t_adv_mode_name().decode(), "pairing")
        self.assertEqual(lib.t_adv_enabled(), 1)
        self.assertGreater(lib.t_adv_enable_calls(), adv_before)
        self.assertEqual(lib.t_last_adv_flags(), 0x05)
        self.assertEqual(lib.t_pair_stale_timer_active(), 0)
        self.assertEqual(lib.t_pairing_timer_active(), 1)

        # Remaining pairing timeout still works (~52 s left): advance 52 s -> pairing ends.
        lib.t_advance_ms(52000)
        self.assertEqual(lib.t_is_pairing(), 0)
        self.assertEqual(lib.t_state_name().decode(), "idle")
        self.assertEqual(lib.t_adv_mode_name().decode(), "off")

    def test_successful_pairing_cancels_stale_timer(self) -> None:
        lib = self.boot_hci()
        self.assertEqual(lib.t_start_pairing(12, b"real-host", 60), 0)
        lib.t_inject_le_connect(0x0042)
        self.assertEqual(lib.t_pair_stale_timer_active(), 1)

        # Real host completes Just Works pairing at +2 s.
        lib.t_advance_ms(2000)
        lib.t_inject_just_works_req(0x0042)
        self.assertEqual(lib.t_sm_jw_confirm_calls(), 1)
        lib.t_set_le_db_identity(0, 0, bytes([0xAA, 0x11, 0x22, 0x33, 0x44, 0x55]))
        lib.t_inject_pairing_complete(0x0042, 0x00)

        self.assertEqual(lib.t_is_pairing(), 0)
        self.assertEqual(lib.t_is_connected(), 1)
        self.assertEqual(lib.t_state_name().decode(), "ready")
        self.assertEqual(lib.t_pair_stale_timer_active(), 0)
        self.assertEqual(lib.t_pairing_timer_active(), 0)

        # Advancing well past 8000 ms must NOT disconnect the verified paired host.
        lib.t_advance_ms(20000)
        self.assertEqual(lib.t_disconnect_calls(), 0)
        self.assertEqual(lib.t_is_connected(), 1)

    def test_normal_disconnect_and_cancel_paths_clear_stale_timer(self) -> None:
        # 1) Peer disconnects early before 8 s -> timer cleared, ADV_PAIRING resumes.
        lib = self.boot_hci()
        self.assertEqual(lib.t_start_pairing(7, b"host-7", 60), 0)
        lib.t_inject_le_connect(0x0050)
        self.assertEqual(lib.t_pair_stale_timer_active(), 1)
        lib.t_advance_ms(1000)
        lib.t_inject_disconnect(0x0050, 0x13)
        self.assertEqual(lib.t_pair_stale_timer_active(), 0)
        self.assertEqual(lib.t_adv_mode_name().decode(), "pairing")
        self.assertEqual(lib.t_disconnect_calls(), 0)

        # 2) ble_hid_disconnect() while stale peer is connected clears timer and stops pairing.
        lib.t_inject_le_connect(0x0051)
        self.assertEqual(lib.t_pair_stale_timer_active(), 1)
        self.assertEqual(lib.t_disconnect(), 0)
        self.assertEqual(lib.t_pair_stale_timer_active(), 0)
        self.assertEqual(lib.t_is_pairing(), 0)
        self.assertEqual(lib.t_disconnect_calls(), 1)

        # 3) Pairing window expires while a stale peer is connected -> clears timer and disconnects.
        lib.t_inject_disconnect(0x0051, 0x16)
        self.assertEqual(lib.t_start_pairing(8, b"host-8", 5), 0)
        lib.t_inject_le_connect(0x0052)
        self.assertEqual(lib.t_pair_stale_timer_active(), 1)
        # Pairing window (5 s) expires before stale timeout (8 s).
        lib.t_advance_ms(5000)
        self.assertEqual(lib.t_is_pairing(), 0)
        self.assertEqual(lib.t_pair_stale_timer_active(), 0)
        self.assertEqual(lib.t_disconnect_calls(), 2)
        self.assertEqual(lib.t_last_disconnect_handle(), 0x0052)

        # 4) ble_hid_forget_slot() on active pairing slot clears stale timer.
        lib.t_inject_disconnect(0x0052, 0x16)
        self.assertEqual(lib.t_start_pairing(9, b"host-9", 60), 0)
        lib.t_inject_le_connect(0x0053)
        self.assertEqual(lib.t_pair_stale_timer_active(), 1)
        self.assertEqual(lib.t_forget_slot(9), 0)
        self.assertEqual(lib.t_pair_stale_timer_active(), 0)
        self.assertEqual(lib.t_is_pairing(), 0)

    def test_active_smp_pairing_not_dropped_by_stale_timer(self) -> None:
        # Local SM_EVENT_PAIRING_STARTED (emitted by BTstack on our own Security
        # Request even when a stale peer is silent) must NOT disarm the 8 s timer.
        lib_silent = self.boot_hci()
        self.assertEqual(lib_silent.t_start_pairing(11, b"silent-peer", 60), 0)
        lib_silent.t_inject_le_connect(0x0060)
        self.assertEqual(lib_silent.t_pair_stale_timer_active(), 1)
        lib_silent.t_advance_ms(1000)
        lib_silent.t_inject_pairing_started(0x0060)
        self.assertEqual(lib_silent.t_pair_stale_timer_active(), 1)
        lib_silent.t_advance_ms(BLE_PAIR_STALE_CONN_TIMEOUT_MS - 1000)
        self.assertEqual(lib_silent.t_disconnect_calls(), 1)
        self.assertEqual(lib_silent.t_last_disconnect_handle(), 0x0060)

        # Genuine peer SMP progress (SM_EVENT_JUST_WORKS_REQUEST) disarms the
        # 8 s idle-link timer so slow human confirmation completes cleanly.
        lib = self.boot_hci()
        self.assertEqual(lib.t_start_pairing(12, b"slow-user", 60), 0)
        lib.t_inject_le_connect(0x0061)
        self.assertEqual(lib.t_pair_stale_timer_active(), 1)
        lib.t_advance_ms(2000)
        lib.t_inject_just_works_req(0x0061)
        self.assertEqual(lib.t_sm_jw_confirm_calls(), 1)
        self.assertEqual(lib.t_pair_stale_timer_active(), 0)

        # Advancing past 8000 ms (to 12000 ms total) must NOT drop the active pairing link.
        lib.t_advance_ms(10000)
        self.assertEqual(lib.t_disconnect_calls(), 0)
        self.assertEqual(lib.t_is_pairing(), 1)

        # Pairing completes cleanly at 12000 ms.
        lib.t_set_le_db_identity(0, 0, bytes([0xCC, 0x11, 0x22, 0x33, 0x44, 0x61]))
        lib.t_inject_pairing_complete(0x0061, 0x00)
        self.assertEqual(lib.t_is_pairing(), 0)
        self.assertEqual(lib.t_is_connected(), 1)
        self.assertEqual(lib.t_state_name().decode(), "ready")
        self.assertEqual(lib.t_disconnect_calls(), 0)

    def test_failed_pairing_complete_disconnects_and_resumes_advertising(self) -> None:
        lib = self.boot_hci()
        self.assertEqual(lib.t_start_pairing(14, b"retry-host", 60), 0)
        adv_before = lib.t_adv_enable_calls()

        lib.t_inject_le_connect(0x0071)
        lib.t_advance_ms(1500)
        lib.t_inject_pairing_started(0x0071)
        self.assertEqual(lib.t_pair_stale_timer_active(), 1)

        # Pairing fails (e.g. user cancelled or auth failure): clears timer and disconnects immediately.
        lib.t_inject_pairing_complete(0x0071, 0x05)
        self.assertEqual(lib.t_pair_stale_timer_active(), 0)
        self.assertEqual(lib.t_disconnect_calls(), 1)
        self.assertEqual(lib.t_last_disconnect_handle(), 0x0071)
        self.assertEqual(lib.t_is_pairing(), 1)
        self.assertEqual(lib.t_is_connected(), 0)

        # Disconnect completion immediately resumes ADV_PAIRING for the remaining window.
        lib.t_inject_disconnect(0x0071, 0x16)
        self.assertEqual(lib.t_is_pairing(), 1)
        self.assertEqual(lib.t_state_name().decode(), "pairing")
        self.assertEqual(lib.t_adv_mode_name().decode(), "pairing")
        self.assertEqual(lib.t_adv_enabled(), 1)
        self.assertGreater(lib.t_adv_enable_calls(), adv_before)
        self.assertEqual(lib.t_last_adv_flags(), 0x05)
        self.assertEqual(lib.t_pairing_timer_active(), 1)


class BleSlotProfileAndCccdTests(unittest.TestCase):
    def test_standard_default_profile_and_full_opt_in_persist_across_reboot(self) -> None:
        lib = load_fresh_lib()
        lib.t_flash_erase_all()
        self.assertEqual(lib.t_init(), 1)
        lib.t_hci_working()

        # Default slot 0 uses the iOS-safe standard profile (249 B map, all 7 GATT reports registered,
        # no gamepad) while keeping the single GATT DB (profile_data = tag 1) constant across all profiles.
        self.assertEqual(lib.t_active_profile_name().decode(), "standard")
        self.assertEqual(lib.t_has_gamepad(), 0)
        self.assertEqual(lib.t_last_att_db_tag(), 1)
        self.assertEqual(lib.t_hids_init_calls(), 1)
        self.assertEqual(lib.t_last_hids_desc_len(), 249)
        self.assertEqual(lib.t_last_hids_report_count(), 7)

        # Pair slot 5 with 'full' profile (profile=1 -> 317 B map, 7 reports, gamepad enabled;
        # GATT DB stays tag 1 so GATT_DATABASE_HASH never changes).
        self.assertEqual(lib.t_start_pairing_ex(5, b"pixel9", 60, 1), 0)
        self.assertEqual(lib.t_active_profile_name().decode(), "full")
        self.assertEqual(lib.t_has_gamepad(), 1)
        self.assertEqual(lib.t_last_att_db_tag(), 1)
        self.assertEqual(lib.t_hids_init_calls(), 2)
        self.assertEqual(lib.t_last_hids_desc_len(), 317)
        self.assertEqual(lib.t_last_hids_report_count(), 7)

        # Changing the active slot's profile mid-pairing is rejected (BLE_HID_ERR_BUSY = 7).
        self.assertEqual(lib.t_set_slot_profile(5, 0), 7)
        self.assertEqual(lib.t_active_profile_name().decode(), "full")
        self.assertEqual(lib.t_hids_init_calls(), 2)

        # Complete pairing on slot 5 and verify gamepad send succeeds on 'full'.
        peer = b"\xaa\xbb\xcc\xdd\xee\x05"
        lib.t_set_le_db_identity(0, 1, peer)
        lib.t_inject_le_connect(0x0081)
        lib.t_inject_just_works_req(0x0081)
        lib.t_inject_pairing_complete(0x0081, 0)
        self.assertEqual(lib.t_is_connected(), 1)
        self.assertEqual(lib.t_send_gamepad(0x0001), 1)

        # CCCD telemetry tracks host notifications and clears on disconnect.
        lib.t_inject_cccd_enable(0x0081, 1, 1)
        lib.t_inject_cccd_enable(0x0081, 5, 1)
        self.assertEqual(lib.t_cccd_mask(), (1 << 1) | (1 << 5))
        lib.t_inject_cccd_enable(0x0081, 5, 0)
        self.assertEqual(lib.t_cccd_mask(), (1 << 1))

        # Persist to flash (deferred after pairing_complete so flash erase does
        # not stall post-pairing GATT reads), reboot, and verify slot 5 stays 'full'.
        lib.t_advance_ms(2000)
        lib.t_task(1)
        flash_buf = ctypes.create_string_buffer(768)
        lib.t_flash_read_raw(flash_buf, 768)
        lib2 = load_fresh_lib()
        lib2.t_flash_write_raw(flash_buf.raw, 768)
        self.assertEqual(lib2.t_init(), 1)
        self.assertEqual(lib2.t_active_profile_name().decode(), "full")
        self.assertEqual(lib2.t_has_gamepad(), 1)
        self.assertGreater(lib2.t_slots_json(3072), 0)
        slots_doc = json.loads(lib2.t_slots_json_str().decode())
        self.assertEqual(slots_doc["profile"], "full")
        self.assertEqual(slots_doc["slots"][5]["profile"], "full")
        self.assertEqual(slots_doc["slots"][1]["profile"], "standard")

        # Switching slot 5 to 'standard' updates report map and blocks BLE gamepad,
        # while keeping all 7 GATT report characteristics registered (Report 5 CCCD remains valid).
        self.assertEqual(lib2.t_set_slot_profile(5, 0), 0)
        self.assertEqual(lib2.t_active_profile_name().decode(), "standard")
        self.assertEqual(lib2.t_has_gamepad(), 0)
        self.assertEqual(lib2.t_last_hids_desc_len(), 249)
        self.assertEqual(lib2.t_last_hids_report_count(), 7)
        # Re-setting the same profile is a no-op (no redundant HIDS re-init).
        calls_before = lib2.t_hids_init_calls()
        self.assertEqual(lib2.t_set_slot_profile(5, 0), 0)
        self.assertEqual(lib2.t_hids_init_calls(), calls_before)

        # Pair slot 1 (standard) and verify BLE gamepad report is refused while connected.
        self.assertEqual(lib2.t_start_pairing_ex(1, b"iphone", 60, 0), 0)
        lib2.t_set_le_db_identity(1, 1, b"\x11\x22\x33\x44\x55\x01")
        lib2.t_inject_le_connect(0x0082)
        lib2.t_inject_just_works_req(0x0082)
        lib2.t_inject_pairing_complete(0x0082, 0)
        self.assertEqual(lib2.t_send_gamepad(0x0001), 0)
        lib2.t_inject_disconnect(0x0082, 0x13)
        self.assertEqual(lib2.t_cccd_mask(), 0)

        # Forgetting a 'full' slot resets its profile bit back to 'standard'.
        self.assertEqual(lib2.t_set_slot_profile(5, 1), 0)
        self.assertEqual(lib2.t_forget_slot(5), 0)
        self.assertGreater(lib2.t_slots_json(3072), 0)
        slots_after = json.loads(lib2.t_slots_json_str().decode())
        self.assertEqual(slots_after["slots"][5]["profile"], "standard")

    def test_ota_upgrade_from_v080_preserves_full_profile_for_existing_bonds(self) -> None:
        # Simulate a v0.8.0 v2 flash sector where reserved[2] (now slot_standard_mask) was 0x0000.
        lib = load_fresh_lib()
        lib.t_flash_erase_all()
        self.assertEqual(lib.t_init(), 1)
        lib.t_populate_slot_for_test(5, b"pixel9", 1, 1, b"\xaa\xbb\xcc\xdd\xee\x05")
        self.assertEqual(lib.t_set_slot_profile(5, 1), 0)
        self.assertEqual(lib.t_select_slot(5), 0)
        lib.t_task(1)
        raw = bytearray(656)
        buf = ctypes.create_string_buffer(656)
        lib.t_flash_read_raw(buf, 656)
        raw[:] = buf.raw
        # Zero out bytes 10..11 (slot_standard_mask, which were reserved[2] = 0 in v0.8.0) and recompute CRC32.
        raw[10] = 0
        raw[11] = 0
        crc = lib.t_crc32(bytes(raw[:652]), 652)
        struct.pack_into("<I", raw, 652, crc)

        lib2 = load_fresh_lib()
        lib2.t_flash_write_raw(bytes(raw), len(raw))
        self.assertEqual(lib2.t_init(), 1)
        lib2.t_hci_working()
        self.assertEqual(lib2.t_active_profile_name().decode(), "full")
        self.assertEqual(lib2.t_has_gamepad(), 1)
        self.assertEqual(lib2.t_last_hids_desc_len(), 317)
        # A fresh pairing still defaults to 'standard' unless 'full' is requested.
        self.assertEqual(lib2.t_start_pairing(1, b"iphone", 60), 0)
        self.assertEqual(lib2.t_active_profile_name().decode(), "standard")
        self.assertEqual(lib2.t_has_gamepad(), 0)
        self.assertEqual(lib2.t_last_hids_desc_len(), 249)

    def test_pairing_defers_security_request_and_post_pairing_flash_write(self) -> None:
        lib = load_fresh_lib()
        lib.t_flash_erase_all()
        self.assertEqual(lib.t_init(), 1)
        lib.t_hci_working()

        # In pairing mode, LE connect does NOT send sm_request_pairing immediately
        # so macOS can finish ATT MTU + primary service discovery (0x1812) first.
        self.assertEqual(lib.t_start_pairing(6, b"mac-mini", 60), 0)
        lib.t_task(1)
        flash_writes_before = lib.t_flash_program_count()
        req_before = lib.t_sm_req_pairing_calls()

        lib.t_inject_le_connect(0x0090)
        self.assertEqual(lib.t_sm_req_pairing_calls(), req_before)

        # Still not fired at 499 ms; fires at 500 ms for hosts waiting on Security Request.
        lib.t_advance_ms(499)
        self.assertEqual(lib.t_sm_req_pairing_calls(), req_before)
        lib.t_advance_ms(1)
        self.assertEqual(lib.t_sm_req_pairing_calls(), req_before + 1)

        # Complete pairing: flash write is deferred for 2000 ms so it does not stall GATT.
        peer = b"\xaa\xbb\xcc\xdd\xee\x06"
        lib.t_set_le_db_identity(0, 1, peer)
        lib.t_inject_just_works_req(0x0090)
        lib.t_inject_pairing_complete(0x0090, 0)
        self.assertEqual(lib.t_is_connected(), 1)
        lib.t_task(1)
        self.assertEqual(lib.t_flash_program_count(), flash_writes_before)

        lib.t_advance_ms(1999)
        lib.t_task(1)
        self.assertEqual(lib.t_flash_program_count(), flash_writes_before)

        lib.t_advance_ms(1)
        lib.t_task(1)
        self.assertEqual(lib.t_flash_program_count(), flash_writes_before + 1)

        # On a subsequent reconnect (not pairing mode), sm_request_pairing fires immediately.
        lib.t_inject_disconnect(0x0090, 0x13)
        req_reconn = lib.t_sm_req_pairing_calls()
        lib.t_inject_le_connect(0x0091)
        self.assertEqual(lib.t_sm_req_pairing_calls(), req_reconn + 1)

    def test_pairing_early_host_smp_cancels_deferred_security_request_and_disconnect_flushes_store(self) -> None:
        lib = load_fresh_lib()
        lib.t_flash_erase_all()
        self.assertEqual(lib.t_init(), 1)
        lib.t_hci_working()

        self.assertEqual(lib.t_start_pairing(6, b"mac-mini", 60), 0)
        lib.t_task(1)
        flash_writes_before = lib.t_flash_program_count()
        req_before = lib.t_sm_req_pairing_calls()

        lib.t_inject_le_connect(0x0092)
        lib.t_advance_ms(200)
        # Host initiates SMP early (e.g. after reading an encrypted HID report characteristic).
        lib.t_inject_pairing_started(0x0092)
        lib.t_advance_ms(500)
        self.assertEqual(lib.t_sm_req_pairing_calls(), req_before)

        lib.t_set_le_db_identity(0, 1, b"\xaa\xbb\xcc\xdd\xee\x07")
        lib.t_inject_just_works_req(0x0092)
        lib.t_inject_pairing_complete(0x0092, 0)
        lib.t_task(1)
        self.assertEqual(lib.t_flash_program_count(), flash_writes_before)

        # Disconnecting before the 2000 ms defer window expires flushes immediately.
        lib.t_inject_disconnect(0x0092, 0x13)
        lib.t_task(1)
        self.assertEqual(lib.t_flash_program_count(), flash_writes_before + 1)


if __name__ == "__main__":
    unittest.main()
