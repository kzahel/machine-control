"""Host-side tests for firmware/main.c (POST /batch, /usb/enable, /keepawake,
named consumer keys, /status fields, and the main-loop queue drainer).

The real main.c is compiled with the host C compiler against stubs in
tests/firmware_host/main_stubs/ (TinyUSB, lwIP, CYW43, BLE HID) and driven
through ctypes with a fake clock and fake USB/BLE hosts. Skipped when no C
compiler is available. No network or hardware is used.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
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
import hidctl  # noqa: E402

EV_KBD, EV_REL, EV_ABS, EV_CONSUMER, EV_WAIT = 1, 2, 3, 4, 5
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
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError(f"harness build failed:\n{res.stderr}")
    own = [line for line in res.stderr.splitlines() if "firmware/main.c" in line and "warning" in line]
    if own:
        raise AssertionError("main.c warnings:\n" + "\n".join(own))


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
        fits = hidctl.normalize_batch([{"op": "type", "text": "\n" * 488 + "a" * 24}])
        raw = json.dumps(fits, separators=(",", ":"))
        code, res = self.fw.post("/batch", raw)
        self.assertEqual((code, res["error"]), (429, "queue full"), res)  # validated; 1024 events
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
        self.assertEqual(st["version"], "0.5.0")
        for key, value in (("usb_enabled", True), ("ble_adv_mode", "undirected"), ("ble_connect_count", 2),
                           ("ble_last_connected_ms", 1234), ("ble_last_disconnect_reason", 0x13),
                           ("keepawake_enabled", False), ("keepawake_interval_s", 60),
                           ("keepawake_transport", "auto"), ("keepawake_nudges", 0)):
            self.assertEqual(st[key], value, key)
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

    def test_only_direct_step_members_are_read(self) -> None:
        cases = [
            ({"op": "wait", "meta": {"ms": 5}}, "missing ms"),
            ({"op": "key", "opts": {"key": 4}}, "needs key, keys or modifiers"),
            ({"op": "type", "meta": {"text": "x"}}, "missing text"),
            ({"meta": {"op": "wait"}, "ms": 1}, "missing op"),
            ({"op": "consumer", "meta": {"usage": 0xE9}}, "missing usage or key"),
            ({"op": "key", "key": 4, "meta": {"key": 5, "keys": [6]}}, None),
        ]
        for step, error in cases:
            with self.subTest(step=step):
                if error:
                    self.assert_batch_rejected(json.dumps({"steps": [step]}), error)
                else:
                    code, res = self.fw.post("/batch", {"steps": [step]})
                    self.assertEqual(code, 200, res)
                    self.assertEqual([e["keys"][0] for e in self.fw.queue()], [4, 0])
        # Nested integers are neither validated nor used as the step's fields.
        fw = Firmware()
        fw.usb_up()
        code, res = fw.post("/batch", {"steps": [{"op": "mouse_move", "dx": 2, "meta": {"dx": 9000, "dy": 5}},
                                                 {"op": "key", "key": 4, "x": {"hold_ms": 1}}]})
        self.assertEqual(code, 200, res)
        q = fw.queue()
        self.assertEqual((q[0]["b"], q[0]["c"]), (2, 0))
        self.assertEqual(q[1]["delay"], 20)
        # A nested "transport" must not reroute the step (BLE is down here).
        fw = Firmware()
        fw.usb_up()
        code, res = fw.post("/batch", {"steps": [{"op": "key", "key": 4, "meta": {"transport": "ble"}}]})
        self.assertEqual(code, 200, res)
        self.assertEqual((res["usb"], res["ble"]), (True, False))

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
        code, res = self.fw.post("/batch", '{"steps": [' + ok + '], "x": "\\u0001\\u0020"}')
        self.assertEqual(code, 200, res)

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
                           ('{"meta": {"enabled": false}}', "missing enabled"),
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
        self.assertEqual((code, res["usb_enabled"]), (200, False))

    def test_keepawake_strict_fields(self) -> None:
        for raw, error in (('{"enabled": true} garbage', "invalid JSON body"),
                           ('{"enabled": true, "interval_s": 5x}', "invalid JSON body"),
                           ('{"enabled": true, "interval_s": 5.0}', "interval_s must be 5-3600"),
                           ('{"enabled": true, "interval_s": "10"}', "interval_s must be 5-3600"),
                           ('{"cfg": {"enabled": true}}', "missing enabled"),
                           ('{"enabled": "true"}', "missing enabled")):
            with self.subTest(raw=raw):
                code, res = self.fw.post("/keepawake", raw)
                self.assertEqual(code, 400, res)
                self.assertIn(error, res["error"])
        self.assertFalse(self.fw.status()["keepawake_enabled"])
        # A nested transport/interval is not a setting.
        code, res = self.fw.post("/keepawake", {"enabled": True, "x": {"interval_s": 7, "transport": "ble"}})
        self.assertEqual(code, 200, res)
        self.assertEqual((res["keepawake_interval_s"], res["keepawake_transport"]), (60, "auto"))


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

    def test_nudge_submitted_under_lock_real_input_not(self) -> None:
        self.fw.post("/keepawake", {"enabled": True, "interval_s": 5})
        self.fw.run(5200)
        self.assertEqual(len(self.fw.reports()), 2)
        self.assertEqual(self.fw.lib.t_last_report_lock_depth(), 1)
        self.fw.post("/kbd/key", {"keys": [4]})
        self.fw.run(50)
        self.assertEqual(self.fw.lib.t_last_report_lock_depth(), 0)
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


if __name__ == "__main__":
    unittest.main()
