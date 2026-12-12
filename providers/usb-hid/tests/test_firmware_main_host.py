"""Host-side tests for firmware/main.c (POST /batch, /usb/enable, /keepawake,
/touch/*, /gamepad/*, named consumer keys, /status fields, the main-loop
queue drainer, and the shared touch/gamepad HID report descriptors).

The real main.c is compiled with the host C compiler against stubs in
tests/firmware_host/main_stubs/ (TinyUSB, lwIP, CYW43, BLE HID) and driven
through ctypes with a fake clock and fake USB/BLE hosts. Skipped when no C
compiler is available. No network or hardware is used.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROVIDER = HERE.parent
HARNESS = HERE / "firmware_host"
FIRMWARE = PROVIDER / "firmware"
CC = shutil.which(os.environ.get("CC", "cc")) or shutil.which("gcc") or shutil.which("clang")

sys.path.insert(0, str(PROVIDER / "scripts"))
sys.path.insert(0, str(HERE))
import hid_desc_util  # noqa: E402
import hidctl  # noqa: E402

EV_KBD, EV_REL, EV_ABS, EV_CONSUMER, EV_WAIT, EV_TOUCH, EV_GAMEPAD = 1, 2, 3, 4, 5, 6, 7
HID_FEATURE, HID_INPUT = 3, 1
TR_AUTO, TR_USB, TR_BLE = 0, 1, 2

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
    _lib_path = Path(_build_dir.name) / "main_harness.so"
    cmd = [
        CC, "-shared", "-fPIC", "-O1", "-g", "-std=gnu11", "-Wall", "-Wextra",
        "-Wno-unused-parameter", "-Wno-unused-function",
        f"-I{HARNESS / 'main_stubs'}", f"-I{FIRMWARE}",
        "-o", str(_lib_path), str(HARNESS / "main_harness.c"),
        str(HARNESS / "ota_harness.c"), str(FIRMWARE / "ota.c"),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError(f"harness build failed:\n{res.stderr}")
    own = [line for line in res.stderr.splitlines() if re.search(r"firmware/(main|ota)\.c:.*warning", line)]
    if own:
        raise AssertionError("firmware warnings:\n" + "\n".join(own))


def tearDownModule() -> None:
    if _build_dir is not None:
        _build_dir.cleanup()


def load_fresh_lib() -> ctypes.CDLL:
    """Load a private copy so main.c's static state starts clean."""
    global _lib_counter
    _lib_counter += 1
    copy = _lib_path.with_name(f"main_harness_{_lib_counter}.so")
    shutil.copyfile(_lib_path, copy)
    lib = ctypes.CDLL(str(copy))
    for name in ("t_resp", "t_queue_dump", "t_reports", "t_http_request"):
        getattr(lib, name).restype = ctypes.c_char_p
    lib.t_dispatch.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.t_http_request.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
    lib.t_ble_directed_step.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_int, ctypes.c_int]
    lib.t_run.argtypes = [ctypes.c_uint32]
    lib.t_advance_ms.argtypes = [ctypes.c_uint32]
    lib.t_set_now_ms.argtypes = [ctypes.c_uint32]
    lib.t_set_wifi_connected.argtypes = [ctypes.c_int]
    lib.t_set_ble_pairing.argtypes = [ctypes.c_int]
    lib.t_set_last_hid_activity_ms.argtypes = [ctypes.c_uint32]
    lib.t_set_slots_json.argtypes = [ctypes.c_char_p]
    lib.t_get_report.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    lib.t_desc.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    lib.t_pack_touch.argtypes = [ctypes.c_int] * 5 + [ctypes.c_char_p]
    lib.t_pack_gamepad.argtypes = [ctypes.c_int] * 6 + [ctypes.c_char_p]
    lib.t_init()
    return lib


class Firmware:
    def __init__(self) -> None:
        self.lib = load_fresh_lib()

    def call(self, method: str, path: str, body=None) -> tuple[int, dict]:
        raw = body if isinstance(body, str) else json.dumps(body if body is not None else {})
        code = self.lib.t_dispatch(method.encode(), path.encode(), raw.encode())
        return code, json.loads(self.lib.t_resp().decode())

    def post(self, path: str, body=None) -> tuple[int, dict]:
        return self.call("POST", path, body)

    def status(self) -> dict:
        code, st = self.call("GET", "/status")
        assert code == 200, st
        return st

    def queue(self) -> list[dict]:
        return json.loads(self.lib.t_queue_dump().decode())

    def reports(self) -> list[dict]:
        text = self.lib.t_reports().decode()
        return [json.loads(line) for line in text.splitlines() if line]

    def run(self, ms: int) -> None:
        self.lib.t_run(ms)

    def usb_up(self) -> None:
        self.lib.t_usb_enumerate()

    def http(self, raw: bytes, chunk: int = 0) -> tuple[int | None, dict | None]:
        """Feed raw request bytes to the lwIP HTTP server; (status, body) or
        (None, None) when nothing was sent yet."""
        out = self.lib.t_http_request(raw, len(raw), chunk).decode()
        if not out:
            return None, None
        head, _, body = out.partition("\r\n\r\n")
        return int(head.split(" ")[1]), json.loads(body)


TOKEN = "test-token-0123456789"


def http_request(method: str, path: str, body: bytes = b"", headers: dict | None = None,
                 content_length: int | None = None) -> bytes:
    lines = [f"{method} {path} HTTP/1.1", "Host: pico", f"Authorization: Bearer {TOKEN}"]
    if content_length is None:
        content_length = len(body)
    if content_length >= 0:
        lines.append(f"Content-Length: {content_length}")
    for k, v in (headers or {}).items():
        lines.append(f"{k}: {v}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


OTA_SHA256 = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p)


@OTA_SHA256
def host_sha256(data, size, digest) -> None:
    ctypes.memmove(digest, hashlib.sha256(ctypes.string_at(data, size)).digest(), 32)


def ota_image(size: int) -> bytes:
    image = bytearray(i % 251 for i in range(size))
    struct.pack_into("<2I", image, 0, 0x20082000, 0x10000081)
    struct.pack_into("<5I", image, 128, 0xFFFFDED3, 0x10210142, 0x1FF, 0, 0xAB123579)
    return bytes(image)


class OtaTests(unittest.TestCase):
    SLOT_A = 0x002000
    SLOT_B = 0x1FE000
    SLOT_SIZE = 0x1FC000

    def setup_ota(self, active=0, count=2, b_index=1, trial=False, buy_rc=0,
                  slot_a=None, slot_b=None, mapped=None) -> None:
        self.fw = Firmware()
        self.lib = self.fw.lib
        self.lib.t_ota_setup.argtypes = [ctypes.c_int] * 3 + [ctypes.c_uint32] * 3 + [ctypes.c_bool, ctypes.c_int]
        self.lib.t_ota_task.argtypes = [ctypes.c_bool]
        self.lib.t_ota_flash.argtypes = [ctypes.c_uint32]
        self.lib.t_ota_flash.restype = ctypes.c_void_p
        self.lib.t_ota_hash_callback.argtypes = [OTA_SHA256]
        self.lib.t_ota_hash_callback(host_sha256)
        a, b = slot_a or (2, 509), slot_b or (510, 1017)
        loc = lambda span: span[0] | (span[1] << 13)
        self.lib.t_ota_setup(count, active, b_index, loc(a), loc(b),
                             mapped if mapped is not None else (a, b)[max(0, active)][0] * 4096, trial, buy_rc)

    def status(self) -> dict:
        code, body = self.fw.call("GET", "/ota/status")
        self.assertEqual(code, 200)
        return body

    def flash(self, offset, length) -> bytes:
        return ctypes.string_at(self.lib.t_ota_flash(offset), length)

    def begin(self, image, sha256=None) -> tuple[int, dict]:
        sha256 = sha256 or hashlib.sha256(image).hexdigest()
        return self.fw.post("/ota/begin", {"size": len(image), "sha256": sha256})

    def chunk(self, image, offset=0) -> tuple[int, dict]:
        return self.fw.post("/ota/chunk", {"offset": offset, "data": base64.b64encode(image).decode()})

    def test_no_partition_table_supports_status_and_abort(self) -> None:
        self.setup_ota(count=0, active=-1)
        self.assertEqual(self.status(), {
            "ok": True, "partition_table": False, "active_partition": -1, "target_partition": -1,
            "target_offset": 0, "target_size": 0, "pending_buy": False, "bought": False,
            "state": "idle", "expected_size": 0, "received": 0, "written": 0, "expected_sha256": "", "error": "",
        })
        self.assertEqual(self.begin(ota_image(256))[0], 409)
        self.assertEqual(self.fw.post("/ota/abort")[0], 200)
        self.assertFalse(self.fw.status()["ota_ready"])

    def test_partitions_are_reversed_when_booted_from_slot_b(self) -> None:
        self.setup_ota(active=1)
        st = self.status()
        self.assertEqual((st["active_partition"], st["target_partition"]), (1, 0))
        self.assertEqual((st["target_offset"], st["target_size"]), (self.SLOT_A, self.SLOT_SIZE))
        self.assertTrue(self.fw.status()["ota_ready"])
        self.assertEqual(self.fw.status()["ota_active_partition"], 1)

    def test_bad_partition_layouts_never_authorize_flash(self) -> None:
        for kwargs in [
            {"slot_b": (510, 1020)},  # spills into the BLE slot store
            {"slot_b": (510, 1018)},  # reaches past the application region
            {"slot_b": (510, 8191)},  # extends beyond physical flash
            {"slot_b": (510, 509)},  # invalid start/end ordering
            {"slot_a": (1, 509)},  # overlaps the table
            {"slot_a": (2, 510)},  # overlaps the inactive slot
            {"mapped": self.SLOT_B},
            {"count": 3},
            {"b_index": -1},
        ]:
            with self.subTest(**kwargs):
                self.setup_ota(**kwargs)
                self.assertTrue(self.status()["partition_table"])
                self.assertEqual(self.status()["target_size"], 0)
                self.assertEqual(self.begin(ota_image(256))[0], 409)
                self.lib.t_ota_task(True)
                self.assertEqual(self.lib.t_ota_erases(), 0)

    def test_all_ota_routes_require_authentication(self) -> None:
        self.setup_ota()
        for route in ("status", "begin", "chunk", "commit", "abort"):
            request = http_request("GET" if route == "status" else "POST", f"/ota/{route}", b"{}")
            with self.subTest(route=route):
                code, body = self.fw.http(request.replace(TOKEN.encode(), b"bad-token"))
                self.assertEqual((code, body["error"]), (401, "unauthorized"))

    def test_strict_request_objects_and_begin_bounds(self) -> None:
        self.setup_ota()
        digest = "A" * 64
        for body in [
            {"size": 255, "sha256": digest}, {"size": self.SLOT_SIZE + 1, "sha256": digest},
            {"size": -1, "sha256": digest}, {"size": 256.0, "sha256": digest},
            {"size": 256, "sha256": digest + "a"}, {"size": 256, "sha256": "z" * 64},
            {"size": 256, "sha256": digest, "transport": "usb"}, {"size": 256},
            '{"size":256,"\\u0073ize":256,"sha256":"' + digest + '"}',
        ]:
            with self.subTest(body=body):
                self.assertEqual(self.fw.post("/ota/begin", body)[0], 400)
        self.assertEqual(self.begin(ota_image(256), digest)[0], 200)
        self.assertEqual(self.status()["expected_sha256"], "a" * 64)
        self.assertEqual(self.fw.post("/ota/chunk", {"offset": 0, "data": "YQ==", "x": 1})[0], 400)
        self.assertEqual(self.fw.post("/ota/commit", {"x": 1})[0], 400)
        self.assertEqual(self.fw.post("/ota/abort", "[]")[0], 400)
        self.assertEqual(self.status()["received"], 0)

    def test_bad_base64_size_and_offsets_leave_transfer_retryable(self) -> None:
        self.setup_ota()
        image = ota_image(256)
        self.begin(image)
        for data in ("", "QQ", "QQ=A", "Q!==", "QR==", "QUJ=", "QQ==\n", "_w==", "\0", "A" * 5464):
            with self.subTest(data=data[:12]):
                self.assertEqual(self.fw.post("/ota/chunk", {"offset": 0, "data": data})[0], 400)
        self.assertEqual(self.chunk(b"x", 1)[0], 400)
        self.assertEqual(self.chunk(image + b"x")[0], 400)
        self.assertEqual(self.status()["received"], 0)
        self.assertEqual(self.chunk(image[:1])[0], 200)
        self.assertEqual(self.chunk(image[1:], 1)[0], 200)
        self.lib.t_ota_task(False)
        self.assertEqual(self.status()["state"], "ready")

    def test_stream_crosses_sectors_with_busy_retry_and_preserves_storage(self) -> None:
        self.setup_ota()
        image = ota_image(9000)
        self.assertEqual(self.begin(image)[0], 200)
        self.assertEqual(self.chunk(image[:3201])[0], 200)
        self.lib.t_ota_task(True)
        self.assertEqual(self.lib.t_ota_erases(), 0)
        self.assertEqual(self.fw.post("/ota/commit")[0], 409)

        self.assertEqual(self.chunk(image[3201:7297], 3201)[0], 200)
        self.assertEqual(self.status()["state"], "writing")
        self.assertEqual(self.chunk(image[7297:], 7297), (409, {"ok": False, "error": "ota write busy"}))
        self.lib.t_ota_task(True)
        self.assertEqual(self.lib.t_ota_erases(), 1)
        self.assertEqual(self.lib.t_ota_writes(), 0)
        self.assertEqual(self.flash(self.SLOT_B, 4096), b"\xff" * 4096)

        self.assertEqual(self.chunk(image[7297:], 7297)[0], 200)
        self.lib.t_ota_task(True)
        self.assertEqual(self.status()["written"], 4096)
        self.assertEqual(self.fw.post("/ota/commit"), (409, {"ok": False, "error": "ota write busy"}))
        self.lib.t_ota_task(True)
        self.assertEqual(self.status()["state"], "ready")
        self.assertEqual(self.status()["written"], len(image))
        staged = bytearray(image)
        staged[135] |= 0x80
        self.assertEqual(self.flash(self.SLOT_B, 12288), staged + b"\xff" * (12288 - len(image)))
        self.assertEqual(self.flash(self.SLOT_A, 4096), b"\xa5" * 4096)
        self.assertEqual(self.flash(0x3FA000, 0x6000), b"\xa5" * 0x6000)

        self.assertEqual(self.fw.post("/ota/commit"), (200, {"ok": True, "rebooting": "ota", "target_partition": 1}))
        self.assertEqual(self.fw.post("/ota/abort")[0], 409)
        self.assertEqual(self.fw.post("/reboot/bootsel")[0], 409)
        self.lib.t_advance_ms(149)
        self.lib.t_ota_task(True)
        self.assertEqual(self.lib.t_ota_reboots(), 0)
        self.lib.t_advance_ms(1)
        self.lib.t_ota_task(True)
        self.assertEqual(self.lib.t_ota_reboots(), 1)
        self.assertEqual(self.lib.t_ota_reboot_flags(), 0x104)
        self.assertEqual(self.lib.t_ota_reboot_delay(), 100)
        self.assertEqual(self.lib.t_ota_reboot_address(), 0x10000000 + self.SLOT_B)

    def test_abort_cancels_pending_work_and_allows_restart(self) -> None:
        self.setup_ota()
        image = ota_image(4096)
        self.begin(image)
        self.chunk(image)
        self.assertEqual(self.fw.post("/ota/abort")[0], 200)
        self.lib.t_ota_task(False)
        self.assertEqual(self.lib.t_ota_erases(), 0)
        self.assertEqual(self.status()["state"], "idle")
        self.assertEqual(self.status()["expected_sha256"], "")
        self.assertEqual(self.begin(image)[0], 200)
        self.assertEqual(self.chunk(image)[0], 200)
        self.lib.t_ota_cancel_at_flash()
        self.lib.t_ota_task(False)
        self.assertEqual(self.status()["state"], "idle")
        self.assertEqual(self.status()["received"], 0)
        self.assertEqual(self.fw.post("/ota/commit")[0], 409)

    def test_digest_mismatch_never_publishes_boot_sector(self) -> None:
        self.setup_ota()
        image = ota_image(256)
        self.begin(image, "0" * 64)
        self.chunk(image)
        self.lib.t_ota_task(True)
        self.assertEqual(self.status()["state"], "error")
        self.assertEqual(self.fw.post("/ota/commit"), (400, {"ok": False, "error": "OTA SHA-256 mismatch"}))
        self.assertEqual(self.lib.t_ota_writes(), 0)

    def test_invalid_header_is_rejected_before_erase(self) -> None:
        for offset, value in [(0, 0), (4, 0x10000080), (128, 0), (132, 0x11010142), (144, 0)]:
            with self.subTest(offset=offset):
                self.setup_ota()
                image = bytearray(ota_image(256))
                struct.pack_into("<I", image, offset, value)
                self.begin(image)
                self.chunk(image)
                self.lib.t_ota_task(True)
                code, body = self.fw.post("/ota/commit")
                self.assertEqual(code, 400)
                self.assertIn("IMAGE_DEF", body["error"])
                self.assertEqual(self.lib.t_ota_erases(), 0)

    def test_flash_readback_failure_blocks_commit(self) -> None:
        self.setup_ota()
        image = ota_image(256)
        self.begin(image)
        self.chunk(image)
        self.lib.t_ota_corrupt_at_flash()
        self.lib.t_ota_task(True)
        self.assertEqual(self.status()["state"], "error")
        self.assertIn("verify failed", self.fw.post("/ota/commit")[1]["error"])

    def test_picobin_linked_trailer_must_close_loop_without_another_image(self) -> None:
        for item, should_pass in ((0x1FE, True), (0x10210142, False)):
            with self.subTest(item=item):
                self.setup_ota()
                image = bytearray(ota_image(5120))
                struct.pack_into("<I", image, 140, 5000 - 128)
                struct.pack_into("<5I", image, 5000, 0xFFFFDED3, item, 0x1FF,
                                 (128 - 5000) & 0xFFFFFFFF, 0xAB123579)
                self.begin(image)
                self.chunk(image[:4096])
                self.lib.t_ota_task(True)
                self.chunk(image[4096:], 4096)
                self.lib.t_ota_task(True)
                self.assertEqual(self.fw.post("/ota/commit")[0], 200 if should_pass else 400)
                if not should_pass:
                    self.assertEqual(self.flash(self.SLOT_B, 4096), b"\xff" * 4096)

    def test_trial_is_bought_once_and_only_after_wifi(self) -> None:
        self.setup_ota(active=1, trial=True)
        self.assertTrue(self.status()["pending_buy"])
        self.assertTrue(self.fw.status()["ota_pending_buy"])
        self.assertEqual(self.begin(ota_image(256))[0], 409)
        self.lib.t_ota_task(False)
        self.assertEqual(self.lib.t_ota_buys(), 0)
        self.lib.t_ota_task(True)
        self.lib.t_ota_task(True)
        self.assertEqual(self.lib.t_ota_buys(), 1)
        self.assertTrue(self.status()["bought"])
        self.assertFalse(self.status()["pending_buy"])
        self.assertTrue(self.fw.status()["ota_ready"])

    def test_failed_buy_requests_normal_rollback_boot(self) -> None:
        self.setup_ota(active=1, trial=True, buy_rc=-1)
        self.lib.t_ota_task(True)
        st = self.status()
        self.assertTrue(st["pending_buy"])
        self.assertFalse(st["bought"])
        self.assertEqual(st["state"], "error")
        self.assertEqual(self.lib.t_ota_reboot_flags(), 0x100)
        self.assertEqual(self.lib.t_ota_reboot_address(), 0)

    def test_failed_buy_is_not_retried_when_reboot_returns(self) -> None:
        self.setup_ota(active=1, trial=True, buy_rc=-1)
        self.lib.t_ota_task(True)
        self.assertEqual((self.lib.t_ota_buys(), self.lib.t_ota_reboots()), (1, 1))
        self.lib.t_ota_task(True)
        self.lib.t_ota_task(True)
        self.assertEqual((self.lib.t_ota_buys(), self.lib.t_ota_reboots()), (1, 1))
        self.assertTrue(self.status()["pending_buy"])
        self.assertEqual(self.status()["error"], "OTA explicit buy failed")

    def test_init_loads_partition_table_before_querying_it(self) -> None:
        self.setup_ota()
        self.lib.t_ota_queried_before_load.restype = ctypes.c_bool
        self.assertEqual(self.lib.t_ota_table_loads(), 1)
        self.assertFalse(self.lib.t_ota_queried_before_load())
        self.assertEqual(self.status()["target_partition"], 1)

    def test_wifi_hint_passes_active_ssid_hash_across_trial_reboot(self) -> None:
        self.setup_ota()
        self.lib.t_ota_task_ssid.argtypes = [ctypes.c_bool, ctypes.c_char_p]
        self.lib.t_ota_ssid_hint.argtypes = [ctypes.c_char_p]
        self.lib.t_ota_ssid_hint.restype = ctypes.c_uint32
        self.lib.t_ota_boot_wifi_hint.restype = ctypes.c_uint32
        self.lib.t_ota_reboot_param1.restype = ctypes.c_uint32
        self.lib.t_ota_setup_hint.argtypes = [ctypes.c_int] * 3 + [ctypes.c_uint32] * 3 + [
            ctypes.c_bool, ctypes.c_int, ctypes.c_uint32
        ]

        self.assertEqual(self.lib.t_ota_ssid_hint(None), 0)
        self.assertEqual(self.lib.t_ota_ssid_hint(b""), 0)
        hint = self.lib.t_ota_ssid_hint(b"OfficeWiFi")
        self.assertEqual(hint & 0xFF000000, 0x57000000)
        self.assertNotEqual(hint, self.lib.t_ota_ssid_hint(b"HomeWiFi"))

        image = ota_image(256)
        self.begin(image)
        self.chunk(image)
        self.lib.t_ota_task_ssid(True, b"OfficeWiFi")
        self.assertEqual(self.fw.post("/ota/commit")[0], 200)
        self.lib.t_advance_ms(150)
        self.lib.t_ota_task_ssid(False, b"")
        self.assertEqual(self.lib.t_ota_reboots(), 1)
        self.assertEqual(self.lib.t_ota_reboot_param1(), hint)

        loc = lambda span: span[0] | (span[1] << 13)
        # Valid tagged hint is exposed on trial boot, ignored on normal boot or untagged param1.
        self.lib.t_ota_setup_hint(2, 1, 1, loc((2, 509)), loc((510, 1017)), self.SLOT_B, True, 0, hint)
        self.assertEqual(self.lib.t_ota_boot_wifi_hint(), hint)
        self.lib.t_ota_setup_hint(2, 1, 1, loc((2, 509)), loc((510, 1017)), self.SLOT_B, False, 0, hint)
        self.assertEqual(self.lib.t_ota_boot_wifi_hint(), 0)
        self.lib.t_ota_setup_hint(2, 1, 1, loc((2, 509)), loc((510, 1017)), self.SLOT_B, True, 0, 0x12345678)
        self.assertEqual(self.lib.t_ota_boot_wifi_hint(), 0)

    def test_ble_bond_ops_blocked_while_ota_trial_pending_buy(self) -> None:
        self.setup_ota(active=1, trial=True)
        self.assertTrue(self.status()["pending_buy"])

        expected_err = "BLE bond changes are blocked until OTA trial is confirmed"
        code, res = self.fw.post("/ble/pair", {"slot": 0, "name": "trial-host"})
        self.assertEqual((code, res), (409, {"ok": False, "error": expected_err}))
        code, res = self.fw.post("/ble/forget", {"slot": 0})
        self.assertEqual((code, res), (409, {"ok": False, "error": expected_err}))
        code, res = self.fw.post("/ble/profile", {"slot": 0, "profile": "desktop"})
        self.assertEqual((code, res), (409, {"ok": False, "error": "BLE slot changes are blocked until OTA trial is confirmed"}))

        # Non-bond-mutating BLE endpoints remain allowed during trial boot.
        code, res = self.fw.post("/ble/select", {"slot": 0})
        self.assertEqual((code, res["ok"]), (200, True))
        code, res = self.fw.post("/ble/disconnect", {})
        self.assertEqual((code, res["ok"]), (200, True))

        # Once the trial partition is bought, /ble/pair, /ble/profile, and /ble/forget are unblocked.
        self.lib.t_ota_task(True)
        self.assertFalse(self.status()["pending_buy"])
        code, res = self.fw.post("/ble/profile", {"slot": 0, "profile": "desktop"})
        self.assertEqual((code, res["ok"], res["profile"]), (200, True, "desktop"))
        code, res = self.fw.post("/ble/pair", {"slot": 0, "name": "trial-host"})
        self.assertEqual((code, res["ok"]), (200, True))
        code, res = self.fw.post("/ble/forget", {"slot": 0})
        self.assertEqual((code, res["ok"]), (200, True))

        # Main loop wires !ota_status()->pending_buy into ble_hid_task() and
        # initializes the flash store independently of BLE radio init.
        src = (FIRMWARE / "main.c").read_text(encoding="utf-8")
        self.assertIn("ble_hid_store_init();", src)
        self.assertIn("ble_hid_task(!ota_status()->pending_buy);", src)
        btstack_cfg = (FIRMWARE / "btstack_config.h").read_text(encoding="utf-8")
        self.assertIn("#define NVN_NUM_GATT_SERVER_CCC 96", btstack_cfg)


class BatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def test_mixed_batch_enqueues_and_reports_in_order(self) -> None:
        steps = [
            {"op": "key", "key": 0x04},
            {"op": "type", "text": "Hi", "delay_ms": 4},
            {"op": "wait", "ms": 100},
            {"op": "consumer", "key": "vol_up"},
            {"op": "mouse_move", "dx": 300, "dy": -5},
            {"op": "mouse_click", "button": 2},
            {"op": "mouse_scroll", "dy": -3, "dx": 1},
            {"op": "mouse_abs", "x": 100, "y": 200, "click": True},
        ]
        code, res = self.fw.post("/batch", {"steps": steps})
        self.assertEqual(code, 200, res)
        self.assertEqual(res, {"ok": True, "steps": 8, "events": 18, "wait_ms": 100, "usb": True, "ble": False})
        self.assertEqual(self.fw.lib.t_queue_count(), 18)
        self.fw.run(2000)
        reps = self.fw.reports()
        kinds = [r["kind"] for r in reps]
        self.assertEqual(kinds, ["kbd"] * 6 + ["consumer"] * 2 + ["rel"] * 6 + ["abs"] * 3)
        self.assertEqual(reps[0]["keys"][0], 0x04)
        self.assertEqual((reps[2]["mods"], reps[2]["keys"][0]), (0x02, 0x0B))  # 'H'
        self.assertEqual(reps[6]["usage"], 0x00E9)
        self.assertEqual([r["dx"] for r in reps[8:11]], [127, 127, 46])
        self.assertEqual(reps[11]["buttons"], 2)
        self.assertEqual((reps[13]["wheel"], reps[13]["pan"]), (-3, 1))
        self.assertEqual([(r["x"], r["y"], r["buttons"]) for r in reps[14:]],
                         [(100, 200, 0), (100, 200, 1), (100, 200, 0)])
        self.assertTrue(all(r["t"] == "usb" for r in reps))
        self.assertEqual(self.fw.status()["events_sent"], 17)  # the wait sends no report

    def test_invalid_step_rejects_whole_batch(self) -> None:
        steps = [{"op": "key", "key": 4}, {"op": "type", "text": "ok"}, {"op": "mouse_move", "dx": "far"}]
        code, res = self.fw.post("/batch", {"steps": steps})
        self.assertEqual(code, 400)
        self.assertEqual(res["step"], 2)
        self.assertIn("steps[2]: dx must be an integer", res["error"])
        self.assertEqual(self.fw.lib.t_queue_count(), 0)

    def test_validation_errors(self) -> None:
        cases = [
            ({}, "missing steps array"),
            ({"steps": []}, "steps is empty"),
            ({"steps": {"op": "key"}}, "missing steps array"),
            ({"transport": "wifi", "steps": [{"op": "wait", "ms": 1}]}, "invalid transport"),
            ({"steps": [{"op": "jump"}]}, "unknown op"),
            ({"steps": [{"ms": 5}]}, "missing op"),
            ({"steps": [5]}, "step must be an object"),
            ({"steps": [{"op": "wait"}]}, "missing ms"),
            ({"steps": [{"op": "wait", "ms": 5001}]}, "ms out of range (0..5000)"),
            ({"steps": [{"op": "wait", "ms": -1}]}, "ms out of range"),
            ({"steps": [{"op": "wait", "ms": 5000}] * 6 + [{"op": "wait", "ms": 1}]}, "total wait exceeds 30000"),
            ({"steps": [{"op": "wait", "ms": 0}] * 65}, "too many steps (max 64)"),
            ({"steps": [{"op": "key"}]}, "needs key, keys or modifiers"),
            ({"steps": [{"op": "key", "key": "a"}]}, "key must be a HID keycode"),
            ({"steps": [{"op": "key", "key": 4, "keys": [5]}]}, "use key or keys"),
            ({"steps": [{"op": "key", "keys": [1, 2, 3, 4, 5, 6, 7]}]}, "keys must be 0-6 keycodes"),
            ({"steps": [{"op": "key", "keys": [4, 256]}]}, "keys must be 0-6 keycodes"),
            ({"steps": [{"op": "key", "key": 4, "action": "hold"}]}, "action must be tap, down or up"),
            ({"steps": [{"op": "key", "key": 4, "hold_ms": 1}]}, "hold_ms out of range"),
            ({"steps": [{"op": "type"}]}, "missing text"),
            ({"steps": [{"op": "type", "text": "x" * 513}]}, "text longer than 512"),
            ({"steps": [{"op": "type", "text": "café"}]}, "text must be US-ASCII"),
            ({"steps": [{"op": "type", "text": "a\u0001"}]}, "cannot be typed"),
            ({"steps": [{"op": "mouse_move", "dx": 9000}]}, "dx out of range"),
            ({"steps": [{"op": "mouse_click", "count": 4}]}, "count out of range"),
            ({"steps": [{"op": "mouse_abs", "x": 40000}]}, "x out of range"),
            ({"steps": [{"op": "mouse_abs", "click": "yes"}]}, "click must be true or false"),
            ({"steps": [{"op": "mouse_scroll", "dy": 200}]}, "dy out of range"),
            ({"steps": [{"op": "consumer"}]}, "missing usage or key"),
            ({"steps": [{"op": "consumer", "key": "warp"}]}, "unknown consumer key"),
            ({"steps": [{"op": "consumer", "usage": 0x400}]}, "usage out of range"),
            ({"steps": [{"op": "key", "key": 4, "transport": "serial"}]}, "invalid transport"),
            ({"steps": [{"op": "mouse_abs", "x": 1, "y": 1, "transport": "ble"}]},
             "absolute mouse requires usb transport"),
        ]
        for body, error in cases:
            with self.subTest(body=json.dumps(body)[:80]):
                code, res = self.fw.post("/batch", body)
                self.assertEqual(code, 400, res)
                self.assertIn(error, res["error"])
                self.assertEqual(self.fw.lib.t_queue_count(), 0)

    def test_malformed_json_rejected(self) -> None:
        for raw in ('{"steps": [{"op": "wait", "ms": 1}', '{"steps": [{"op": "wait", "ms": 1},]}',
                    '{"steps": [{"op": "wait", "ms": 1} {"op": "wait", "ms": 1}]}', "not json"):
            with self.subTest(raw=raw):
                code, res = self.fw.post("/batch", raw)
                self.assertEqual(code, 400, res)
                self.assertEqual(self.fw.lib.t_queue_count(), 0)

    def test_unavailable_transport_is_409_and_atomic(self) -> None:
        code, res = self.fw.post("/batch", {"steps": [{"op": "key", "key": 4},
                                                      {"op": "key", "key": 5, "transport": "ble"}]})
        self.assertEqual(code, 409)
        self.assertEqual(res["step"], 1)
        self.assertIn("ble not connected", res["error"])
        self.assertEqual(self.fw.lib.t_queue_count(), 0)
        self.fw.lib.t_usb_unplug()
        code, res = self.fw.post("/batch", {"steps": [{"op": "mouse_abs", "x": 1, "y": 1}]})
        self.assertEqual(code, 409)
        self.assertIn("usb not mounted", res["error"])

    def test_queue_capacity_is_checked_before_enqueueing(self) -> None:
        code, _ = self.fw.post("/kbd/type", {"text": "a" * 200})
        self.assertEqual(code, 200)
        before = self.fw.lib.t_queue_count()
        code, res = self.fw.post("/batch", {"steps": [{"op": "type", "text": "b" * 100}] * 2})
        self.assertEqual(code, 429)
        self.assertEqual(res["error"], "queue full")
        self.assertEqual(res["events"], 400)
        self.assertEqual(self.fw.lib.t_queue_count(), before)

    def test_transport_default_and_per_step_override(self) -> None:
        self.fw.lib.t_set_ble(1)
        code, res = self.fw.post("/batch", {"transport": "ble", "steps": [
            {"op": "key", "key": 4},
            {"op": "key", "key": 5, "transport": "usb"},
            {"op": "consumer", "usage": 0xE2},
        ]})
        self.assertEqual(code, 200, res)
        self.assertTrue(res["usb"] and res["ble"])
        self.assertEqual([e["tr"] for e in self.fw.queue()], [TR_BLE, TR_BLE, TR_USB, TR_USB, TR_BLE, TR_BLE])

    def test_step_transport_does_not_leak_into_batch_default(self) -> None:
        # json_member reads only the top-level "transport"; a step's value must
        # not become the default for later steps.
        self.fw.lib.t_set_ble(1)
        code, res = self.fw.post("/batch", {"steps": [{"op": "key", "key": 4, "transport": "ble"},
                                                      {"op": "key", "key": 5}]})
        self.assertEqual(code, 200, res)
        self.assertEqual([e["tr"] for e in self.fw.queue()], [TR_BLE, TR_BLE, TR_USB, TR_USB])

    def test_wait_holds_the_queue(self) -> None:
        code, _ = self.fw.post("/batch", {"steps": [{"op": "key", "key": 4}, {"op": "wait", "ms": 500},
                                                    {"op": "key", "key": 5}]})
        self.assertEqual(code, 200)
        self.fw.run(400)
        self.assertEqual(len(self.fw.reports()), 2)
        self.fw.run(300)
        self.assertEqual(len(self.fw.reports()), 4)

    def test_key_actions_and_modifiers(self) -> None:
        code, res = self.fw.post("/batch", {"steps": [
            {"op": "key", "modifiers": 2, "action": "down"},
            {"op": "mouse_click"},
            {"op": "key", "action": "up"},
            {"op": "key", "modifiers": 8, "keys": [0x2C]},
        ]})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["events"], 1 + 2 + 1 + 2)
        q = self.fw.queue()
        self.assertEqual((q[0]["type"], q[0]["a"]), (EV_KBD, 2))
        self.assertEqual((q[3]["type"], q[3]["a"], q[3]["keys"][0]), (EV_KBD, 0, 0))
        self.assertEqual((q[4]["a"], q[4]["keys"][0]), (8, 0x2C))

    def test_hidctl_normalized_batch_is_accepted(self) -> None:
        body = hidctl.normalize_batch({"steps": [
            {"op": "key", "key": "cmd+space"},
            {"op": "type", "text": "terminal\n"},
            {"op": "consumer", "key": "brightness_down"},
            {"op": "mouse_abs", "x": 0.5, "y": 0.5, "norm": True, "click": True, "button": "right"},
            {"op": "mouse_click", "button": "middle", "count": 2},
        ]}, transport="usb")
        code, res = self.fw.post("/batch", json.dumps(body, separators=(",", ":")))
        self.assertEqual(code, 200, res)
        self.assertEqual(res["events"], 2 + 18 + 2 + 3 + 4)

    def test_step_byte_limit_matches_hidctl(self) -> None:
        fits = {"steps": [{"op": "type", "text": "\n" * 488 + "a" * 24}]}  # 1023-byte step
        # hidctl now refuses it up front: 1024 events never fit the queue.
        with self.assertRaisesRegex(ValueError, "expands to 1024 HID events"):
            hidctl.normalize_batch(fits)
        raw = json.dumps(fits, separators=(",", ":"))
        code, res = self.fw.post("/batch", raw)
        self.assertEqual((code, res["error"], res["events"], res["free"]), (429, "queue full", 1024, 511), res)
        over = {"steps": [{"op": "type", "text": "\n" * 489 + "a" * 23}]}
        code, res = self.fw.post("/batch", json.dumps(over, separators=(",", ":")))
        self.assertEqual(code, 400, res)
        self.assertIn(f"step larger than {hidctl.BATCH_STEP_MAX_BYTES} bytes", res["error"])

    def test_8kb_batch_fits(self) -> None:
        steps = [{"op": "mouse_move", "dx": 1, "dy": 1, "wheel": 0, "pan": 0}] * 64
        body = json.dumps({"transport": "usb", "steps": steps}, indent=1)
        while len(body) < 8192:
            body = body.replace('"op"', ' "op"', 1)
            body = body.replace("}", "  }", 64)
        self.assertGreaterEqual(len(body), 8192)
        code, res = self.fw.post("/batch", body)
        self.assertEqual(code, 200, res)
        self.assertEqual(res["steps"], 64)


class ConsumerKeyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def test_named_keys(self) -> None:
        for name, usage in hidctl.CONSUMER_USAGES.items():
            with self.subTest(name=name):
                code, res = self.fw.post("/consumer/key", {"key": name})
                self.assertEqual(code, 200, res)
                self.assertEqual(res["usage"], usage)
        code, res = self.fw.post("/consumer/key", {"key": "Brightness-Up"})
        self.assertEqual(res["usage"], 0x006F)

    def test_usage_and_errors(self) -> None:
        self.assertEqual(self.fw.post("/consumer/key", {"usage": 0x223})[1]["usage"], 0x223)
        for body, err in (({}, "missing usage or key"), ({"key": "warp"}, "unknown consumer key"),
                          ({"usage": 0}, "usage out of range"), ({"usage": "x"}, "usage must be an integer")):
            code, res = self.fw.post("/consumer/key", body)
            self.assertEqual(code, 400)
            self.assertEqual(res["error"], err)

    def test_firmware_table_matches_hidctl(self) -> None:
        src = (FIRMWARE / "main.c").read_text(encoding="utf-8")
        block = src.split("static const consumer_name_t consumer_names[] = {", 1)[1].split("};", 1)[0]
        table = {name: int(usage, 16) for name, usage in re.findall(r'\{"(\w+)", (0x[0-9A-Fa-f]+)\}', block)}
        self.assertEqual(table, hidctl.CONSUMER_USAGES)
        required = {"vol_up": 0xE9, "vol_down": 0xEA, "mute": 0xE2, "play_pause": 0xCD, "next": 0xB5,
                    "prev": 0xB6, "stop": 0xB7, "home": 0x223, "back": 0x224, "menu": 0x40, "power": 0x30,
                    "sleep": 0x32, "search": 0x221, "captions": 0x61, "brightness_up": 0x6F,
                    "brightness_down": 0x70}
        for name, usage in required.items():
            self.assertEqual(table[name], usage, name)


class UsbDetachTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def test_detach_drops_usb_events_releases_and_disconnects(self) -> None:
        self.fw.lib.t_set_ble(1)
        self.fw.post("/kbd/type", {"text": "usb", "transport": "usb"})
        self.fw.post("/kbd/type", {"text": "b", "transport": "ble"})
        code, res = self.fw.post("/usb/enable", {"enabled": False})
        self.assertEqual(code, 200)
        self.assertEqual(res, {"ok": True, "usb_enabled": False, "dropped": 6})
        self.assertEqual([e["tr"] for e in self.fw.queue()], [TR_BLE, TR_BLE])
        st = self.fw.status()
        self.assertFalse(st["usb_enabled"])
        self.assertFalse(st["usb_mounted"])
        self.fw.run(100)
        usb = [r for r in self.fw.reports() if r["t"] == "usb"]
        # All-released keyboard, mouse and consumer reports, no absolute move.
        self.assertEqual([r["kind"] for r in usb], ["kbd", "rel", "consumer"])
        self.assertTrue(all(not any(r.get("keys", [])) and not r.get("buttons") and not r.get("usage")
                            for r in usb))
        self.assertEqual(self.fw.lib.t_usb_pullup(), 0)
        self.assertEqual(self.fw.lib.t_usb_disconnects(), 1)
        ble = [r for r in self.fw.reports() if r["t"] == "ble"]
        self.assertEqual(len(ble), 2)

    def test_auto_routes_to_ble_and_usb_requests_fail_while_disabled(self) -> None:
        self.fw.lib.t_set_ble(1)
        self.fw.post("/usb/enable", {"enabled": False})
        self.fw.run(50)
        code, res = self.fw.post("/kbd/type", {"text": "x"})
        self.assertEqual((code, res["transport"]), (200, "ble"))
        code, res = self.fw.post("/kbd/key", {"keys": [4], "transport": "usb"})
        self.assertEqual((code, res["error"]), (409, "usb disabled (POST /usb/enable)"))
        code, res = self.fw.post("/mouse/abs", {"x": 1, "y": 1})
        self.assertEqual((code, res["error"]), (409, "absolute mouse requires usb transport (usb disabled)"))
        self.fw.lib.t_set_ble(0)
        code, res = self.fw.post("/kbd/type", {"text": "x"})
        self.assertEqual((code, res["error"]), (409, "no hid transport (usb disabled, ble not connected)"))

    def test_reenable_waits_for_fresh_enumeration(self) -> None:
        self.fw.post("/usb/enable", {"enabled": False})
        self.fw.run(50)
        self.assertEqual(self.fw.lib.t_usb_pullup(), 0)
        code, res = self.fw.post("/usb/enable", {"enabled": True})
        self.assertEqual(res, {"ok": True, "usb_enabled": True, "dropped": 0})
        self.fw.run(5)
        self.assertEqual(self.fw.lib.t_usb_pullup(), 1)
        self.assertEqual(self.fw.lib.t_usb_connects(), 1)
        # TinyUSB's stale mounted state is not trusted until the host re-enumerates.
        self.assertEqual(self.fw.lib.t_usb_ready(), 0)
        self.fw.usb_up()
        self.assertEqual(self.fw.lib.t_usb_ready(), 1)
        self.assertTrue(self.fw.status()["usb_mounted"])

    def test_held_button_released_on_absolute_interface(self) -> None:
        self.fw.post("/mouse/abs", {"x": 50, "y": 60, "buttons": 1})
        self.fw.run(50)
        self.fw.lib.t_clear_reports()
        self.fw.post("/usb/enable", {"enabled": False})
        self.fw.run(50)
        abs_reports = [r for r in self.fw.reports() if r["kind"] == "abs"]
        self.assertEqual(abs_reports, [{"t": "usb", "kind": "abs", "buttons": 0, "x": 50, "y": 60,
                                        "wheel": 0, "pan": 0}])

    def test_suspended_host_detaches_without_reports(self) -> None:
        self.fw.lib.t_set_usb_suspended(1)
        self.fw.post("/usb/enable", {"enabled": False})
        self.fw.run(5)
        self.assertEqual(self.fw.reports(), [])
        self.assertEqual(self.fw.lib.t_usb_pullup(), 0)

    def test_busy_endpoint_detaches_after_deadline(self) -> None:
        self.fw.lib.t_set_usb_ready(0)
        self.fw.post("/usb/enable", {"enabled": False})
        self.fw.run(100)
        self.assertEqual(self.fw.lib.t_usb_pullup(), 1)
        self.fw.run(100)
        self.assertEqual(self.fw.lib.t_usb_pullup(), 0)

    def test_missing_enabled_is_400(self) -> None:
        for body in ({}, {"enabled": "no"}, {"enabled": 0}):
            code, res = self.fw.post("/usb/enable", body)
            self.assertEqual(code, 400)
            self.assertIn("missing enabled", res["error"])
        self.assertTrue(self.fw.status()["usb_enabled"])


class KeepAwakeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def test_nudges_after_idle_interval_with_zero_drift(self) -> None:
        code, res = self.fw.post("/keepawake", {"enabled": True, "interval_s": 5})
        self.assertEqual(code, 200)
        self.assertEqual(res, {"ok": True, "keepawake_enabled": True, "keepawake_interval_s": 5,
                               "keepawake_transport": "auto", "keepawake_nudges": 0})
        self.fw.run(4900)
        self.assertEqual(self.fw.reports(), [])
        self.fw.run(300)
        reps = self.fw.reports()
        self.assertEqual([(r["kind"], r["dx"], r["dy"]) for r in reps], [("rel", 1, 0), ("rel", -1, 0)])
        st = self.fw.status()
        self.assertEqual(st["keepawake_nudges"], 2)
        self.assertEqual(st["events_sent"], 0)
        self.assertEqual(self.fw.lib.t_lock_depth(), 0)
        self.fw.run(5000)
        self.assertEqual(len(self.fw.reports()), 4)

    def test_real_input_postpones_nudge(self) -> None:
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5})
        self.fw.run(4000)
        self.fw.post("/kbd/key", {"keys": [4]})
        self.fw.run(4000)
        self.assertEqual([r["kind"] for r in self.fw.reports()], ["kbd", "kbd"])
        self.fw.run(1500)
        self.assertEqual([r["kind"] for r in self.fw.reports()], ["kbd", "kbd", "rel", "rel"])

    def test_requires_ready_transport(self) -> None:
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5, "transport": "ble"})
        self.fw.run(6000)
        self.assertEqual(self.fw.reports(), [])
        self.fw.lib.t_set_ble(1)
        self.fw.run(100)
        self.assertEqual([r["t"] for r in self.fw.reports()], ["ble", "ble"])

    def test_suspended_usb_host_is_not_woken(self) -> None:
        self.fw.lib.t_set_usb_suspended(1)
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5, "transport": "usb"})
        self.fw.run(6000)
        self.assertEqual(self.fw.reports(), [])
        self.assertEqual(self.fw.lib.t_queue_count(), 0)

    def test_disable_and_validation(self) -> None:
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5})
        code, res = self.fw.post("/keepawake", {"enabled": False})
        self.assertEqual((code, res["keepawake_enabled"], res["keepawake_interval_s"]), (200, False, 5))
        self.fw.run(6000)
        self.assertEqual(self.fw.reports(), [])
        for body, err in (({}, "missing enabled"), ({"enabled": True, "interval_s": 4}, "interval_s must be 5-3600"),
                          ({"enabled": True, "interval_s": 3601}, "interval_s"),
                          ({"enabled": True, "transport": "wifi"}, "invalid transport")):
            code, res = self.fw.post("/keepawake", body)
            self.assertEqual(code, 400, body)
            self.assertIn(err, res["error"])
        st = self.fw.status()
        self.assertEqual((st["keepawake_enabled"], st["keepawake_interval_s"], st["keepawake_transport"]),
                         (False, 5, "auto"))


class StatusTests(unittest.TestCase):
    def test_status_has_m6_fields(self) -> None:
        fw = Firmware()
        st = fw.status()
        self.assertEqual(st["version"], "0.9.2")
        self.assertEqual((st["touch_down"], st["gamepad_active"]), (False, False))
        for key, value in (("usb_enabled", True), ("ble_adv_mode", "undirected"), ("ble_connect_count", 2),
                           ("ble_last_connected_ms", 1234), ("ble_last_disconnect_reason", 0x13),
                           ("keepawake_enabled", False), ("keepawake_interval_s", 60),
                           ("keepawake_transport", "auto"), ("keepawake_nudges", 0),
                           ("led_mode", "auto")):
            self.assertEqual(st[key], value, key)
        self.assertIsInstance(st["led_on"], bool)
        self.assertFalse(st["usb_mounted"])

    def test_unknown_path_still_404(self) -> None:
        code, res = Firmware().post("/batches", {})
        self.assertEqual(code, 404)


class StrictJsonTests(unittest.TestCase):
    """Finding: the whole root object is validated before anything is queued,
    only direct members of each step are read, and integer/boolean/string
    tokens are parsed strictly."""

    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def assert_batch_rejected(self, raw: str, error: str, code: int = 400) -> None:
        got, res = self.fw.post("/batch", raw)
        self.assertEqual(got, code, res)
        self.assertIn(error, res["error"])
        self.assertEqual(self.fw.lib.t_queue_count(), 0)

    def test_invalid_root_rejected_before_enqueue(self) -> None:
        ok = '{"steps": [{"op": "key", "key": 4}]}'
        for raw in (ok + " x", ok + "}", ok + ok, '{"steps": [{"op": "key", "key": 4}], "transport": usb}',
                    '{"steps": [{"op": "key", "key": 4}], "x": [1,}', '{"steps": [{"op": "key", "key": 4}], "x": tru}',
                    '{"steps": [{"op": "key", "key": 4}], "x": 01}', '{"steps": [{"op": "key", "key": 4}], "x": 1.}',
                    '{"steps": [{"op": "key", "key": 4}], "x": "\x01"}', "[" + ok + "]", "",
                    '{"steps": [{"op": "key", "key": 4}],}', '{"steps": [{"op": "key", "key": 4}] "x": 1}'):
            with self.subTest(raw=raw):
                self.assert_batch_rejected(raw, "invalid JSON body")
        code, res = self.fw.post("/batch", "  " + ok + "\n")
        self.assertEqual(code, 200, res)

    def test_numeric_prefix_and_partial_tokens(self) -> None:
        for raw in ('{"steps": [{"op": "wait", "ms": 12abc}]}', '{"steps": [{"op": "key", "key": 4x}]}',
                    '{"steps": [{"op": "key", "keys": [4, 5}]}', '{"steps": [{"op": "key", "keys": [4,]}]}',
                    '{"steps": [{"op": "key", "keys": [4 5]}]}', '{"steps": [{"op": "mouse_abs", "click": truex}]}',
                    '{"steps": [{"op": "key", "key": 04}]}'):
            with self.subTest(raw=raw):
                self.assert_batch_rejected(raw, "invalid JSON body")
        for step, error in (({"op": "wait", "ms": 1.5}, "ms must be an integer"),
                            ({"op": "wait", "ms": 1e2}, "ms must be an integer"),
                            ({"op": "wait", "ms": "12"}, "ms must be an integer"),
                            ({"op": "mouse_move", "dx": 99999999999}, "dx must be an integer"),
                            ({"op": "mouse_move", "dx": -2147483649}, "dx must be an integer"),
                            ({"op": "key", "keys": [4, "a"]}, "keys must be 0-6 keycodes"),
                            ({"op": "key", "keys": [4.0]}, "keys must be 0-6 keycodes"),
                            ({"op": "key", "keys": [[4]]}, "keys must be 0-6 keycodes"),
                            ({"op": "mouse_abs", "click": 1}, "click must be true or false"),
                            ({"op": "mouse_abs", "click": None}, "click must be true or false")):
            with self.subTest(step=step):
                self.assert_batch_rejected(json.dumps({"steps": [step]}), error)
        raw = '{"steps": [{"op": "wait", "ms": 1E2}]}'
        self.assert_batch_rejected(raw, "ms must be an integer")

    def test_unknown_step_members_are_rejected(self) -> None:
        # Nested lookalikes are no longer silently ignored: any member the op
        # does not take is a 400, so a misplaced field cannot be mistaken
        # for an accepted one.
        cases = [
            ({"op": "wait", "meta": {"ms": 5}}, "steps[0]: unknown field: meta"),
            ({"op": "key", "opts": {"key": 4}}, "unknown field: opts"),
            ({"op": "type", "meta": {"text": "x"}, "text": "x"}, "unknown field: meta"),
            ({"meta": {"op": "wait"}, "ms": 1}, "missing op"),
            ({"op": "consumer", "usage": 0xE9, "meta": {"usage": 1}}, "unknown field: meta"),
            ({"op": "key", "key": 4, "meta": {"key": 5, "keys": [6]}}, "unknown field: meta"),
            ({"op": "mouse_move", "dx": 2, "dz": 1}, "unknown field: dz"),
            ({"op": "wait", "ms": 1, "delay": 5}, "unknown field: delay"),
            ({"op": "touch_tap", "x": 1, "y": 1, "trasnport": "ble"}, "unknown field: trasnport"),
            ({"op": "gamepad_release", "buttons": 0}, "unknown field: buttons"),
            ({"op": "key", "key": 4, "a\"b": 1}, "unknown field: a?b"),
        ]
        for step, error in cases:
            with self.subTest(step=step):
                self.assert_batch_rejected(json.dumps({"steps": [step]}), error)
        # A nested "transport" can no longer be smuggled in either.
        self.assert_batch_rejected(json.dumps({"steps": [{"op": "key", "key": 4, "meta": {"transport": "ble"}}]}),
                                   "unknown field: meta")
        for body, error in (({"steps": [{"op": "key", "key": 4}], "dry_run": True}, "unknown field: dry_run"),
                            ({"steps": [{"op": "key", "key": 4}], "Transport": "usb"}, "unknown field: Transport")):
            with self.subTest(body=body):
                self.assert_batch_rejected(json.dumps(body), error)

    def test_text_escapes_and_embedded_nul(self) -> None:
        for raw in (r'{"steps": [{"op": "type", "text": "a\x"}]}', r'{"steps": [{"op": "type", "text": "a\u00"}]}',
                    r'{"steps": [{"op": "type", "text": "a\u00zz"}]}', '{"steps": [{"op": "type", "text": "a\tb"}]}',
                    r'{"steps": [{"op": "type", "text": "a\'"}]}'):
            with self.subTest(raw=raw):
                self.assert_batch_rejected(raw, "invalid JSON body")
        self.assert_batch_rejected(r'{"steps": [{"op": "type", "text": "ab\u0000cd"}]}', "invalid JSON body")
        code, res = self.fw.post("/batch", r'{"steps": [{"op": "type", "text": "aB\/\t\""}]}')
        self.assertEqual(code, 200, res)
        self.assertEqual(res["events"], 10)

    def test_escaped_nul_rejected_anywhere(self) -> None:
        ok = '{"op": "key", "key": 4}'
        for raw in ('{"steps": [' + ok + '], "x\\u0000": 1}', '{"steps": [' + ok + '], "x": "a\\u0000"}',
                    '{"steps": [' + ok + '], "x": {"y": ["\\u0000"]}}', '{"steps": [{"op": "key\\u0000", "key": 4}]}'):
            with self.subTest(raw=raw):
                self.assert_batch_rejected(raw, "invalid JSON body")
        code, res = self.fw.post("/keepawake", '{"enabled": true, "note": "\\u0000"}')
        self.assertEqual((code, res["error"]), (400, "invalid JSON body"))
        self.assertFalse(self.fw.status()["keepawake_enabled"])
        code, res = self.fw.post("/batch", '{"steps": [{"op": "type", "text": "\\u0061\\u0020"}]}')
        self.assertEqual((code, res["events"]), (200, 4), res)

    def test_wait_transport_and_scroll_aliases(self) -> None:
        for step, error in (({"op": "wait", "ms": 1, "transport": "serial"}, "invalid transport"),
                            ({"op": "wait", "ms": 1, "transport": 1}, "invalid transport"),
                            ({"op": "mouse_scroll", "dy": 1, "wheel": 1}, "use dy or wheel, not both"),
                            ({"op": "mouse_scroll", "dx": 1, "pan": 0}, "use dx or pan, not both"),
                            ({"op": "mouse_scroll", "wheel": "up"}, "wheel must be an integer"),
                            ({"op": "mouse_scroll", "pan": 128}, "pan out of range")):
            with self.subTest(step=step):
                self.assert_batch_rejected(json.dumps({"steps": [step]}), error)
        code, res = self.fw.post("/batch", {"steps": [{"op": "wait", "ms": 1, "transport": "ble"},
                                                      {"op": "mouse_scroll", "wheel": -2, "pan": 3}]})
        self.assertEqual(code, 200, res)  # a valid (unused) wait transport needs no BLE link
        self.assertEqual([(e["type"], e["tr"]) for e in self.fw.queue()], [(EV_WAIT, TR_AUTO), (EV_REL, TR_USB)])

    def test_usb_enable_strict_boolean(self) -> None:
        for raw, error in (('{"enabled": false} x', "invalid JSON body"),
                           ('{"enabled": false,}', "invalid JSON body"),
                           ('{"enabled": falsey}', "invalid JSON body"),
                           ('{"enabled": False}', "invalid JSON body"),
                           ('{"meta": {"enabled": false}}', "unknown field: meta"),
                           ('{"enabled": false, "force": true}', "unknown field: force"),
                           ('{}', "missing enabled"),
                           ('{"enabled": "false"}', "missing enabled"),
                           ('{"enabled": null}', "missing enabled"),
                           ('{"enabled": 0}', "missing enabled"),
                           ("", "invalid JSON body")):
            with self.subTest(raw=raw):
                code, res = self.fw.post("/usb/enable", raw)
                self.assertEqual(code, 400, res)
                self.assertIn(error, res["error"])
                self.assertTrue(self.fw.status()["usb_enabled"])
        code, res = self.fw.post("/usb/enable", '{"other": {"enabled": true}, "enabled": false}')
        self.assertEqual((code, res["error"]), (400, "unknown field: other"))
        code, res = self.fw.post("/usb/enable", '{"\\u0065nabled": false}')  # escaped name is decoded
        self.assertEqual((code, res["usb_enabled"]), (200, False))

    def test_keepawake_strict_fields(self) -> None:
        for raw, error in (('{"enabled": true} garbage', "invalid JSON body"),
                           ('{"enabled": true, "interval_s": 5x}', "invalid JSON body"),
                           ('{"enabled": true, "interval_s": 5.0}', "interval_s must be 5-3600"),
                           ('{"enabled": true, "interval_s": "10"}', "interval_s must be 5-3600"),
                           ('{"cfg": {"enabled": true}}', "unknown field: cfg"),
                           ('{"enabled": true, "interval": 5}', "unknown field: interval"),
                           ('{"enabled": "true"}', "missing enabled")):
            with self.subTest(raw=raw):
                code, res = self.fw.post("/keepawake", raw)
                self.assertEqual(code, 400, res)
                self.assertIn(error, res["error"])
        self.assertFalse(self.fw.status()["keepawake_enabled"])
        # A nested transport/interval is not a setting: the unknown member is refused.
        code, res = self.fw.post("/keepawake", {"enabled": True, "x": {"interval_s": 7, "transport": "ble"}})
        self.assertEqual((code, res["error"]), (400, "unknown field: x"))
        self.assertFalse(self.fw.status()["keepawake_enabled"])
        # Escaped member names are decoded, not ignored.
        code, res = self.fw.post("/keepawake", '{"enabled": true, "tr\\u0061nsport": "ble", "interval_s": 7}')
        self.assertEqual(code, 200, res)
        self.assertEqual((res["keepawake_interval_s"], res["keepawake_transport"]), (7, "ble"))


class HttpServerTests(unittest.TestCase):
    """lwIP accept/recv framing (findings: accept double free, strict
    Content-Length)."""

    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def test_accept_alloc_failure_aborts_and_returns_err_abrt(self) -> None:
        self.assertEqual(self.fw.lib.t_http_accept(1), -13)  # ERR_ABRT, not ERR_MEM
        self.assertEqual(self.fw.lib.t_tcp_aborts(), 1)
        self.assertEqual(self.fw.lib.t_http_accept(0), 0)
        self.assertEqual(self.fw.lib.t_tcp_aborts(), 1)
        src = (FIRMWARE / "main.c").read_text(encoding="utf-8")
        accept = src.split("static err_t http_accept_cb(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("tcp_abort(newpcb);\n        return ERR_ABRT;", accept)
        self.assertNotIn("ERR_MEM", accept)

    def test_exact_declared_body_is_dispatched(self) -> None:
        body = b'{"enabled": true}'
        code, res = self.fw.http(http_request("POST", "/keepawake", body + b"trailing garbage",
                                              content_length=len(body)))
        self.assertEqual((code, res["keepawake_enabled"]), (200, True), res)
        # The same bytes declared as part of the body are invalid JSON.
        code, res = self.fw.http(http_request("POST", "/keepawake", body + b" x"))
        self.assertEqual((code, res["error"]), (400, "invalid JSON body"))

    def test_body_split_across_segments(self) -> None:
        body = json.dumps({"steps": [{"op": "wait", "ms": 1}, {"op": "key", "key": 4}]}).encode()
        code, res = self.fw.http(http_request("POST", "/batch", body), chunk=7)
        self.assertEqual(code, 200, res)
        self.assertEqual(res["steps"], 2)
        # Incomplete body: nothing is dispatched yet.
        code, _ = self.fw.http(http_request("POST", "/batch", body[:-1], content_length=len(body)))
        self.assertIsNone(code)

    def test_malformed_framing_is_400(self) -> None:
        body = b'{"enabled": true}'
        head = f"POST /keepawake HTTP/1.1\r\nAuthorization: Bearer {TOKEN}\r\n"
        cases = {
            "prefix digits": head + "Content-Length: 17abc\r\n\r\n",
            "negative": head + "Content-Length: -17\r\n\r\n",
            "plus sign": head + "Content-Length: +17\r\n\r\n",
            "empty": head + "Content-Length: \r\n\r\n",
            "list": head + "Content-Length: 17, 17\r\n\r\n",
            "inner space": head + "Content-Length: 1 7\r\n\r\n",
            "hex": head + "Content-Length: 0x11\r\n\r\n",
            "conflicting": head + "Content-Length: 17\r\nContent-Length: 16\r\n\r\n",
            "transfer-encoding": head + "Content-Length: 17\r\nTransfer-Encoding: chunked\r\n\r\n",
            "te only": head + "transfer-encoding: identity\r\n\r\n",
            "space before colon": head + "Content-Length : 17\r\n\r\n",
            "no colon": head + "Content-Length 17\r\n\r\n",
            "folded": head + "Content-Length:\r\n 17\r\n\r\n",
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                code, res = self.fw.http(raw.encode() + body)
                self.assertEqual(code, 400, (name, res))
                self.assertFalse(self.fw.status()["keepawake_enabled"])
        # Repeated identical values and surrounding whitespace are fine.
        code, res = self.fw.http((head + "content-length:  17 \r\nContent-Length:17\r\n\r\n").encode() + body)
        self.assertEqual((code, res["keepawake_enabled"]), (200, True), res)

    def test_bare_cr_or_lf_in_header_block_is_400(self) -> None:
        body = b'{"enabled": true}'
        auth = f"Authorization: Bearer {TOKEN}"
        cases = {
            "lf request line": f"POST /keepawake HTTP/1.1\n{auth}\r\nContent-Length: 17\r\n\r\n",
            "cr request line": f"POST /keepawake HTTP/1.1\r{auth}\r\nContent-Length: 17\r\n\r\n",
            "lf in value": f"POST /keepawake HTTP/1.1\r\n{auth}\r\nX-A: a\nb\r\nContent-Length: 17\r\n\r\n",
            "cr in value": f"POST /keepawake HTTP/1.1\r\n{auth}\r\nX-A: a\rb\r\nContent-Length: 17\r\n\r\n",
            "cr before end": f"POST /keepawake HTTP/1.1\r\n{auth}\r\nContent-Length: 17\r\r\n\r\n",
            "lf before end": f"POST /keepawake HTTP/1.1\r\n{auth}\r\nContent-Length: 17\n\r\n\r\n",
            "leading lf": f"\nPOST /keepawake HTTP/1.1\r\n{auth}\r\nContent-Length: 17\r\n\r\n",
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                code, res = self.fw.http(raw.encode() + body)
                self.assertEqual((code, res["error"]), (400, "malformed request"), name)
                self.assertFalse(self.fw.status()["keepawake_enabled"])
        # CR/LF inside the body is not header framing.
        code, res = self.fw.http(http_request("POST", "/keepawake", b'{\r"enabled":\ntrue}'))
        self.assertEqual((code, res["keepawake_enabled"]), (200, True), res)

    def test_oversized_declared_length_is_413(self) -> None:
        head = f"POST /batch HTTP/1.1\r\nAuthorization: Bearer {TOKEN}\r\n"
        for value in ("20000", "99999999999999999999999999", "10200"):
            with self.subTest(value=value):
                code, res = self.fw.http((head + f"Content-Length: {value}\r\n\r\n").encode() + b"{}")
                self.assertEqual(code, 413, res)
                self.assertEqual(res["error"], "body too large")
        code, res = self.fw.http((head + "Content-Length: 20000\r\nContent-Length: 30000\r\n\r\n").encode())
        self.assertEqual(code, 413, res)

    def test_content_length_only_read_from_header_block(self) -> None:
        raw = (f"GET /status HTTP/1.1\r\nAuthorization: Bearer {TOKEN}\r\n\r\n"
               "X-Junk: 1\r\nContent-Length: 500\r\n").encode()
        code, res = self.fw.http(raw)
        self.assertEqual(code, 200, res)
        self.assertTrue(res["ok"])

    def test_nul_byte_in_body_is_400(self) -> None:
        body = b'{"enabled": true}\x00{"x": 1}'
        code, res = self.fw.http(http_request("POST", "/keepawake", body))
        self.assertEqual((code, res["error"]), (400, "NUL byte in body"))
        self.assertFalse(self.fw.status()["keepawake_enabled"])


class UsbGenerationTests(unittest.TestCase):
    """USB input queued or already popped before a detach/unmount never fires
    after re-attach; detach releases what the host actually received."""

    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def pop_key_behind_wait(self) -> None:
        code, res = self.fw.post("/batch", {"steps": [{"op": "wait", "ms": 1000},
                                                      {"op": "key", "key": 4, "transport": "usb"}]})
        self.assertEqual(code, 200, res)
        self.fw.run(2)  # wait consumed; key-down popped and waiting for its deadline
        self.assertEqual(self.fw.lib.t_queue_count(), 2)
        self.assertEqual(len(self.fw.queue()), 1)  # only the key-up is still queued

    def assert_no_key_4(self) -> None:
        self.assertFalse([r for r in self.fw.reports() if r["kind"] == "kbd" and 4 in r["keys"]])

    def test_popped_event_dropped_after_disable_and_reenable(self) -> None:
        self.pop_key_behind_wait()
        code, res = self.fw.post("/usb/enable", {"enabled": False})
        self.assertEqual((code, res["dropped"]), (200, 1))
        self.fw.run(100)
        self.assertEqual(self.fw.lib.t_usb_pullup(), 0)
        self.fw.post("/usb/enable", {"enabled": True})
        self.fw.run(5)
        self.fw.usb_up()
        self.fw.run(2000)
        self.assert_no_key_4()
        self.assertEqual(self.fw.lib.t_queue_count(), 0)
        self.assertEqual(self.fw.status()["events_sent"], 0)
        # New input after re-attach is delivered normally.
        self.fw.post("/kbd/key", {"keys": [5]})
        self.fw.run(100)
        self.assertEqual([r["keys"][0] for r in self.fw.reports() if r["kind"] == "kbd"][-2:], [5, 0])

    def test_popped_event_dropped_after_host_unmount(self) -> None:
        self.pop_key_behind_wait()
        self.fw.lib.t_usb_unplug()
        self.fw.usb_up()
        self.fw.run(2000)
        self.assert_no_key_4()
        self.assertEqual(self.fw.lib.t_queue_count(), 0)

    def test_ble_events_survive_usb_detach(self) -> None:
        self.fw.lib.t_set_ble(1)
        code, _ = self.fw.post("/batch", {"steps": [{"op": "wait", "ms": 1000},
                                                    {"op": "key", "key": 4, "transport": "ble"}]})
        self.assertEqual(code, 200)
        self.fw.run(2)
        self.fw.post("/usb/enable", {"enabled": False})
        self.fw.run(1100)
        self.assertEqual([r["keys"][0] for r in self.fw.reports() if r["t"] == "ble"], [4, 0])

    def queue_undelivered_press(self) -> None:
        self.fw.lib.t_set_usb_ready(0)  # endpoint busy: the press never reaches the host
        self.fw.post("/mouse/move", {"dx": 1, "buttons": 1})
        self.fw.run(5)
        self.fw.lib.t_set_usb_ready(1)
        self.assertEqual(self.fw.lib.t_mouse_buttons(), 1)

    def assert_move_without_buttons_is_released(self) -> None:
        self.fw.lib.t_clear_reports()
        code, _ = self.fw.post("/mouse/move", {"dx": 3})
        self.assertEqual(code, 200)
        self.fw.run(50)
        self.assertEqual([(r["dx"], r["buttons"]) for r in self.fw.reports() if r["kind"] == "rel"], [(3, 0)])

    def test_disable_forgets_discarded_press(self) -> None:
        self.queue_undelivered_press()
        self.fw.post("/usb/enable", {"enabled": False})
        self.assertEqual(self.fw.lib.t_mouse_buttons(), 0)
        self.fw.run(100)
        self.fw.post("/usb/enable", {"enabled": True})
        self.fw.run(5)
        self.fw.usb_up()
        self.assert_move_without_buttons_is_released()

    def test_unmount_forgets_discarded_press(self) -> None:
        self.queue_undelivered_press()
        self.fw.lib.t_usb_unplug()
        self.assertEqual(self.fw.lib.t_mouse_buttons(), 0)
        self.fw.usb_up()
        self.assert_move_without_buttons_is_released()

    def test_abs_release_uses_last_sent_position(self) -> None:
        self.fw.post("/mouse/abs", {"x": 50, "y": 60, "buttons": 1})
        self.fw.run(50)
        self.fw.lib.t_set_usb_ready(0)  # the next move is queued but never sent
        self.fw.post("/mouse/abs", {"x": 70, "y": 80, "buttons": 1})
        self.fw.run(5)
        self.fw.lib.t_set_usb_ready(1)
        self.fw.lib.t_clear_reports()
        self.fw.post("/usb/enable", {"enabled": False})
        self.fw.run(50)
        abs_reports = [r for r in self.fw.reports() if r["kind"] == "abs"]
        self.assertEqual(abs_reports, [{"t": "usb", "kind": "abs", "buttons": 0, "x": 50, "y": 60,
                                        "wheel": 0, "pan": 0}])

    def test_no_abs_release_when_press_was_never_sent(self) -> None:
        self.fw.post("/mouse/abs", {"x": 10, "y": 20})
        self.fw.run(50)
        self.fw.lib.t_set_usb_ready(0)
        self.fw.post("/mouse/abs", {"x": 30, "y": 40, "buttons": 1})  # queued press, never delivered
        self.fw.run(5)
        self.fw.lib.t_set_usb_ready(1)
        self.fw.lib.t_clear_reports()
        self.fw.post("/usb/enable", {"enabled": False})
        self.fw.run(50)
        self.assertEqual([r["kind"] for r in self.fw.reports()], ["kbd", "rel", "consumer"])


class KeepAwakeSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def stall_nudge(self) -> None:
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5})
        self.fw.lib.t_set_usb_ready(0)  # endpoint busy: the nudge stays pending
        self.fw.run(5100)
        self.assertEqual(self.fw.lib.t_queue_count(), 2)
        self.assertEqual(self.fw.reports(), [])

    def test_disable_drops_pending_nudge(self) -> None:
        self.stall_nudge()
        code, _ = self.fw.post("/keepawake", {"enabled": False})
        self.assertEqual(code, 200)
        self.fw.lib.t_set_usb_ready(1)
        self.fw.run(200)
        self.assertEqual(self.fw.reports(), [])
        self.assertEqual(self.fw.lib.t_queue_count(), 0)
        self.assertEqual(self.fw.status()["keepawake_nudges"], 0)

    def test_reconfigure_drops_pending_nudge(self) -> None:
        self.stall_nudge()
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 30})
        self.fw.lib.t_set_usb_ready(1)
        self.fw.run(200)
        self.assertEqual(self.fw.reports(), [])
        self.assertEqual(self.fw.lib.t_queue_count(), 0)

    def test_nudge_never_wakes_suspended_host(self) -> None:
        self.stall_nudge()
        self.fw.lib.t_set_usb_suspended(1)  # host fell asleep with the nudge pending
        self.fw.lib.t_set_usb_ready(1)
        self.fw.run(500)
        self.assertEqual(self.fw.lib.t_usb_wakeups(), 0)
        self.assertEqual(self.fw.reports(), [])
        self.assertEqual(self.fw.lib.t_queue_count(), 0)
        # Real input still wakes the host.
        self.fw.post("/kbd/key", {"keys": [4]})
        self.fw.run(5)
        self.assertGreater(self.fw.lib.t_usb_wakeups(), 0)

    def test_no_nudge_while_button_held_on_transport(self) -> None:
        self.fw.post("/mouse/move", {"dx": 1, "buttons": 1})
        self.fw.run(20)
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5})
        self.fw.lib.t_clear_reports()
        self.fw.run(11000)
        self.assertEqual(self.fw.reports(), [])
        self.fw.post("/mouse/move", {"buttons": 0})
        self.fw.run(5200)
        reps = self.fw.reports()
        self.assertEqual([(r["dx"], r["buttons"]) for r in reps], [(0, 0), (1, 0), (-1, 0)])

    def test_no_nudge_while_abs_button_held(self) -> None:
        self.fw.post("/mouse/abs", {"x": 5, "y": 5, "buttons": 2})
        self.fw.run(20)
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5, "transport": "usb"})
        self.fw.lib.t_clear_reports()
        self.fw.run(11000)
        self.assertEqual(self.fw.reports(), [])

    def test_ble_held_button_blocks_only_ble_nudges(self) -> None:
        self.fw.lib.t_set_ble(1)
        self.fw.post("/mouse/move", {"dx": 1, "buttons": 1, "transport": "ble"})
        self.fw.run(20)
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5, "transport": "ble"})
        self.fw.lib.t_clear_reports()
        self.fw.run(6000)
        self.assertEqual(self.fw.reports(), [])
        # Already idle past the interval: the USB nudge (nothing held there) goes out at once.
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5, "transport": "usb"})
        self.fw.run(1000)
        self.assertEqual([(r["t"], r["dx"], r["buttons"]) for r in self.fw.reports()],
                         [("usb", 1, 0), ("usb", -1, 0)])

    def test_disable_racing_submission_drops_nudge(self) -> None:
        # POST /keepawake {"enabled": false} lands after hid_task() popped the
        # nudge and passed its stale check, just before submission.
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5})
        self.fw.lib.t_race_keepawake_disable()
        self.fw.run(5200)
        self.assertEqual(self.fw.reports(), [])
        st = self.fw.status()
        self.assertEqual((st["keepawake_enabled"], st["keepawake_nudges"]), (False, 0))
        self.assertEqual(self.fw.lib.t_queue_count(), 0)

    def test_every_submission_is_under_lock(self) -> None:
        # Nudges and real input alike are re-validated and submitted under
        # the async-context lock request handlers hold (keep-awake
        # reconfiguration, /kbd/release, BLE connection changes).
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5})
        self.fw.run(5200)
        self.assertEqual(len(self.fw.reports()), 2)
        self.assertEqual(self.fw.lib.t_last_report_lock_depth(), 1)
        self.fw.post("/kbd/key", {"keys": [4]})
        self.fw.run(50)
        self.assertEqual(self.fw.lib.t_last_report_lock_depth(), 1)
        self.assertEqual(self.fw.lib.t_lock_depth(), 0)

    def test_ble_press_not_delivered_does_not_block_nudge(self) -> None:
        # Held-button state comes from ble_hid.c's delivered reports, not from
        # main.c's submission success.
        self.fw.lib.t_set_ble(1)
        self.fw.lib.t_set_ble_deliver(0)
        self.fw.post("/mouse/move", {"dx": 1, "buttons": 1, "transport": "ble"})
        self.fw.run(20)
        self.fw.lib.t_set_ble_deliver(1)
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5, "transport": "ble"})
        self.fw.lib.t_clear_reports()
        self.fw.run(5200)
        self.assertEqual([(r["t"], r["dx"], r["buttons"]) for r in self.fw.reports()],
                         [("ble", 1, 0), ("ble", -1, 0)])

    def test_ble_hid_tracks_buttons_only_on_successful_send(self) -> None:
        src = (FIRMWARE / "ble_hid.c").read_text(encoding="utf-8")
        send = src.split("static void send_pending_report(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("uint8_t status = hids_device_send_input_report_for_id(", send)
        self.assertIn("if (status == ERROR_CODE_SUCCESS && pending_report_id == REPORT_ID_MOUSE) {\n"
                      "        mouse_buttons_delivered = pending_report[0];", send)
        self.assertEqual(src.count("mouse_buttons_delivered = "), 3)  # decl, send, reset
        reset = src.split("static void reset_connection_state(void) {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("mouse_buttons_delivered = 0;", reset)
        held = src.split("uint8_t ble_hid_mouse_buttons_held(void) {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("report_pending && pending_report_id == REPORT_ID_MOUSE", held)
        main = (FIRMWARE / "main.c").read_text(encoding="utf-8")
        self.assertNotIn("ble_rel_sent_buttons", main)

    def test_decision_runs_under_async_context_lock(self) -> None:
        src = (FIRMWARE / "main.c").read_text(encoding="utf-8")
        task = src.split("static void keepawake_task(void) {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("cyw43_arch_lwip_begin();\n    keepawake_nudge_locked();\n    cyw43_arch_lwip_end();", task)
        self.assertNotIn("to_ms_since_boot", task)
        locked = src.split("static void keepawake_nudge_locked(void) {", 1)[1].split("\n}\n", 1)[0]
        for needle in ("to_ms_since_boot(get_absolute_time())", "usb_ready()", "ble_hid_is_connected()",
                       "tud_suspended()", ".ka_gen = keepawake_gen"):
            self.assertIn(needle, locked)
        self.assertEqual(self.fw.lib.t_lock_depth(), 0)


class BleDirectedTests(unittest.TestCase):
    """firmware/ble_directed.h, which ble_hid.c uses so a late 0x3C from a
    previous slot's directed burst cannot cancel the newly selected slot's."""

    IDLE, PENDING, PARAMS_SET, ACTIVE = range(4)
    PARAMS, ENABLE, TIMEOUT_3C = range(3)
    NONE, ARM, FALLBACK = range(3)

    def setUp(self) -> None:
        self.lib = load_fresh_lib()

    def step(self, state: int, ev: int, status: int = 0) -> tuple[int, int]:
        st = ctypes.c_int(state)
        act = self.lib.t_ble_directed_step(ctypes.byref(st), ev, status)
        return st.value, act

    def run_events(self, state: int, events) -> tuple[int, list[int]]:
        actions = []
        for ev, status in events:
            state, act = self.step(state, ev, status)
            actions.append(act)
        return state, actions

    def test_stale_3c_before_enable_ack_is_ignored(self) -> None:
        # Slot B's burst was just applied while slot A's 0x3C and A's enable
        # or disable completion were still in flight.
        state, actions = self.run_events(self.PENDING, [(self.TIMEOUT_3C, 0x3C), (self.ENABLE, 0),
                                                        (self.TIMEOUT_3C, 0x3C), (self.PARAMS, 0),
                                                        (self.TIMEOUT_3C, 0x3C)])
        self.assertEqual(actions, [self.NONE] * 5)
        self.assertEqual(state, self.PARAMS_SET)
        state, act = self.step(state, self.ENABLE)
        self.assertEqual((state, act), (self.ACTIVE, self.ARM))
        self.assertEqual(self.step(state, self.PARAMS), (self.ACTIVE, self.NONE))
        self.assertEqual(self.step(state, self.ENABLE), (self.ACTIVE, self.NONE))
        # Only now does a 0x3C end this burst.
        self.assertEqual(self.step(state, self.TIMEOUT_3C, 0x3C)[1], self.FALLBACK)

    def test_repeated_params_before_enable(self) -> None:
        state, actions = self.run_events(self.PENDING, [(self.PARAMS, 0), (self.PARAMS, 0), (self.ENABLE, 0)])
        self.assertEqual((state, actions), (self.ACTIVE, [self.NONE, self.NONE, self.ARM]))

    def test_failed_commands_fall_back(self) -> None:
        self.assertEqual(self.step(self.PENDING, self.PARAMS, 0x12)[1], self.FALLBACK)
        self.assertEqual(self.step(self.PARAMS_SET, self.PARAMS, 0x12)[1], self.FALLBACK)
        self.assertEqual(self.step(self.PARAMS_SET, self.ENABLE, 0x0C)[1], self.FALLBACK)
        self.assertEqual(self.step(self.PENDING, self.ENABLE, 0x0C), (self.PENDING, self.NONE))

    def test_idle_ignores_everything(self) -> None:
        for ev in (self.PARAMS, self.ENABLE, self.TIMEOUT_3C):
            self.assertEqual(self.step(self.IDLE, ev, 0), (self.IDLE, self.NONE))

    def test_ble_hid_wiring(self) -> None:
        src = (FIRMWARE / "ble_hid.c").read_text(encoding="utf-8")
        hdr = (FIRMWARE / "ble_directed.h").read_text(encoding="utf-8")
        self.assertIn("#define BLE_DIRECTED_ADV_TYPE 0x04", hdr)
        self.assertIn('#include "ble_directed.h"', src)
        self.assertNotIn("adv_directed", src)
        apply = src.split("static void apply_advertising(void) {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("BLE_DIRECTED_ADV_TYPE", apply)
        self.assertIn("ble_directed_peer_type(s->peer_addr_type, &peer_type)", apply)
        self.assertIn("directed_state = BLE_DIRECTED_PENDING;", apply)
        self.assertIn("start_directed_timer(DIRECTED_ENABLE_TIMEOUT_MS);", apply)
        self.assertNotIn("DIRECTED_BURST_MS)", apply)
        handler = src.split("static void directed_event(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("case BLE_DIRECTED_ACT_ARM_BURST_TIMER:\n            start_directed_timer(DIRECTED_BURST_MS);",
                      handler)
        self.assertIn("directed_fallback_pending = true;\n            start_directed_timer(0);", handler)
        self.assertNotIn("directed_fallback(", handler)
        packets = src.split("static void packet_handler(", 1)[1]
        cc = packets.split("case HCI_EVENT_COMMAND_COMPLETE:", 1)[1].split("break;\n        }", 1)[0]
        self.assertIn("opcode == HCI_OPCODE_HCI_LE_SET_ADVERTISING_PARAMETERS", cc)
        self.assertIn("directed_event(BLE_DIRECTED_EV_PARAMS_COMPLETE, status)", cc)
        self.assertIn("opcode == HCI_OPCODE_HCI_LE_SET_ADVERTISE_ENABLE", cc)
        self.assertIn("directed_event(BLE_DIRECTED_EV_ENABLE_COMPLETE, status)", cc)
        timeout = packets.split("ERROR_CODE_DIRECTED_ADVERTISING_TIMEOUT) {", 1)[1].split("break;", 1)[0]
        self.assertIn("directed_event(BLE_DIRECTED_EV_TIMEOUT_3C", timeout)
        self.assertNotIn("directed_fallback(", timeout)
        timer = src.split("static void directed_timeout_handler(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("directed_fallback(why);", timer)
        self.assertRegex(src, r"#define DIRECTED_ENABLE_TIMEOUT_MS \d+")
        self.assertRegex(src, r"#define DIRECTED_BURST_MS \d+")


def swipe_points(x1: int, y1: int, x2: int, y2: int, steps: int) -> list[tuple[int, int]]:
    """firmware batch_step_touch_swipe interpolation (C integer division
    truncates toward zero)."""
    def lerp(a: int, b: int, i: int) -> int:
        d = (b - a) * i
        return a + (abs(d) // steps) * (1 if d >= 0 else -1)
    return [(lerp(x1, x2, i), lerp(y1, y2, i)) for i in range(1, steps + 1)]


class TouchTests(unittest.TestCase):
    """POST /touch/* (M7): single-touch digitizer on USB interface 4 / BLE
    Report ID 4."""

    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def touches(self, t: str | None = None) -> list[tuple]:
        return [(r["tip"], r["in_range"], r["x"], r["y"]) for r in self.fw.reports()
                if r["kind"] == "touch" and (t is None or r["t"] == t)]

    def test_tap_sends_down_hold_and_lift(self) -> None:
        code, res = self.fw.post("/touch/tap", {"x": 100, "y": 32767, "hold_ms": 120})
        self.assertEqual(code, 200, res)
        self.assertEqual(res, {"ok": True, "events": 2, "transport": "usb", "down": False, "x": 100, "y": 32767})
        self.fw.run(100)
        self.assertEqual(self.touches(), [(1, 1, 100, 32767)])
        self.fw.run(40)
        self.assertEqual(self.touches(), [(1, 1, 100, 32767), (0, 0, 100, 32767)])
        rep = [r for r in self.fw.reports() if r["kind"] == "touch"][0]
        self.assertEqual((rep["id"], rep["count"], rep["len"]), (0, 1, 7))
        self.assertEqual(self.fw.status()["events_sent"], 2)

    def test_tap_default_hold(self) -> None:
        self.fw.post("/touch/tap", {"x": 1, "y": 2})
        self.assertEqual([e["delay"] for e in self.fw.queue()], [40, 20])

    def test_down_move_up_tracks_contact(self) -> None:
        code, res = self.fw.post("/touch/down", {"x": 10, "y": 20})
        self.assertEqual((code, res["down"]), (200, True), res)
        self.assertTrue(self.fw.status()["touch_down"])
        code, res = self.fw.post("/touch/move", {"x": 30, "y": 40})
        self.assertEqual((code, res["x"], res["y"]), (200, 30, 40))
        code, res = self.fw.post("/touch/up", {})  # lifts at the last position
        self.assertEqual((code, res["down"]), (200, False))
        self.fw.run(100)
        self.assertEqual(self.touches(), [(1, 1, 10, 20), (1, 1, 30, 40), (0, 0, 30, 40)])
        self.assertFalse(self.fw.status()["touch_down"])
        code, res = self.fw.post("/touch/up", {"x": 5, "y": 6})  # harmless extra release
        self.assertEqual(code, 200, res)

    def test_move_without_contact_is_409(self) -> None:
        code, res = self.fw.post("/touch/move", {"x": 1, "y": 1})
        self.assertEqual((code, res["error"]), (409, "no touch contact down (touch down first)"))
        self.fw.post("/touch/tap", {"x": 1, "y": 1})
        code, _ = self.fw.post("/touch/move", {"x": 1, "y": 1})
        self.assertEqual(code, 409)

    def test_validation(self) -> None:
        cases = [
            ("/touch/tap", {"y": 1}, "missing x"),
            ("/touch/tap", {"x": 1}, "missing y"),
            ("/touch/tap", {"x": 32768, "y": 1}, "x out of range (0..32767)"),
            ("/touch/tap", {"x": -1, "y": 1}, "x out of range"),
            ("/touch/tap", {"x": 1.5, "y": 1}, "x must be an integer"),
            ("/touch/tap", {"x": "1", "y": 1}, "x must be an integer"),
            ("/touch/tap", {"x": 1, "y": 1, "hold_ms": 0}, "hold_ms out of range (1..5000)"),
            ("/touch/tap", {"x": 1, "y": 1, "hold_ms": 5001}, "hold_ms out of range"),
            ("/touch/tap", {"x": 1, "y": 1, "transport": "serial"}, "invalid transport"),
            ("/touch/down", {"x": 1}, "missing y"),
            ("/touch/up", {"x": 40000}, "x out of range"),
            ("/touch/swipe", {"x1": 0, "y1": 0, "x2": 1}, "missing y2"),
            ("/touch/swipe", {"x1": 0, "y1": 0, "x2": 1, "y2": 1, "steps": 1}, "steps out of range (2..40)"),
            ("/touch/swipe", {"x1": 0, "y1": 0, "x2": 1, "y2": 1, "steps": 41}, "steps out of range"),
            ("/touch/swipe", {"x1": 0, "y1": 0, "x2": 1, "y2": 1, "duration_ms": 19},
             "duration_ms out of range (20..5000)"),
            ("/touch/tap", {"meta": {"x": 1, "y": 1}}, "unknown field: meta"),
            ("/touch/tap", {"x": 1, "y": 1, "op": "touch_tap"}, "unknown field: op"),
            ("/touch/swipe", {"x1": 0, "y1": 0, "x2": 1, "y2": 1, "duration": 9}, "unknown field: duration"),
        ]
        for path, body, error in cases:
            with self.subTest(path=path, body=body):
                code, res = self.fw.post(path, body)
                self.assertEqual(code, 400, res)
                self.assertEqual(res["error"], error) if error.startswith("missing") else \
                    self.assertIn(error, res["error"])
                self.assertNotIn("steps[", res["error"])
                self.assertEqual(self.fw.lib.t_queue_count(), 0)
        for raw in ('{"x": 1, "y": 1', '{"x": 1, "y": 1} x', '{"x": 01, "y": 1}'):
            code, res = self.fw.post("/touch/tap", raw)
            self.assertEqual((code, res["error"]), (400, "invalid JSON body"))

    def test_swipe_interpolates_and_spans_duration(self) -> None:
        code, res = self.fw.post("/touch/swipe", {"x1": 100, "y1": 200, "x2": 1100, "y2": 50,
                                                  "duration_ms": 100, "steps": 3})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["events"], 5)
        q = self.fw.queue()
        self.assertTrue(all(e["type"] == EV_TOUCH and e["tr"] == TR_USB for e in q))
        self.assertEqual([(e["tip"], e["x"], e["y"]) for e in q],
                         [(1, 100, 200)] + [(1, x, y) for x, y in swipe_points(100, 200, 1100, 50, 3)]
                         + [(0, 1100, 50)])
        self.assertEqual([e["delay"] for e in q], [33, 33, 34, 8, 20])
        self.assertEqual(sum(e["delay"] for e in q[:3]), 100)  # down .. last move
        self.assertEqual((q[3]["x"], q[3]["y"]), (1100, 50))
        self.fw.run(300)
        self.assertEqual(len(self.touches()), 5)
        self.assertFalse(self.fw.status()["touch_down"])

    def test_swipe_defaults_and_negative_direction(self) -> None:
        code, res = self.fw.post("/touch/swipe", {"x1": 32767, "y1": 32767, "x2": 0, "y2": 7})
        self.assertEqual((code, res["events"]), (200, 14), res)
        q = self.fw.queue()
        self.assertEqual([(e["x"], e["y"]) for e in q[1:13]], swipe_points(32767, 32767, 0, 7, 12))
        self.assertEqual(sum(e["delay"] for e in q[:12]), 250)
        self.assertEqual((q[-1]["tip"], q[-1]["x"], q[-1]["y"]), (0, 0, 7))

    def test_swipe_checks_queue_capacity_atomically(self) -> None:
        code, _ = self.fw.post("/kbd/type", {"text": "a" * 239})
        self.assertEqual(code, 200)
        before = self.fw.lib.t_queue_count()
        self.assertEqual(511 - before, 33)
        body = {"x1": 0, "y1": 0, "x2": 10, "y2": 10, "steps": 32}
        code, res = self.fw.post("/touch/swipe", body)
        self.assertEqual((code, res["error"], res["events"], res["free"]), (429, "queue full", 34, 33))
        self.assertEqual(self.fw.lib.t_queue_count(), before)
        body["steps"] = 31
        code, res = self.fw.post("/touch/swipe", body)
        self.assertEqual((code, res["events"]), (200, 33), res)
        self.assertEqual(self.fw.lib.t_queue_count(), 511)

    def test_ble_contact_is_pinned_to_its_transport(self) -> None:
        self.fw.lib.t_set_ble(1)
        code, res = self.fw.post("/touch/down", {"x": 5, "y": 5, "transport": "ble"})
        self.assertEqual((code, res["transport"]), (200, "ble"))
        # "auto" would pick USB; the held contact keeps the move on BLE.
        code, res = self.fw.post("/touch/move", {"x": 6, "y": 6})
        self.assertEqual((code, res["transport"]), (200, "ble"))
        code, res = self.fw.post("/touch/move", {"x": 7, "y": 7, "transport": "usb"})
        self.assertEqual((code, res["error"]), (409, "touch contact held on ble (release it there first)"))
        code, res = self.fw.post("/touch/tap", {"x": 7, "y": 7, "transport": "auto"})
        self.assertEqual((code, res["transport"]), (200, "ble"))
        self.fw.run(200)
        self.assertEqual(self.touches("usb"), [])
        self.assertEqual(self.touches("ble"), [(1, 1, 5, 5), (1, 1, 6, 6), (1, 1, 7, 7), (0, 0, 7, 7)])
        code, res = self.fw.post("/touch/tap", {"x": 1, "y": 1})
        self.assertEqual((code, res["transport"]), (200, "usb"))  # nothing held: auto again

    def test_contact_ends_with_its_link(self) -> None:
        self.fw.lib.t_set_ble(1)
        self.fw.post("/touch/down", {"x": 5, "y": 5, "transport": "ble"})
        self.fw.run(20)
        self.fw.lib.t_ble_reconnect()  # the host released it when the link dropped
        self.assertFalse(self.fw.status()["touch_down"])
        code, res = self.fw.post("/touch/move", {"x": 6, "y": 6})
        self.assertEqual(code, 409, res)
        code, res = self.fw.post("/touch/down", {"x": 1, "y": 1})
        self.assertEqual((code, res["transport"]), (200, "usb"))
        # USB detach likewise ends a USB contact.
        self.fw.post("/usb/enable", {"enabled": False})
        self.assertFalse(self.fw.status()["touch_down"])

    def test_get_report_contact_count_maximum(self) -> None:
        first = ctypes.c_int(-1)
        self.assertEqual(self.fw.lib.t_get_report(4, 2, HID_FEATURE, ctypes.byref(first)), 1)
        self.assertEqual(first.value, 1)
        # Only the touchscreen's feature Report ID 2 answers.
        for itf, rid, kind in ((4, 0, HID_FEATURE), (4, 1, HID_FEATURE), (4, 3, HID_FEATURE), (4, 2, HID_INPUT),
                               (4, 1, HID_INPUT), (0, 2, HID_FEATURE), (5, 2, HID_FEATURE), (3, 0, HID_FEATURE)):
            with self.subTest(itf=itf, rid=rid, kind=kind):
                self.assertEqual(self.fw.lib.t_get_report(itf, rid, kind, ctypes.byref(first)), 0)

    def test_usb_touch_reports_carry_report_id_1(self) -> None:
        self.fw.post("/touch/down", {"x": 1, "y": 2})
        self.fw.run(20)
        self.assertEqual(self.fw.lib.t_last_touch_report_id(), 1)
        self.fw.lib.t_clear_reports()
        self.fw.post("/usb/enable", {"enabled": False})  # detach lift goes out on Report ID 1 too
        self.fw.run(5)
        self.assertEqual([r["kind"] for r in self.fw.reports() if r["kind"] == "touch"], ["touch"])
        self.assertEqual(self.fw.lib.t_last_touch_report_id(), 1)
        src = (FIRMWARE / "main.c").read_text(encoding="utf-8")
        self.assertNotIn("tud_hid_n_report(HID_ITF_TOUCH, 0,", src)
        self.assertEqual(src.count("tud_hid_n_report(HID_ITF_TOUCH, PH_TOUCH_USB_REPORT_ID,"), 2)


class GamepadTests(unittest.TestCase):
    """POST /gamepad/* (M7): HID gamepad on USB interface 5 / BLE Report ID 5."""

    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def pads(self, t: str | None = None) -> list[tuple]:
        return [(r["buttons"], r["hat"], r["lx"], r["ly"], r["rx"], r["ry"]) for r in self.fw.reports()
                if r["kind"] == "gamepad" and (t is None or r["t"] == t)]

    def test_state_omitted_fields_are_neutral(self) -> None:
        code, res = self.fw.post("/gamepad/state", {"buttons": 0x8001, "hat": 2, "lx": -127, "ly": 127,
                                                    "rx": 5, "ry": -6})
        self.assertEqual(code, 200, res)
        self.assertEqual(res, {"ok": True, "events": 1, "transport": "usb", "buttons": 0x8001, "hat": 2,
                               "lx": -127, "ly": 127, "rx": 5, "ry": -6})
        self.assertTrue(self.fw.status()["gamepad_active"])
        code, res = self.fw.post("/gamepad/state", {"lx": 10})
        self.assertEqual((res["buttons"], res["hat"], res["lx"], res["ry"]), (0, 8, 10, 0))
        self.fw.run(50)
        self.assertEqual(self.pads(), [(0x8001, 2, -127, 127, 5, -6), (0, 8, 10, 0, 0, 0)])
        self.assertTrue(all(r["len"] == 7 for r in self.fw.reports()))

    def test_press_overlays_and_restores_state(self) -> None:
        self.fw.post("/gamepad/state", {"buttons": 0x0040, "ly": -127})  # LB held, stick up
        code, res = self.fw.post("/gamepad/press", {"buttons": 1, "hat": 4, "hold_ms": 60})
        self.assertEqual((code, res["events"], res["buttons"], res["ly"]), (200, 2, 0x0040, -127), res)
        self.fw.run(40)
        self.assertEqual(self.pads()[-1], (0x0041, 4, 0, -127, 0, 0))
        self.fw.run(100)
        self.assertEqual(self.pads()[-1], (0x0040, 8, 0, -127, 0, 0))
        code, res = self.fw.post("/gamepad/release", {})
        self.assertEqual((code, res["buttons"], res["hat"], res["ly"]), (200, 0, 8, 0))
        self.fw.run(20)
        self.assertEqual(self.pads()[-1], (0, 8, 0, 0, 0, 0))
        self.assertFalse(self.fw.status()["gamepad_active"])

    def test_press_from_neutral_and_default_hold(self) -> None:
        self.fw.post("/gamepad/press", {"hat": 0})
        q = self.fw.queue()
        self.assertEqual([(e["buttons"], e["hat"], e["delay"]) for e in q], [(0, 0, 100), (0, 8, 20)])
        self.assertFalse(self.fw.status()["gamepad_active"])

    def test_validation(self) -> None:
        cases = [
            ("/gamepad/press", {}, "gamepad press needs buttons or hat (0-7)"),
            ("/gamepad/press", {"hat": 8}, "needs buttons or hat"),
            ("/gamepad/press", {"buttons": 65536}, "buttons out of range (0..65535)"),
            ("/gamepad/press", {"buttons": 1, "hold_ms": 0}, "hold_ms out of range (1..5000)"),
            ("/gamepad/press", {"buttons": "a"}, "buttons must be an integer"),
            ("/gamepad/state", {"hat": 9}, "hat out of range (0..8)"),
            ("/gamepad/state", {"lx": 128}, "lx out of range (-127..127)"),
            ("/gamepad/state", {"ry": -128}, "ry out of range"),
            ("/gamepad/state", {"buttons": -1}, "buttons out of range"),
            ("/gamepad/release", {"transport": "wifi"}, "invalid transport"),
            ("/gamepad/press", {"buttons": 1, "hold": 5}, "unknown field: hold"),
            ("/gamepad/state", {"lx": 1, "z": 2}, "unknown field: z"),
        ]
        for path, body, error in cases:
            with self.subTest(path=path, body=body):
                code, res = self.fw.post(path, body)
                self.assertEqual(code, 400, res)
                self.assertIn(error, res["error"])
                self.assertEqual(self.fw.lib.t_queue_count(), 0)

    def test_ble_gamepad_and_pinning(self) -> None:
        self.fw.lib.t_set_ble(1)
        code, res = self.fw.post("/gamepad/state", {"buttons": 2, "transport": "ble"})
        self.assertEqual((code, res["transport"]), (200, "ble"))
        code, res = self.fw.post("/gamepad/press", {"buttons": 1})
        self.assertEqual((code, res["transport"]), (200, "ble"))
        code, res = self.fw.post("/gamepad/release", {"transport": "usb"})
        self.assertEqual((code, res["error"]), (409, "gamepad state held on ble (release it there first)"))
        code, res = self.fw.post("/gamepad/release", {})
        self.assertEqual((code, res["transport"]), (200, "ble"))
        self.fw.run(200)
        self.assertEqual(self.pads("usb"), [])
        self.assertEqual(self.pads("ble"), [(2, 8, 0, 0, 0, 0), (3, 8, 0, 0, 0, 0), (2, 8, 0, 0, 0, 0),
                                            (0, 8, 0, 0, 0, 0)])

    def test_unavailable_transport_is_409(self) -> None:
        code, res = self.fw.post("/gamepad/press", {"buttons": 1, "transport": "ble"})
        self.assertEqual((code, res["error"]), (409, "ble not connected"))
        code, res = self.fw.post("/touch/tap", {"x": 1, "y": 1, "transport": "ble"})
        self.assertEqual((code, res["error"]), (409, "ble not connected"))


class TouchGamepadBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def test_mixed_batch(self) -> None:
        steps = [
            {"op": "touch_down", "x": 10, "y": 10},
            {"op": "touch_move", "x": 20, "y": 20},
            {"op": "touch_up"},
            {"op": "touch_tap", "x": 5, "y": 6, "hold_ms": 1},
            {"op": "touch_swipe", "x1": 0, "y1": 0, "x2": 100, "y2": 100, "steps": 2, "duration_ms": 20},
            {"op": "gamepad_state", "buttons": 4, "rx": 9},
            {"op": "gamepad_press", "buttons": 1},
            {"op": "gamepad_release"},
            {"op": "key", "key": 4},
        ]
        code, res = self.fw.post("/batch", {"steps": steps})
        self.assertEqual(code, 200, res)
        self.assertEqual(res["events"], 1 + 1 + 1 + 2 + 4 + 1 + 2 + 1 + 2)
        self.fw.run(1000)
        kinds = [r["kind"] for r in self.fw.reports()]
        self.assertEqual(kinds, ["touch"] * 9 + ["gamepad"] * 4 + ["kbd"] * 2)
        st = self.fw.status()
        self.assertEqual((st["touch_down"], st["gamepad_active"]), (False, False))

    def test_state_carries_across_steps_and_batches(self) -> None:
        code, res = self.fw.post("/batch", {"steps": [{"op": "touch_down", "x": 1, "y": 2},
                                                      {"op": "gamepad_state", "buttons": 8}]})
        self.assertEqual(code, 200, res)
        self.assertTrue(self.fw.status()["touch_down"])
        code, res = self.fw.post("/batch", {"steps": [{"op": "touch_move", "x": 3, "y": 4},
                                                      {"op": "touch_up"},
                                                      {"op": "gamepad_press", "hat": 6}]})
        self.assertEqual(code, 200, res)
        q = self.fw.queue()
        self.assertEqual([(e["tip"], e["x"], e["y"]) for e in q if e["type"] == EV_TOUCH],
                         [(1, 1, 2), (1, 3, 4), (0, 3, 4)])
        self.assertEqual([(e["buttons"], e["hat"]) for e in q if e["type"] == EV_GAMEPAD],
                         [(8, 8), (8, 6), (8, 8)])

    def test_errors_are_step_indexed_and_atomic(self) -> None:
        cases = [
            ([{"op": "key", "key": 4}, {"op": "touch_move", "x": 1, "y": 1}], 409, 1,
             "steps[1]: no touch contact down"),
            ([{"op": "touch_down", "x": 1, "y": 1}, {"op": "touch_up"}, {"op": "touch_move", "x": 1, "y": 1}],
             409, 2, "no touch contact down"),
            ([{"op": "touch_tap", "x": 1}], 400, 0, "steps[0]: missing y"),
            ([{"op": "touch_swipe", "x1": 1, "y1": 1, "x2": 1, "y2": 1, "steps": 99}], 400, 0, "steps out of range"),
            ([{"op": "gamepad_press"}], 400, 0, "gamepad press needs buttons or hat"),
            ([{"op": "gamepad_state", "hat": 9}], 400, 0, "hat out of range"),
            ([{"op": "touch_down", "x": 1, "y": 1, "transport": "ble"}], 409, 0, "ble not connected"),
        ]
        for steps, code_expected, step, error in cases:
            with self.subTest(steps=steps):
                code, res = self.fw.post("/batch", {"steps": steps})
                self.assertEqual((code, res["step"]), (code_expected, step), res)
                self.assertIn(error, res["error"])
                self.assertEqual(self.fw.lib.t_queue_count(), 0)
                self.assertFalse(self.fw.status()["touch_down"])

    def test_pinning_inside_a_batch(self) -> None:
        self.fw.lib.t_set_ble(1)
        code, res = self.fw.post("/batch", {"steps": [{"op": "touch_down", "x": 1, "y": 1, "transport": "ble"},
                                                      {"op": "touch_move", "x": 2, "y": 2},
                                                      {"op": "touch_up"}]})
        self.assertEqual((code, res["usb"], res["ble"]), (200, False, True), res)
        code, res = self.fw.post("/batch", {"transport": "usb", "steps": [
            {"op": "gamepad_state", "buttons": 1, "transport": "ble"}, {"op": "gamepad_release"}]})
        self.assertEqual((code, res["step"]), (409, 1), res)
        self.assertIn("gamepad state held on ble", res["error"])

    def test_hidctl_normalized_batch_is_accepted(self) -> None:
        body = hidctl.normalize_batch([
            {"op": "touch_tap", "x": 0.5, "y": 0.5, "norm": True},
            {"op": "touch_swipe", "x1": 0, "y1": 1, "x2": 1, "y2": 0, "norm": True, "steps": 40,
             "duration_ms": 5000},
            {"op": "gamepad_press", "buttons": "a+dpad_up+dpad_left", "hold_ms": 5000},
            {"op": "gamepad_state", "buttons": ["lb", "rt"], "hat": "down", "lx": -127, "ry": 127},
            {"op": "gamepad_release"},
        ], transport="usb")
        code, res = self.fw.post("/batch", json.dumps(body, separators=(",", ":")))
        self.assertEqual(code, 200, res)
        self.assertEqual(res["events"], 2 + 42 + 2 + 1 + 1)
        q = [e for e in self.fw.queue() if e["type"] == EV_GAMEPAD]
        self.assertEqual([(e["buttons"], e["hat"]) for e in q], [(1, 7), (0, 8), (0x0240, 4), (0, 8)])

    def test_step_byte_limit_matches_hidctl(self) -> None:
        pad = {"op": "gamepad_release", "transport": "usb"}
        base = len(json.dumps(pad, separators=(",", ":")))
        fits = '{"op":"gamepad_release"' + " " * (hidctl.BATCH_STEP_MAX_BYTES - base) + ',"transport":"usb"}'
        self.assertEqual(len(fits), hidctl.BATCH_STEP_MAX_BYTES)
        code, res = self.fw.post("/batch", '{"steps":[' + fits + "]}")
        self.assertEqual(code, 200, res)
        over = fits.replace(" ", "  ", 1)
        code, res = self.fw.post("/batch", '{"steps":[' + over + "]}")
        self.assertEqual(code, 400, res)
        self.assertIn(f"step larger than {hidctl.BATCH_STEP_MAX_BYTES} bytes", res["error"])

    def test_limits_match_hidctl(self) -> None:
        src = (FIRMWARE / "main.c").read_text(encoding="utf-8")
        consts = {k: int(v) for k, v in re.findall(r"#define ((?:TOUCH|GAMEPAD|HOLD|SWIPE)_\w+)\s+(\d+)\n", src)}
        for name in ("TOUCH_HOLD_DEFAULT_MS", "GAMEPAD_HOLD_DEFAULT_MS", "HOLD_MAX_MS", "SWIPE_DURATION_DEFAULT_MS",
                     "SWIPE_DURATION_MIN_MS", "SWIPE_DURATION_MAX_MS", "SWIPE_STEPS_DEFAULT", "SWIPE_STEPS_MIN",
                     "SWIPE_STEPS_MAX"):
            self.assertEqual(consts[name], getattr(hidctl, name), name)
        header = (FIRMWARE / "hid_report_desc.h").read_text(encoding="utf-8")
        self.assertIn(f"#define PH_GAMEPAD_HAT_CENTER {hidctl.GAMEPAD_HAT_CENTER}", header)
        self.assertIn(f"#define PH_GAMEPAD_AXIS_MAX   {hidctl.GAMEPAD_AXIS_MAX}", header)
        self.assertIn(f"#define PH_TOUCH_COORD_MAX   {hidctl.ABS_MAX}", header)


class TouchGamepadReleaseTests(unittest.TestCase):
    """/kbd/release, USB detach and keep-awake never leave a contact down or
    a gamepad off neutral."""

    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def held_touch_and_pad(self, transport: str = "usb") -> None:
        self.fw.post("/touch/down", {"x": 300, "y": 400, "transport": transport})
        self.fw.post("/gamepad/state", {"buttons": 1, "lx": 50, "transport": transport})
        self.fw.run(50)
        self.fw.lib.t_clear_reports()

    def test_kbd_release_lifts_contact_and_neutralises_gamepad(self) -> None:
        self.held_touch_and_pad()
        self.fw.lib.t_set_usb_ready(0)  # a queued move never reaches the host
        self.fw.post("/touch/move", {"x": 900, "y": 900})
        self.fw.lib.t_set_usb_ready(1)
        code, res = self.fw.post("/kbd/release", {})
        self.assertEqual((code, res["usb"]), (200, True))
        st = self.fw.status()
        self.assertEqual((st["touch_down"], st["gamepad_active"]), (False, False))
        self.fw.run(100)
        reps = self.fw.reports()
        touch = [r for r in reps if r["kind"] == "touch"]
        # /kbd/release drops the queued move; the lift goes out at the last
        # position the host actually saw.
        self.assertEqual([(r["tip"], r["x"], r["y"]) for r in touch], [(0, 300, 400)])
        pads = [r for r in reps if r["kind"] == "gamepad"]
        self.assertEqual([(r["buttons"], r["hat"], r["lx"]) for r in pads], [(0, 8, 0)])

    def test_kbd_release_without_touch_or_gamepad_sends_neither(self) -> None:
        self.fw.post("/kbd/release", {})
        self.fw.run(50)
        self.assertEqual([r["kind"] for r in self.fw.reports()], ["kbd", "rel", "consumer"])

    def test_kbd_release_on_ble_and_transport_scope(self) -> None:
        self.fw.lib.t_set_ble(1)
        self.held_touch_and_pad("ble")
        code, _ = self.fw.post("/kbd/release", {"transport": "usb"})
        self.assertEqual(code, 200)
        self.fw.run(50)
        self.assertEqual([r for r in self.fw.reports() if r["kind"] in ("touch", "gamepad")], [])
        self.assertTrue(self.fw.status()["touch_down"])  # still held on BLE
        self.fw.post("/kbd/release", {"transport": "ble"})
        self.fw.run(50)
        rel = [(r["t"], r["kind"]) for r in self.fw.reports() if r["kind"] in ("touch", "gamepad")]
        self.assertEqual(rel, [("ble", "touch"), ("ble", "gamepad")])
        lift = [r for r in self.fw.reports() if r["kind"] == "touch"][0]
        self.assertEqual((lift["tip"], lift["in_range"], lift["x"], lift["y"]), (0, 0, 300, 400))
        self.assertFalse(self.fw.status()["touch_down"])

    def test_usb_detach_releases_touch_and_gamepad(self) -> None:
        self.held_touch_and_pad()
        code, res = self.fw.post("/usb/enable", {"enabled": False})
        self.assertEqual(code, 200)
        self.fw.run(100)
        reps = self.fw.reports()
        self.assertEqual([r["kind"] for r in reps], ["kbd", "rel", "consumer", "touch", "gamepad"])
        self.assertEqual((reps[3]["tip"], reps[3]["in_range"], reps[3]["x"], reps[3]["y"]), (0, 0, 300, 400))
        self.assertEqual((reps[4]["buttons"], reps[4]["hat"], reps[4]["lx"]), (0, 8, 0))
        self.assertEqual(self.fw.lib.t_usb_pullup(), 0)
        st = self.fw.status()
        self.assertEqual((st["touch_down"], st["gamepad_active"]), (False, False))
        # After re-attach nothing is pinned to the old USB session.
        self.fw.post("/usb/enable", {"enabled": True})
        self.fw.run(5)
        self.fw.usb_up()
        code, res = self.fw.post("/touch/move", {"x": 1, "y": 1})
        self.assertEqual(code, 409, res)

    def test_usb_detach_skips_releases_never_sent(self) -> None:
        self.fw.post("/touch/tap", {"x": 1, "y": 1})
        self.fw.post("/gamepad/press", {"buttons": 1})
        self.fw.run(300)
        self.fw.lib.t_clear_reports()
        self.fw.post("/usb/enable", {"enabled": False})
        self.fw.run(100)
        self.assertEqual([r["kind"] for r in self.fw.reports()], ["kbd", "rel", "consumer"])

    def test_keepawake_skips_while_touch_down(self) -> None:
        self.fw.post("/touch/down", {"x": 1, "y": 1})
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5})
        self.fw.run(20)
        self.fw.lib.t_clear_reports()
        self.fw.run(11000)
        self.assertEqual(self.fw.reports(), [])
        self.fw.post("/touch/up", {})
        self.fw.run(5200)
        self.assertEqual([r["kind"] for r in self.fw.reports()], ["touch", "rel", "rel"])

    def test_keepawake_skips_while_ble_contact_delivered(self) -> None:
        self.fw.lib.t_set_ble(1)
        self.fw.post("/touch/down", {"x": 1, "y": 1, "transport": "ble"})
        self.fw.run(20)
        self.fw.post("/kbd/release", {"transport": "usb"})  # commanded state stays; BLE still holds it
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5, "transport": "ble"})
        self.fw.lib.t_clear_reports()
        self.fw.run(11000)
        self.assertEqual([r for r in self.fw.reports() if r["kind"] == "rel" and r["t"] == "ble"], [])


class BleEpochTests(unittest.TestCase):
    """Finding (P1): BLE input is stamped with the verified-connection epoch
    and re-checked under the lock right before sending, so input queued (or
    already popped) for one host never reaches a newly selected host or a
    reconnect."""

    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()
        self.fw.lib.t_set_ble(1)

    def queue_ble_keys_behind_wait(self) -> None:
        code, res = self.fw.post("/batch", {"steps": [{"op": "wait", "ms": 1000},
                                                      {"op": "type", "text": "ab", "transport": "ble"}]})
        self.assertEqual(code, 200, res)
        self.fw.run(2)  # wait consumed; first key-down popped and pending
        self.assertEqual(len(self.fw.queue()), 3)

    def ble_kbd(self) -> list:
        return [r for r in self.fw.reports() if r["t"] == "ble" and r["kind"] == "kbd"]

    def test_link_change_drops_queued_and_popped_ble_input(self) -> None:
        for path, body in (("/ble/select", {"slot": 1}), ("/ble/disconnect", {}), ("/ble/pair", {"slot": 2}),
                           ("/ble/forget", {"slot": 0}), (None, None)):
            with self.subTest(path=path):
                self.setUp()
                self.queue_ble_keys_behind_wait()
                if path:
                    code, res = self.fw.post(path, body)
                    self.assertEqual(code, 200, res)
                    self.assertFalse(self.fw.status()["ble_connected"])  # epoch 0 at once
                self.fw.lib.t_ble_reconnect()  # quick reconnect, before the wait elapses
                self.assertTrue(self.fw.status()["ble_connected"])
                self.fw.run(2000)
                self.assertEqual(self.ble_kbd(), [])
                self.assertEqual(self.fw.lib.t_queue_count(), 0)
                # Input queued on the new connection is delivered.
                code, res = self.fw.post("/kbd/key", {"keys": [5], "transport": "ble"})
                self.assertEqual(code, 200, res)
                self.fw.run(100)
                self.assertEqual([r["keys"][0] for r in self.ble_kbd()], [5, 0])

    def test_events_stamped_with_epoch_when_queued(self) -> None:
        epoch = self.fw.lib.t_ble_epoch()
        self.assertGreater(epoch, 0)
        self.fw.post("/kbd/key", {"keys": [4], "transport": "ble"})
        self.fw.lib.t_ble_reconnect()
        self.assertNotEqual(self.fw.lib.t_ble_epoch(), epoch)
        self.fw.run(100)
        self.assertEqual(self.ble_kbd(), [])

    def test_ble_send_is_epoch_checked_under_lock(self) -> None:
        self.fw.post("/kbd/key", {"keys": [4], "transport": "ble"})
        self.fw.run(50)
        self.assertEqual(len(self.ble_kbd()), 2)
        self.assertEqual(self.fw.lib.t_last_report_lock_depth(), 1)
        src = (FIRMWARE / "main.c").read_text(encoding="utf-8")
        submit = src.split("static int hid_submit(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("cyw43_arch_lwip_begin();", submit)
        self.assertIn("t != HID_TRANSPORT_BLE || ble_epoch_current(ev)", submit)
        self.assertIn("ev->ble_epoch != 0 && ev->ble_epoch == ble_hid_connection_epoch()", src)

    def test_touch_contact_ends_with_slot_switch(self) -> None:
        self.fw.post("/touch/down", {"x": 1, "y": 1, "transport": "ble"})
        self.assertTrue(self.fw.status()["touch_down"])
        self.fw.post("/ble/select", {"slot": 1})
        self.fw.lib.t_ble_reconnect()
        self.assertFalse(self.fw.status()["touch_down"])

    def test_ble_hid_epoch_lifecycle(self) -> None:
        src = (FIRMWARE / "ble_hid.c").read_text(encoding="utf-8")

        def body(sig: str) -> str:
            return src.split(sig, 1)[1].split("\n}\n", 1)[0]

        self.assertIn("conn_epoch = epoch_counter;", body("static void note_verified_connection(void) {"))
        self.assertIn("end_epoch();", body("static void reset_connection_state(void) {"))
        self.assertIn("end_epoch();", body("static void restart_link(void) {"))  # ble_hid_select_slot
        self.assertIn("restart_link();", body("ble_hid_result_t ble_hid_select_slot(int slot) {"))
        for sig in ("ble_hid_result_t ble_hid_start_pairing_ex(", "ble_hid_result_t ble_hid_disconnect(void) {",
                    "ble_hid_result_t ble_hid_forget_slot(int slot) {"):
            self.assertIn("end_epoch();", body(sig), sig)
        # Every gap_disconnect() of a possibly verified link ends the epoch first.
        self.assertIn("end_epoch();\n                gap_disconnect(handle);", src)
        self.assertIn("conn_epoch != 0", body("static bool submit_report("))
        self.assertIn("return ble_hid_connection_epoch() != 0;", body("bool ble_hid_is_connected(void) {"))
        header = (FIRMWARE / "ble_hid.h").read_text(encoding="utf-8")
        self.assertIn("uint32_t ble_hid_connection_epoch(void);", header)


class ReleaseScopeTests(unittest.TestCase):
    """Finding (P1): /kbd/release invalidates an already-popped event, keeps
    the other transport's queued input, and releases by sent state."""

    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def pop_behind_wait(self, step: dict) -> None:
        code, res = self.fw.post("/batch", {"steps": [{"op": "wait", "ms": 1000}, step]})
        self.assertEqual(code, 200, res)
        self.fw.run(2)  # the step's first event is popped and pending

    def test_popped_key_down_never_fires_after_release(self) -> None:
        for transport in ("usb", "ble", None):
            with self.subTest(transport=transport):
                self.setUp()
                self.fw.lib.t_set_ble(1)
                t = transport or "usb"
                self.pop_behind_wait({"op": "key", "key": 4, "action": "down", "transport": t})
                code, res = self.fw.post("/kbd/release", {"transport": transport} if transport else {})
                self.assertEqual(code, 200, res)
                self.fw.run(2000)
                kbd = [r for r in self.fw.reports() if r["kind"] == "kbd" and r["t"] == t]
                self.assertEqual([r["keys"][0] for r in kbd], [0])  # only the release
                self.assertEqual(self.fw.lib.t_queue_count(), 0)

    def test_popped_touch_down_and_gamepad_press_never_fire(self) -> None:
        self.pop_behind_wait({"op": "touch_down", "x": 9, "y": 9, "transport": "usb"})
        self.fw.post("/kbd/release", {"transport": "usb"})
        self.fw.run(2000)
        self.assertFalse([r for r in self.fw.reports() if r["kind"] == "touch" and r["tip"]])
        self.assertFalse(self.fw.status()["touch_down"])
        fw = self.fw = Firmware()
        fw.usb_up()
        self.pop_behind_wait({"op": "gamepad_press", "buttons": 1, "transport": "usb"})
        fw.post("/kbd/release", {})
        fw.run(2000)
        self.assertFalse([r for r in fw.reports() if r["kind"] == "gamepad" and r["buttons"]])

    def test_scoped_release_keeps_other_transport_queue(self) -> None:
        self.fw.lib.t_set_ble(1)
        self.fw.post("/kbd/type", {"text": "ab", "transport": "ble"})
        self.fw.post("/kbd/type", {"text": "cd", "transport": "usb"})
        code, res = self.fw.post("/kbd/release", {"transport": "usb"})
        self.assertEqual((code, res["usb"], res["ble"]), (200, True, False))
        self.fw.run(500)
        ble = [r["keys"][0] for r in self.fw.reports() if r["t"] == "ble" and r["kind"] == "kbd"]
        self.assertEqual(ble, [0x04, 0, 0x05, 0])  # a, b still typed on BLE
        usb = [r for r in self.fw.reports() if r["t"] == "usb"]
        self.assertEqual([r["kind"] for r in usb], ["kbd", "rel", "consumer"])
        self.assertFalse(any(r.get("keys", [0])[0] for r in usb))
        # And the other way round.
        self.fw.lib.t_clear_reports()
        self.fw.post("/kbd/type", {"text": "ab", "transport": "ble"})
        self.fw.post("/kbd/type", {"text": "cd", "transport": "usb"})
        self.fw.post("/kbd/release", {"transport": "ble"})
        self.fw.run(500)
        self.assertEqual([r["keys"][0] for r in self.fw.reports() if r["t"] == "usb" and r["kind"] == "kbd"],
                         [0x06, 0, 0x07, 0])
        self.assertEqual([r["kind"] for r in self.fw.reports() if r["t"] == "ble"], ["kbd", "rel", "consumer"])

    def test_release_keeps_waits_of_other_transport(self) -> None:
        self.fw.lib.t_set_ble(1)
        self.fw.post("/batch", {"steps": [{"op": "key", "key": 4, "transport": "ble"}, {"op": "wait", "ms": 300},
                                          {"op": "key", "key": 5, "transport": "ble"}]})
        self.fw.post("/kbd/release", {"transport": "usb"})
        self.assertEqual([e["type"] for e in self.fw.queue()], [EV_KBD, EV_KBD, EV_WAIT, EV_KBD, EV_KBD,
                                                                EV_KBD, EV_REL, EV_CONSUMER])

    def test_release_lifts_held_absolute_button(self) -> None:
        self.fw.post("/mouse/abs", {"x": 50, "y": 60, "buttons": 1})
        self.fw.run(20)
        self.fw.lib.t_clear_reports()
        self.fw.post("/kbd/release", {"transport": "usb"})
        self.fw.run(50)
        self.assertEqual([(r["kind"], r.get("buttons"), r.get("x"), r.get("y")) for r in self.fw.reports()
                          if r["kind"] in ("rel", "abs")], [("rel", 0, None, None), ("abs", 0, 50, 60)])
        # Nothing held on the absolute interface: no absolute report.
        self.fw.lib.t_clear_reports()
        self.fw.post("/kbd/release", {})
        self.fw.run(50)
        self.assertEqual([r["kind"] for r in self.fw.reports()], ["kbd", "rel", "consumer"])

    def test_release_uses_sent_state_after_popped_press_dropped(self) -> None:
        # A touch-down the host already received is lifted even though the
        # following queued move was dropped.
        self.fw.post("/touch/down", {"x": 3, "y": 4})
        self.fw.run(15)
        self.pop_behind_wait({"op": "touch_move", "x": 7, "y": 8})
        self.fw.lib.t_clear_reports()
        self.fw.post("/kbd/release", {"transport": "usb"})
        self.fw.run(2000)
        touch = [(r["tip"], r["x"], r["y"]) for r in self.fw.reports() if r["kind"] == "touch"]
        self.assertEqual(touch, [(0, 3, 4)])

    def test_full_queue_scoped_release_preserves_other_transport(self) -> None:
        self.fw.lib.t_set_ble(1)
        self.fw.post("/touch/down", {"x": 100, "y": 200, "transport": "usb"})
        self.fw.run(15)
        self.fw.lib.t_clear_reports()
        self.fw.post("/kbd/type", {"text": "a" * 239, "transport": "ble"})
        code, res = self.fw.post("/batch", {"steps": [{"op": "type", "text": "b" * 16, "transport": "ble"}]})
        self.assertEqual(code, 200, res)
        self.assertEqual(self.fw.lib.t_queue_count(), 510)
        # USB-scoped release must NOT widen to BLE or drop any of the 510 BLE events.
        code, res = self.fw.post("/kbd/release", {"transport": "usb"})
        self.assertEqual((code, res["usb"], res["ble"]), (200, True, False), res)
        self.assertEqual(self.fw.lib.t_queue_count(), 510)
        self.assertTrue(all(e["tr"] == TR_BLE for e in self.fw.queue()))
        # Out-of-band USB release drains immediately ahead of the BLE ring.
        self.fw.run(30)
        usb_reports = [r for r in self.fw.reports() if r["t"] == "usb"]
        self.assertEqual([r["kind"] for r in usb_reports], ["kbd", "rel", "consumer", "touch"])
        self.assertEqual((usb_reports[-1]["tip"], usb_reports[-1]["x"], usb_reports[-1]["y"]), (0, 100, 200))

    def test_ble_end_epoch_cancels_deferred_pending_report(self) -> None:
        src = (FIRMWARE / "ble_hid.c").read_text(encoding="utf-8")
        end_fn = src.split("static void end_epoch(void) {", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("conn_epoch = 0;", end_fn)
        self.assertIn("report_pending = false;", end_fn)
        send_fn = src.split("static void send_pending_report(", 1)[1].split("\n}\n", 1)[0]
        self.assertIn("conn_epoch == 0", send_fn)

    def test_suspended_usb_active_ev_does_not_block_oob_ble_release(self) -> None:
        self.fw.lib.t_set_ble(1)
        self.fw.post("/touch/down", {"x": 50, "y": 60, "transport": "ble"})
        self.fw.run(15)
        self.fw.lib.t_clear_reports()
        # Fill the main ring with USB events and suspend USB while active_ev is popped.
        self.fw.post("/kbd/type", {"text": "a" * 239, "transport": "usb"})
        code, res = self.fw.post("/batch", {"steps": [{"op": "type", "text": "b" * 16, "transport": "usb"}]})
        self.assertEqual(code, 200, res)
        self.fw.lib.t_set_usb_suspended(1)
        self.fw.run(1)  # pops first USB event into active_ev, blocked on suspended host
        code, res = self.fw.post("/kbd/release", {"transport": "ble"})
        self.assertEqual((code, res["usb"], res["ble"]), (200, False, True), res)
        self.fw.run(20)
        ble_reports = [r for r in self.fw.reports() if r["t"] == "ble"]
        self.assertEqual([r["kind"] for r in ble_reports], ["kbd", "rel", "consumer", "touch"])
        self.assertEqual((ble_reports[-1]["tip"], ble_reports[-1]["x"], ble_reports[-1]["y"]), (0, 50, 60))


class UsbDetachLatchTests(unittest.TestCase):
    """Finding (P2): a quick USB off -> on still completes the detach cycle
    (release reports, tud_disconnect(), pause) before re-attaching."""

    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def test_off_on_before_power_task_runs(self) -> None:
        self.fw.post("/mouse/move", {"dx": 1, "buttons": 1})
        self.fw.run(10)
        self.fw.lib.t_clear_reports()
        self.fw.post("/usb/enable", {"enabled": False})
        code, res = self.fw.post("/usb/enable", {"enabled": True})
        self.assertEqual((code, res["usb_enabled"]), (200, True))
        self.assertEqual(self.fw.lib.t_usb_ready(), 0)  # nothing routes to USB during the cycle
        code, res = self.fw.post("/kbd/key", {"keys": [4], "transport": "usb"})
        self.assertEqual((code, res["error"]), (409, "usb not mounted"))
        self.fw.run(1)
        self.assertEqual([(r["kind"], r.get("buttons", 0)) for r in self.fw.reports()],
                         [("kbd", 0), ("rel", 0), ("consumer", 0)])
        self.assertEqual((self.fw.lib.t_usb_disconnects(), self.fw.lib.t_usb_pullup()), (1, 0))
        self.fw.run(40)
        self.assertEqual((self.fw.lib.t_usb_pullup(), self.fw.lib.t_usb_connects()), (0, 0))  # detach pause
        self.fw.run(20)
        self.assertEqual((self.fw.lib.t_usb_pullup(), self.fw.lib.t_usb_connects()), (1, 1))
        self.assertEqual(self.fw.lib.t_usb_ready(), 0)
        self.fw.usb_up()
        self.assertEqual(self.fw.lib.t_usb_ready(), 1)

    def test_on_while_release_reports_pending(self) -> None:
        self.fw.lib.t_set_usb_ready(0)  # endpoints busy: the release reports cannot go out yet
        self.fw.post("/usb/enable", {"enabled": False})
        self.fw.run(20)
        self.assertEqual(self.fw.lib.t_usb_detaching(), 1)
        self.fw.post("/usb/enable", {"enabled": True})
        self.fw.lib.t_set_usb_ready(1)
        self.fw.run(1)
        self.assertEqual([r["kind"] for r in self.fw.reports()], ["kbd", "rel", "consumer"])
        self.assertEqual(self.fw.lib.t_usb_disconnects(), 1)
        self.fw.run(100)
        self.assertEqual((self.fw.lib.t_usb_pullup(), self.fw.lib.t_usb_connects(), self.fw.lib.t_usb_detaching()),
                         (1, 1, 0))

    def test_off_on_off_ends_detached(self) -> None:
        for body in ({"enabled": False}, {"enabled": True}, {"enabled": False}):
            self.fw.post("/usb/enable", body)
        self.fw.run(200)
        self.assertEqual((self.fw.lib.t_usb_pullup(), self.fw.lib.t_usb_disconnects(),
                          self.fw.lib.t_usb_connects()), (0, 1, 0))


class StrictJsonKeyTests(unittest.TestCase):
    """Finding (P2): object keys are compared after decoding, and duplicate
    keys (in any spelling) make the body invalid."""

    def setUp(self) -> None:
        self.fw = Firmware()
        self.fw.usb_up()

    def test_escaped_keys_are_decoded(self) -> None:
        raw = '{"tr\\u0061nsport": "ble", "steps": [{"op": "key", "key": 4}]}'
        code, res = self.fw.post("/batch", raw)
        self.assertEqual((code, res["error"]), (409, "steps[0]: ble not connected"), res)  # not ignored
        self.fw.lib.t_set_ble(1)
        code, res = self.fw.post("/batch", raw)
        self.assertEqual((code, res["usb"], res["ble"]), (200, False, True), res)
        code, res = self.fw.post("/batch", '{"steps": [{"\\u006fp": "wait", "m\\u0073": 5, '
                                           '"\\u0074ransport": "bel"}]}')
        self.assertEqual((code, res["error"]), (400, "steps[0]: invalid transport (auto|usb|ble)"), res)
        code, res = self.fw.post("/touch/tap", '{"\\u0078": 12, "y": 34, "transport": "usb"}')
        self.assertEqual((code, res["x"], res["y"]), (200, 12, 34), res)

    def test_duplicate_keys_rejected(self) -> None:
        cases = [
            ("/batch", '{"steps": [{"op": "key", "key": 4}], "steps": []}'),
            ("/batch", '{"transport": "usb", "tr\\u0061nsport": "ble", "steps": [{"op": "key", "key": 4}]}'),
            ("/batch", '{"steps": [{"op": "key", "key": 4, "k\\u0065y": 5}]}'),
            ("/batch", '{"steps": [{"op": "key", "op": "wait", "key": 4}]}'),
            ("/touch/tap", '{"x": 1, "y": 1, "x": 2}'),
            ("/gamepad/state", '{"buttons": 1, "\\u0062uttons": 2}'),
            ("/usb/enable", '{"enabled": true, "\\u0065nabled": false}'),
            ("/keepawake", '{"enabled": true, "interval_s": 5, "interval_s": 6}'),
            # Escaped and raw UTF-8 spellings of the same non-ASCII name.
            ("/keepawake", '{"enabled": true, "\\u00e9": 1, "\u00e9": 2}'),
            ("/keepawake", '{"enabled": true, "\\ud83d\\ude00": 1, "\U0001F600": 2}'),
        ]
        for path, raw in cases:
            with self.subTest(path=path, raw=raw):
                code, res = self.fw.post(path, raw)
                self.assertEqual((code, res["error"]), (400, "invalid JSON body"), res)
                self.assertEqual(self.fw.lib.t_queue_count(), 0)
        st = self.fw.status()
        self.assertEqual((st["usb_enabled"], st["keepawake_enabled"]), (True, False))

    def test_distinct_keys_and_nested_objects_still_valid(self) -> None:
        code, res = self.fw.post("/batch", '{"steps": [{"op": "key", "keys": [4]}, {"op": "key", "keys": [5]}]}')
        self.assertEqual(code, 200, res)
        code, res = self.fw.post("/keepawake", '{"enabled": false, "interval_s": 5, "transport": "usb"}')
        self.assertEqual(code, 200, res)

    def test_key_count_limit(self) -> None:
        keys = ", ".join(f'"k{i}": {i}' for i in range(33))
        code, res = self.fw.post("/keepawake", '{"enabled": true, ' + keys + "}")
        self.assertEqual((code, res["error"]), (400, "invalid JSON body"))


class BatchEventCountTests(unittest.TestCase):
    """Finding (P2): hidctl computes the firmware's exact event expansion and
    refuses a batch that can never fit the 511 usable queue slots."""

    def test_hidctl_count_matches_firmware(self) -> None:
        batches = [
            [{"op": "key", "key": "a"}, {"op": "key", "key": 4, "action": "down"}, {"op": "key", "action": "up"}],
            [{"op": "type", "text": "hello\n"}],
            [{"op": "mouse_move", "dx": 0}, {"op": "mouse_move", "dx": 127}, {"op": "mouse_move", "dx": 128},
             {"op": "mouse_move", "dx": -300, "dy": 1000, "wheel": 5}, {"op": "mouse_move", "pan": 8128}],
            [{"op": "mouse_click"}, {"op": "mouse_click", "count": 3}, {"op": "mouse_scroll", "dy": -2}],
            [{"op": "mouse_abs", "x": 1, "y": 1}, {"op": "mouse_abs", "x": 1, "y": 1, "click": True}],
            [{"op": "consumer", "key": "mute"}, {"op": "wait", "ms": 0}, {"op": "wait", "ms": 5}],
            [{"op": "touch_tap", "x": 1, "y": 1}, {"op": "touch_down", "x": 1, "y": 1},
             {"op": "touch_move", "x": 2, "y": 2}, {"op": "touch_up"},
             {"op": "touch_swipe", "x1": 0, "y1": 0, "x2": 9, "y2": 9},
             {"op": "touch_swipe", "x1": 0, "y1": 0, "x2": 9, "y2": 9, "steps": 40}],
            [{"op": "gamepad_state", "buttons": "a"}, {"op": "gamepad_press", "buttons": "b"},
             {"op": "gamepad_release"}],
            [{"op": "type", "text": "x" * 255}, {"op": "wait", "ms": 1}],  # exactly 511 events
        ]
        for steps in batches:
            with self.subTest(steps=steps):
                fw = Firmware()
                fw.usb_up()
                body = hidctl.normalize_batch(steps, transport="usb")
                code, res = fw.post("/batch", json.dumps(body, separators=(",", ":")))
                self.assertEqual(code, 200, res)
                self.assertEqual(hidctl.batch_event_count(body), res["events"])

    def test_over_capacity_refused_like_firmware(self) -> None:
        steps = [{"op": "type", "text": "x" * 255}, {"op": "wait", "ms": 1}, {"op": "wait", "ms": 1}]
        with self.assertRaisesRegex(ValueError, r"expands to 512 HID events, more than the dongle's 511"):
            hidctl.normalize_batch(steps)
        fw = Firmware()
        fw.usb_up()
        code, res = fw.post("/batch", json.dumps({"steps": steps}))
        self.assertEqual((code, res["events"], res["free"]), (429, 512, 511), res)

    def test_queue_slots_match_firmware(self) -> None:
        src = (FIRMWARE / "main.c").read_text(encoding="utf-8")
        cap = int(re.search(r"#define HID_QUEUE_CAP (\d+)", src).group(1))
        self.assertEqual(hidctl.BATCH_QUEUE_SLOTS, cap - 1)


class HidDescriptorTests(unittest.TestCase):
    """Shared touchscreen / gamepad descriptors (hid_report_desc.h) on USB
    and in the BLE report map, and the source-level USB interface layout."""

    def setUp(self) -> None:
        self.lib = load_fresh_lib()

    def desc(self, which: int) -> list[int]:
        buf = ctypes.create_string_buffer(256)
        n = self.lib.t_desc(which, buf, 256)
        self.assertGreater(n, 0)
        return list(buf.raw[:n])

    def test_usb_touch_descriptor(self) -> None:
        d = self.desc(0)
        info = hid_desc_util.parse_descriptor(d)
        # Windows' touchscreen profile: Report IDs on the top-level collection.
        self.assertEqual(info["bits"], {("in", 1): 56, ("feat", 2): 8})
        self.assertEqual(d[6:8], [0x85, 1])  # input Report ID right after the collection opens
        self.assertIn(bytes([0x85, 2, 0x09, 0x55, 0xB1, 0x02]), bytes(d))  # feature on its own ID
        self.assertEqual(info["app_usages"], [(0x0D, 0x04)])  # Digitizers / Touch Screen
        self.assertEqual(info["collections"], 2)
        for usage in ((0x09, 0x22), (0x09, 0x42), (0x09, 0x32), (0x09, 0x51), (0x09, 0x30), (0x09, 0x31),
                      (0x09, 0x54), (0x09, 0x55)):
            self.assertIn(bytes(usage), bytes(d))
        self.assertIn(bytes([0x26, 0xFF, 0x7F]), bytes(d))  # 0..32767
        # Per-axis physical extent: 0..3000 x 10^-2 cm (0.1 mm), SI linear,
        # declared for X/Y and reset before the contact count.
        xy = bytes([0x09, 0x30, 0x09, 0x31, 0x26, 0xFF, 0x7F, 0x35, 0x00, 0x46, 0xB8, 0x0B, 0x55, 0x0E,
                    0x65, 0x11, 0x75, 0x10, 0x95, 0x02, 0x81, 0x02, 0x65, 0x00, 0x55, 0x00, 0x45, 0x00, 0xC0])
        self.assertIn(xy, bytes(d))
        self.assertLess(bytes(d).index(xy), bytes(d).index(bytes([0x09, 0x54])))
        self.assertEqual(bytes(d).count(bytes([0x65, 0x11])), 1)

    def test_usb_gamepad_descriptor(self) -> None:
        d = self.desc(1)
        info = hid_desc_util.parse_descriptor(d)
        self.assertEqual(info["bits"], {("in", 0): 56})
        self.assertEqual(info["app_usages"], [(0x01, 0x05)])  # Generic Desktop / Game Pad
        for seq in ((0x19, 0x01, 0x29, 0x10), (0x09, 0x39), (0x81, 0x42), (0x09, 0x30, 0x09, 0x31, 0x09, 0x32,
                                                                            0x09, 0x35), (0x15, 0x81, 0x25, 0x7F)):
            self.assertIn(bytes(seq), bytes(d))

    def test_packers(self) -> None:
        out = ctypes.create_string_buffer(7)
        self.lib.t_pack_touch(1, 1, 0, 0x1234, 32767, out)
        self.assertEqual(list(out.raw), [0x03, 0, 0x34, 0x12, 0xFF, 0x7F, 1])
        self.lib.t_pack_touch(0, 0, 200, 40000, 0, out)  # clamped id and x
        self.assertEqual(list(out.raw), [0x00, 127, 0xFF, 0x7F, 0, 0, 1])
        self.lib.t_pack_gamepad(0xA55A, 9, -128, 127, 0, -1, out)  # clamped hat and -128
        self.assertEqual(list(out.raw), [0x5A, 0xA5, 8, 0x81, 0x7F, 0, 0xFF])

    @unittest.skipIf(CC is None, "no host C compiler")
    def test_ble_report_map(self) -> None:
        m = hid_desc_util.ble_report_map()
        legacy = bytes(m[:hid_desc_util.LEGACY_BLE_MAP_LEN])
        import hashlib
        self.assertEqual(hashlib.sha256(legacy).hexdigest(), hid_desc_util.LEGACY_BLE_MAP_SHA256,
                         "Report IDs 1..3 must stay byte-identical to v0.5.0")
        info = hid_desc_util.parse_descriptor(m)
        # BLE keeps the touch input and feature reports on Report ID 4
        # (ble_hid.gatt REPORT_REFERENCE 4, 1 and 4, 3).
        self.assertEqual(info["bits"], {("in", 1): 64, ("out", 1): 8, ("in", 2): 40, ("in", 3): 16,
                                        ("in", 4): 56, ("feat", 4): 8, ("in", 5): 56})
        self.assertEqual(info["app_usages"], [(0x01, 0x06), (0x01, 0x02), (0x0C, 0x01), (0x0D, 0x04),
                                              (0x01, 0x05)])
        # BLE IDs 4 and 5 carry exactly the USB descriptors, with the USB
        # touch Report IDs 1 (input) and 2 (feature) replaced by one ID 4.
        tail = m[hid_desc_util.LEGACY_BLE_MAP_LEN:]
        touch, pad = self.desc(0), self.desc(1)
        feat = bytes(touch).index(bytes([0x85, 2, 0x09, 0x55]))
        ble_touch = touch[:6] + [0x85, 4] + touch[8:feat] + touch[feat + 2:]
        self.assertEqual(tail, ble_touch + pad[:6] + [0x85, 5] + pad[6:])

    def test_usb_descriptor_layout(self) -> None:
        src = (FIRMWARE / "usb_descriptors.c").read_text(encoding="utf-8")
        enum = src.split("enum {", 1)[1].split("};", 1)[0]
        self.assertEqual(re.findall(r"(ITF_NUM_\w+)", enum),
                         ["ITF_NUM_HID_KBD", "ITF_NUM_HID_MOUSE", "ITF_NUM_HID_ABSMOUSE", "ITF_NUM_HID_CONSUMER",
                          "ITF_NUM_HID_TOUCH", "ITF_NUM_HID_GAMEPAD", "ITF_NUM_TOTAL"])
        self.assertIn("ITF_NUM_HID_KBD = 0,", enum)
        for ep in ("EPNUM_HID_KBD       0x81", "EPNUM_HID_MOUSE     0x82", "EPNUM_HID_ABSMOUSE  0x83",
                   "EPNUM_HID_CONSUMER  0x84", "EPNUM_HID_TOUCH     0x85", "EPNUM_HID_GAMEPAD   0x86"):
            self.assertIn(f"#define {ep}", src)
        self.assertIn("#define CONFIG_TOTAL_LEN (TUD_CONFIG_DESC_LEN + 6 * TUD_HID_DESC_LEN)", src)
        self.assertIn(".bcdDevice          = 0x0100,", src)
        # Interfaces 0..3 exactly as in v0.5.0 (boot keyboard with US country code, boot mouse, ...).
        for line in (
            "HID_DESCRIPTOR_WITH_COUNTRY(ITF_NUM_HID_KBD, 4, HID_ITF_PROTOCOL_KEYBOARD, HID_COUNTRY_US,\n"
            "                                sizeof(desc_hid_report_kbd), EPNUM_HID_KBD, CFG_TUD_HID_EP_BUFSIZE, 5),",
            "TUD_HID_DESCRIPTOR(ITF_NUM_HID_MOUSE, 5, HID_ITF_PROTOCOL_MOUSE,\n"
            "                       sizeof(desc_hid_report_mouse), EPNUM_HID_MOUSE, CFG_TUD_HID_EP_BUFSIZE, 5),",
            "TUD_HID_DESCRIPTOR(ITF_NUM_HID_ABSMOUSE, 6, HID_ITF_PROTOCOL_NONE,",
            "TUD_HID_DESCRIPTOR(ITF_NUM_HID_CONSUMER, 7, HID_ITF_PROTOCOL_NONE,",
            "TUD_HID_DESCRIPTOR(ITF_NUM_HID_TOUCH, 8, HID_ITF_PROTOCOL_NONE,",
            "TUD_HID_DESCRIPTOR(ITF_NUM_HID_GAMEPAD, 9, HID_ITF_PROTOCOL_NONE,",
            "TUD_HID_REPORT_DESC_KEYBOARD()", "TUD_HID_REPORT_DESC_MOUSE()", "TUD_HID_REPORT_DESC_ABSMOUSE()",
            "TUD_HID_REPORT_DESC_CONSUMER()", "PH_HID_REPORT_DESC_GAMEPAD()",
            "PH_HID_REPORT_DESC_TOUCH(PH_HID_REPORT_ID(PH_TOUCH_USB_REPORT_ID),\n"
            "                             PH_HID_REPORT_ID(PH_TOUCH_USB_FEATURE_REPORT_ID))",
        ):
            self.assertIn(line, src)
        tusb = (FIRMWARE / "tusb_config.h").read_text(encoding="utf-8")
        self.assertIn("#define CFG_TUD_HID            6", tusb)
        # 7-byte touch report plus its Report ID byte.
        self.assertGreaterEqual(int(re.search(r"#define CFG_TUD_HID_EP_BUFSIZE (\d+)", tusb).group(1)), 8)
        main_c = (FIRMWARE / "main.c").read_text(encoding="utf-8")
        self.assertIn("#define HID_ITF_TOUCH    4", main_c)
        self.assertIn("#define HID_ITF_GAMEPAD  5", main_c)

    def test_ble_gatt_appends_reports_and_keeps_slot_store(self) -> None:
        gatt = (FIRMWARE / "ble_hid.gatt").read_text(encoding="utf-8")
        refs = re.findall(r"^REPORT_REFERENCE, READ, (\d+), (\d+)", gatt, re.M)
        self.assertEqual(refs, [("1", "1"), ("1", "2"), ("2", "1"), ("3", "1"), ("4", "1"), ("4", "3"), ("5", "1")])
        # New report characteristics come after the HID Control Point (the
        # last v0.5.0 attribute), so earlier handles do not move.
        self.assertLess(gatt.index("HID_CONTROL_POINT"), gatt.index("REPORT_REFERENCE, READ, 4, 1"))
        src = (FIRMWARE / "ble_hid.c").read_text(encoding="utf-8")
        self.assertIn("#define HID_REPORT_COUNT 7", src)
        self.assertIn("#define HID_FW_VERSION_BCD 0x0902", src)
        self.assertIn('#define HID_FW_VERSION_STRING "0.9.2"', src)
        self.assertIn("hids_device_register_get_report_callback(get_report_callback);", src)
        v1 = src.split("typedef struct {\n    char name[BLE_SLOT_NAME_MAX];", 1)[1].split("} slot_store_v1_t;", 1)[0]
        self.assertEqual(v1, "\n    uint8_t paired;\n    uint8_t peer_addr_type;\n    uint8_t peer_addr[6];\n"
                             "} slot_rec_t;\n\ntypedef struct {\n    uint32_t magic;\n    uint16_t version;\n"
                             "    uint16_t length;\n    uint8_t active_slot;\n    uint8_t reserved[3];\n"
                             "    slot_rec_t slots[SLOT_STORE_V1_SLOT_COUNT];\n    uint32_t crc32;\n")
        v2 = src.split("} slot_store_v1_t;\n\ntypedef struct {", 1)[1].split("} slot_store_t;", 1)[0]
        self.assertEqual(v2, "\n    uint32_t magic;\n    uint16_t version;\n    uint16_t length;\n"
                             "    uint8_t active_slot;\n    uint8_t led_mode;\n"
                             "    uint16_t slot_standard_mask; // bit N = 1 -> standard (iOS-safe, no gamepad); 0 -> full (pre-0.9.0 v2 reserved=0 stays full)\n"
                             "    slot_rec_t slots[BLE_SLOT_COUNT];\n    uint32_t crc32;\n")
        self.assertIn("#define SLOT_STORE_MAGIC         0x534C4248u", src)
        self.assertIn("#define SLOT_STORE_V1_VERSION    1u", src)
        self.assertIn("#define SLOT_STORE_VERSION       2u", src)
        self.assertIn("#define SLOT_STORE_EXT_MAGIC     0x584C4248u", src)
        self.assertIn("#define SLOT_STORE_EXT_VERSION   1u", src)
        for fn in ("ble_hid_send_touch", "ble_hid_send_gamepad", "ble_hid_touch_held", "ble_hid_gamepad_active",
                   "ble_hid_has_touch", "ble_hid_has_gamepad",
                   "ble_hid_get_led_mode", "ble_hid_set_led_mode", "ble_hid_store_init", "ble_hid_store_writable"):
            self.assertIn(fn, (FIRMWARE / "ble_hid.h").read_text(encoding="utf-8"))


class LedModeTests(unittest.TestCase):
    def test_get_and_post_led_modes_and_status(self) -> None:
        fw = Firmware()
        fw.lib.t_set_wifi_connected(1)
        fw.usb_up()
        fw.lib.t_set_now_ms(5000)

        # Before led_task() has applied GPIO state, led_on reflects applied state (False).
        code, res = fw.call("GET", "/led")
        self.assertEqual((code, res), (200, {"ok": True, "mode": "auto", "led_on": False}))

        # Once led_task() applies GPIO, GET /led and GET /status report applied True.
        fw.lib.t_led_task()
        self.assertEqual(fw.lib.t_led_gpio(), 1)
        code, res = fw.call("GET", "/led")
        self.assertEqual((code, res), (200, {"ok": True, "mode": "auto", "led_on": True}))

        # POST /led updates mode immediately; led_on stays at last applied GPIO state
        # until led_task() runs on the main loop.
        code, res = fw.post("/led", {"mode": "off"})
        self.assertEqual((code, res), (200, {"ok": True, "mode": "off", "led_on": True}))
        fw.lib.t_led_task()
        self.assertEqual(fw.lib.t_led_gpio(), 0)
        code, res = fw.call("GET", "/led")
        self.assertEqual((code, res), (200, {"ok": True, "mode": "off", "led_on": False}))
        st = fw.status()
        self.assertEqual((st["led_mode"], st["led_on"]), ("off", False))

        code, res = fw.post("/led", {"mode": "on"})
        self.assertEqual((code, res), (200, {"ok": True, "mode": "on", "led_on": False}))
        fw.lib.t_led_task()
        self.assertEqual(fw.lib.t_led_gpio(), 1)
        code, res = fw.call("GET", "/led")
        self.assertEqual((code, res), (200, {"ok": True, "mode": "on", "led_on": True}))
        st = fw.status()
        self.assertEqual((st["led_mode"], st["led_on"]), ("on", True))

        code, res = fw.post("/led", {"mode": "auto"})
        self.assertEqual((code, res), (200, {"ok": True, "mode": "auto", "led_on": True}))
        fw.lib.t_led_task()
        self.assertEqual(fw.lib.t_led_gpio(), 1)

    def test_post_led_unwritable_store_returns_503(self) -> None:
        fw = Firmware()
        fw.lib.t_set_store_writable(0)
        code, res = fw.post("/led", {"mode": "off"})
        self.assertEqual((code, res), (503, {"ok": False, "error": "persistent storage unavailable"}))
        # Mode was not mutated when persistent storage is unavailable.
        self.assertEqual(fw.call("GET", "/led")[1]["mode"], "auto")
        # Invalid requests still fail validation with 400.
        code, _ = fw.post("/led", {"mode": "blink"})
        self.assertEqual(code, 400)

    def test_led_requires_authentication(self) -> None:
        fw = Firmware()
        for method, body in (("GET", b""), ("POST", b'{"mode":"off"}')):
            req = http_request(method, "/led", body).replace(TOKEN.encode(), b"wrong-token")
            code, res = fw.http(req)
            self.assertEqual((code, res["error"]), (401, "unauthorized"))

    def test_post_led_strict_json_validation(self) -> None:
        fw = Firmware()
        for raw, err in (
            ("", "invalid JSON"),
            ("[]", "invalid JSON"),
            ("{", "invalid JSON"),
            ('{"mode":"off"} trailing', "invalid JSON"),
            ("{}", "missing mode"),
            ('{"mode":"blink"}', "invalid mode"),
            ('{"mode":"auto_extra"}', "invalid mode"),
            ('{"mode":1}', "invalid mode"),
            ('{"mode":true}', "invalid mode"),
            ('{"mode":"off","extra":1}', "unknown field: extra"),
            ('{"mode":"off","mode":"on"}', "invalid JSON"),
            ('{"mode":"off","m\\u006fde":"on"}', "invalid JSON"),
            ('"{\\"mode\\":\\"off\\"}"', "invalid JSON"),
        ):
            with self.subTest(body=raw):
                code, res = fw.post("/led", raw)
                self.assertEqual(code, 400, (raw, res))
                self.assertIn(err, res["error"])
        # Default mode unchanged after all rejected requests.
        self.assertEqual(fw.call("GET", "/led")[1]["mode"], "auto")

    def test_led_task_auto_off_on_patterns(self) -> None:
        fw = Firmware()
        # Mode off: always 0 across pairing, wifi-connecting, disconnected, and ready.
        fw.post("/led", {"mode": "off"})
        for pairing, wifi, usb, now_ms in (
            (1, 0, 0, 20), (0, 0, 0, 50), (0, 1, 0, 100), (0, 1, 1, 5000),
        ):
            fw.lib.t_set_ble_pairing(pairing)
            fw.lib.t_set_wifi_connected(wifi)
            if usb:
                fw.usb_up()
            else:
                fw.lib.t_usb_unplug()
            fw.lib.t_set_now_ms(now_ms)
            fw.lib.t_led_task()
            self.assertEqual(fw.lib.t_led_gpio(), 0)

        # Mode on: always 1 even during HID activity dip and off-phases.
        fw.post("/led", {"mode": "on"})
        fw.lib.t_set_ble_pairing(0)
        fw.lib.t_set_wifi_connected(1)
        fw.usb_up()
        fw.lib.t_set_now_ms(5010)
        fw.lib.t_set_last_hid_activity_ms(5000)  # inside 40 ms dip window
        fw.lib.t_led_task()
        self.assertEqual(fw.lib.t_led_gpio(), 1)
        fw.lib.t_set_wifi_connected(0)
        fw.lib.t_set_now_ms(200)  # off phase of 150 ms wifi fast blink
        fw.lib.t_led_task()
        self.assertEqual(fw.lib.t_led_gpio(), 1)

        # Mode auto: pairing double-blink, Wi-Fi fast blink, disconnected slow blink, ready + 40 ms dip.
        fw.post("/led", {"mode": "auto"})
        # Pairing double-blink (on 0..79, off 80..159, on 160..239, off 240..999).
        fw.lib.t_set_ble_pairing(1)
        for t, expected in ((10, 1), (100, 0), (200, 1), (400, 0)):
            fw.lib.t_set_now_ms(t)
            fw.lib.t_led_task()
            self.assertEqual(fw.lib.t_led_gpio(), expected, f"pairing t={t}")

        # Wi-Fi connecting fast blink (150 ms).
        fw.lib.t_set_ble_pairing(0)
        fw.lib.t_set_wifi_connected(0)
        for t, expected in ((0, 1), (150, 0), (300, 1)):
            fw.lib.t_set_now_ms(t)
            fw.lib.t_led_task()
            self.assertEqual(fw.lib.t_led_gpio(), expected, f"wifi t={t}")

        # Wi-Fi connected, no USB/BLE: slow blink (900 ms).
        fw.lib.t_set_wifi_connected(1)
        fw.lib.t_usb_unplug()
        fw.lib.t_set_ble(0)
        for t, expected in ((100, 1), (950, 0), (1850, 1)):
            fw.lib.t_set_now_ms(t)
            fw.lib.t_led_task()
            self.assertEqual(fw.lib.t_led_gpio(), expected, f"idle t={t}")

        # Ready (Wi-Fi + USB): solid ON with 40 ms activity dip.
        fw.usb_up()
        fw.lib.t_set_last_hid_activity_ms(5000)
        for t, expected in ((5010, 0), (5039, 0), (5040, 1), (6000, 1)):
            fw.lib.t_set_now_ms(t)
            fw.lib.t_led_task()
            self.assertEqual(fw.lib.t_led_gpio(), expected, f"ready t={t}")


class BleSlots16Tests(unittest.TestCase):
    def test_ble_endpoints_accept_slots_0_through_15_and_reject_16(self) -> None:
        fw = Firmware()
        for slot in (0, 6, 15):
            code, res = fw.post("/ble/pair", {"slot": slot, "name": f"host-{slot}"})
            self.assertEqual((code, res["ok"], res["slot"]), (200, True, slot))
            code, res = fw.post("/ble/select", {"slot": slot})
            self.assertEqual((code, res["ok"], res["slot"]), (200, True, slot))
            code, res = fw.post("/ble/forget", {"slot": slot})
            self.assertEqual((code, res["ok"], res["slot"]), (200, True, slot))
        for bad in (-1, 16, 99):
            for path in ("/ble/pair", "/ble/select", "/ble/forget"):
                code, res = fw.post(path, {"slot": bad})
                self.assertEqual(code, 400, (path, bad, res))
                self.assertIn("0-15", res["error"])

    def test_16_max_length_slots_fit_lan_http_response_without_truncation(self) -> None:
        fw = Firmware()
        slots = [
            {"slot": i, "name": f"slot-{i:02d}-" + ("x" * 23), "paired": True, "active": i == 15,
             "addr": f"c{i % 10}:11:22:33:44:{i:02x}"}
            for i in range(16)
        ]
        self.assertTrue(all(len(s["name"]) == 31 for s in slots))
        payload = json.dumps({
            "ok": True, "enabled": True, "active_slot": 15, "connected": False,
            "pairing": True, "pairing_remaining_s": 300, "state": "advertising",
            "error": "firmware image overlaps slot flash sector",
            "adv_mode": "undirected", "last_connected_ms": 4294967295,
            "last_disconnect_reason": 255, "connect_count": 4294967295, "slots": slots,
        }, separators=(",", ":"))
        self.assertGreater(len(payload), 1536)  # would have overflowed pre-0.8.0 buffer
        fw.lib.t_set_slots_json(payload.encode())
        code, body = fw.http(http_request("GET", "/ble/slots"))
        self.assertEqual(code, 200)
        self.assertEqual(len(body["slots"]), 16)
        self.assertEqual(body["slots"][15]["name"], slots[15]["name"])

    def test_ble_profile_endpoints_and_gamepad_gating(self) -> None:
        fw = Firmware()
        fw.lib.t_set_ble(1)

        # Standard profile blocks BLE gamepad (/gamepad/press and /batch) with 409,
        # while USB gamepad remains unaffected.
        fw.lib.t_set_ble_profile(0)
        st = fw.status()
        self.assertEqual(st["ble_profile"], "standard")
        self.assertEqual(st["ble_cccd_mask"], 0x003E)
        code, res = fw.post("/gamepad/press", {"buttons": 1, "transport": "ble"})
        self.assertEqual(code, 409)
        self.assertIn("profile", res["error"])
        code, res = fw.post("/batch", {"transport": "ble", "steps": [{"op": "gamepad_press", "buttons": 1}]})
        self.assertEqual(code, 409)
        self.assertIn("profile", res["error"])

        # USB gamepad still works even when BLE slot profile is 'standard'.
        fw.lib.t_usb_enumerate()
        code, res = fw.post("/gamepad/press", {"buttons": 1, "transport": "usb"})
        self.assertEqual((code, res["ok"], res["transport"]), (200, True, "usb"))

        # POST /ble/profile switches unpaired slot to 'full' (re_pair_required=False) and enables BLE gamepad.
        code, res = fw.post("/ble/profile", {"slot": 5, "profile": "full"})
        self.assertEqual((code, res["ok"], res["profile"], res["updated"], res["re_pair_required"]),
                         (200, True, "full", True, False))
        code, res = fw.post("/gamepad/press", {"buttons": 1, "transport": "ble"})
        self.assertEqual((code, res["ok"], res["transport"]), (200, True, "ble"))

        # Changing profile on an already-paired slot flags re_pair_required=True; idempotent change is False.
        fw.lib.t_set_ble_paired(1)
        code, res = fw.post("/ble/profile", {"slot": 5, "profile": "full"})
        self.assertEqual((code, res["ok"], res["re_pair_required"]), (200, True, False))
        code, res = fw.post("/ble/profile", {"slot": 5, "profile": "standard"})
        self.assertEqual((code, res["ok"], res["profile"], res["re_pair_required"]), (200, True, "standard", True))
        fw.lib.t_set_ble_paired(0)

        # Changing profile while pairing is active is rejected with 409.
        fw.lib.t_set_ble_pairing(1)
        code, res = fw.post("/ble/profile", {"slot": 5, "profile": "full"})
        self.assertEqual(code, 409)
        self.assertIn("pairing", res["error"])
        fw.lib.t_set_ble_pairing(0)

        # Malformed or ambiguous slot selectors must be rejected with 400 (never fall back to name).
        for bad_sel in ({"slot": "bad", "name": "pixel9", "profile": "full"},
                        {"slot": 5, "name": "pixel9", "profile": "full"},
                        {"slot": "bad", "profile": "full"}):
            code, res = fw.post("/ble/profile", bad_sel)
            self.assertEqual(code, 400, (bad_sel, res))

        # Nested "profile" keys in unrelated objects must not be read (top-level JSON members only).
        code, res = fw.post("/ble/pair", {"slot": 1, "metadata": {"profile": "full"}})
        self.assertEqual((code, res["ok"], res["profile"]), (200, True, "standard"))
        code, res = fw.post("/ble/profile", {"slot": 5, "metadata": {"profile": "full"}})
        self.assertEqual(code, 400)
        code, res = fw.post("/ble/pair", '{"slot": 1, "profile": "full"} garbage')
        self.assertEqual(code, 400)

        # Invalid profile is rejected with 400.
        code, res = fw.post("/ble/profile", {"slot": 5, "profile": "turbo"})
        self.assertEqual(code, 400)
        code, res = fw.post("/ble/pair", {"slot": 1, "name": "iphone", "profile": "turbo"})
        self.assertEqual(code, 400)

        # POST /ble/pair defaults to 'standard' and accepts explicit 'desktop' and 'full'.
        code, res = fw.post("/ble/pair", {"slot": 1, "name": "iphone"})
        self.assertEqual((code, res["ok"], res["profile"]), (200, True, "standard"))
        code, res = fw.post("/ble/pair", {"slot": 3, "name": "chromebook", "profile": "desktop"})
        self.assertEqual((code, res["ok"], res["profile"]), (200, True, "desktop"))
        code, res = fw.post("/ble/pair", {"slot": 5, "name": "pixel9", "profile": "full"})
        self.assertEqual((code, res["ok"], res["profile"]), (200, True, "full"))

    def test_desktop_profile_blocks_ble_touch_and_gamepad_single_and_atomic_batch(self) -> None:
        fw = Firmware()
        fw.lib.t_set_ble(1)
        fw.lib.t_set_ble_profile(2)  # BLE_HID_PROFILE_DESKTOP
        st = fw.status()
        self.assertEqual(st["ble_profile"], "desktop")

        # Single BLE touch endpoints (explicit transport=ble AND auto when USB unmounted) return 409.
        for path, body in (
            ("/touch/tap", {"x": 1000, "y": 2000, "transport": "ble"}),
            ("/touch/tap", {"x": 1000, "y": 2000}),  # auto resolves to BLE
            ("/touch/down", {"x": 1000, "y": 2000, "transport": "ble"}),
            ("/touch/up", {"transport": "ble"}),
            ("/touch/swipe", {"x1": 100, "y1": 100, "x2": 500, "y2": 500, "transport": "ble"}),
        ):
            code, res = fw.post(path, body)
            self.assertEqual(code, 409, (path, body, res))
            self.assertIn("profile", res["error"])
            self.assertIn("touch", res["error"])

        # Single BLE gamepad endpoints also return 409 on 'desktop'.
        for path, body in (
            ("/gamepad/press", {"buttons": 1, "transport": "ble"}),
            ("/gamepad/state", {"buttons": 1}),
            ("/gamepad/release", {"transport": "ble"}),
        ):
            code, res = fw.post(path, body)
            self.assertEqual(code, 409, (path, body, res))
            self.assertIn("profile", res["error"])
            self.assertIn("gamepad", res["error"])

        # Atomic /batch rejection: a valid mouse_move/key step before an unsupported touch/gamepad
        # step must fail whole with 409 and enqueue ZERO events.
        for steps in (
            [{"op": "mouse_move", "dx": 10, "dy": -5}, {"op": "touch_tap", "x": 100, "y": 200}],
            [{"op": "key", "key": 0x04}, {"op": "gamepad_press", "buttons": 1}],
        ):
            fw.lib.t_clear_reports()
            code, res = fw.post("/batch", {"transport": "ble", "steps": steps})
            self.assertEqual((code, res["ok"], res["step"]), (409, False, 1), (steps, res))
            self.assertIn("profile", res["error"])
            self.assertEqual(fw.lib.t_queue_count(), 0)
            fw.run(100)
            self.assertEqual(fw.reports(), [])

        # BLE relative mouse, keyboard, and consumer still work cleanly on 'desktop'.
        fw.lib.t_clear_reports()
        code, res = fw.post("/batch", {
            "transport": "ble",
            "steps": [
                {"op": "mouse_move", "dx": 12, "dy": -8},
                {"op": "key", "key": 0x04},
                {"op": "consumer", "usage": 0x00E2},
            ],
        })
        self.assertEqual((code, res["ok"], res["ble"]), (200, True, True))
        fw.run(200)
        kinds = [r["kind"] for r in fw.reports()]
        self.assertIn("rel", kinds)
        self.assertIn("kbd", kinds)
        self.assertIn("consumer", kinds)

        # USB touch and gamepad remain completely unaffected while BLE slot is 'desktop'.
        fw.usb_up()
        code, res = fw.post("/touch/tap", {"x": 1000, "y": 2000, "transport": "usb"})
        self.assertEqual((code, res["ok"], res["transport"]), (200, True, "usb"))
        code, res = fw.post("/gamepad/press", {"buttons": 1, "transport": "usb"})
        self.assertEqual((code, res["ok"], res["transport"]), (200, True, "usb"))
        # Auto transport prefers mounted USB, so touch also works over auto when USB is mounted.
        code, res = fw.post("/touch/tap", {"x": 2000, "y": 3000})
        self.assertEqual((code, res["ok"], res["transport"]), (200, True, "usb"))

        # Switching paired slot between standard <-> desktop reports re_pair_required accurately.
        fw.lib.t_set_ble_paired(1)
        code, res = fw.post("/ble/profile", {"slot": 3, "profile": "desktop"})
        self.assertEqual((code, res["ok"], res["profile"], res["re_pair_required"]), (200, True, "desktop", False))
        code, res = fw.post("/ble/profile", {"slot": 3, "profile": "standard"})
        self.assertEqual((code, res["ok"], res["profile"], res["re_pair_required"]), (200, True, "standard", True))
        # On 'standard', BLE touch is now allowed while BLE gamepad stays blocked.
        code, res = fw.post("/touch/tap", {"x": 500, "y": 500, "transport": "ble"})
        self.assertEqual((code, res["ok"], res["transport"]), (200, True, "ble"))
        code, res = fw.post("/gamepad/press", {"buttons": 1, "transport": "ble"})
        self.assertEqual(code, 409)
        code, res = fw.post("/ble/profile", {"slot": 3, "profile": "desktop"})
        self.assertEqual((code, res["ok"], res["profile"], res["re_pair_required"]), (200, True, "desktop", True))
        fw.lib.t_set_ble_paired(0)


if __name__ == "__main__":
    unittest.main()
