"""Unit tests for providers/usb-hid/scripts/hidctl.py (no network, no real secrets)."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # hid_desc_util

import hidctl  # noqa: E402

FAKE_TOKEN = "tok-" + "f" * 60
FAKE_WIFI_PASSWORD = "wifi-pass-do-not-print-0123"
FAKE_RELAY_CLIENT_TOKEN = "relay-client-" + "c" * 40
FAKE_RELAY_DEVICE_TOKEN = "relay-device-" + "d" * 40


def _load_build_script():
    spec = importlib.util.spec_from_file_location("build_and_flash", SCRIPTS / "build-and-flash.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_and_flash = _load_build_script()


def uf2_block(index, count, data, *, family=0xE48BFF59, address=None, flags=0x2000) -> bytes:
    if address is None:
        address = 0x10000000 + 256 * index
    header = struct.pack("<8I", 0x0A324655, 0x9E5D5157, flags, address, len(data), index, count, family)
    return header + data.ljust(476, b"\0") + struct.pack("<I", 0x0AB16F30)


class OtaCliTests(unittest.TestCase):
    def setUp(self) -> None:
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "image.bin"
        self.image = bytes(range(256)) * 25 + b"last"
        self.path.write_bytes(self.image)
        self.status = {"ok": True, "partition_table": True, "active_partition": 0, "target_partition": 1,
                       "target_size": 0x1FC000, "pending_buy": False, "state": "idle"}
        self.commit = {"ok": True, "rebooting": "ota", "target_partition": 1}
        self.parser = hidctl.build_parser()

    def flash(self, call, *flags):
        return hidctl.dispatch(self.parser.parse_args(["ota", "flash", str(self.path), *flags]), call)

    def test_extracts_contiguous_rp2350_uf2_with_sdk_e10_marker(self) -> None:
        early = uf2_block(0, 2, b"A" * 256)
        late = uf2_block(1, 2, b"B" * 256)
        sdk_e10 = bytearray(uf2_block(0, 2, b"\xef" * 256, family=0xE48BFF57, flags=0xA000, address=0x10FFFF00))
        struct.pack_into("<I", sdk_e10, 288, 0x9957E304)
        self.assertEqual(hidctl.uf2_to_bin(sdk_e10 + late + early), b"A" * 256 + b"B" * 256)
        self.path = self.path.with_suffix(".uf2")
        self.path.write_bytes(sdk_e10 + early + late)
        self.assertEqual(hidctl.read_ota_image(self.path), b"A" * 256 + b"B" * 256)

    def test_rejects_wrong_family_gaps_duplicates_and_oversized_images(self) -> None:
        page = b"A" * 256
        first = uf2_block(0, 2, page)
        bad_images = [
            b"", first[:-1], b"x" + first[1:], first,
            first + first, first + uf2_block(1, 2, page, address=0x10000200),
            first + uf2_block(1, 2, page, family=0xE48BFF58),
            first + uf2_block(1, 2, page, family=0xE48BFF57, address=0x10FFFF00),
            uf2_block(0, 8129, page),
        ]
        for raw in bad_images:
            with self.subTest(bytes=len(raw)), self.assertRaises(ValueError):
                hidctl.uf2_to_bin(raw)
        for size in (255, hidctl.OTA_SLOT_BYTES + 1):
            with self.path.open("wb") as f:
                f.truncate(size)
            with self.assertRaises(ValueError):
                hidctl.read_ota_image(self.path)

    def test_status_and_abort_use_shared_api_routes(self) -> None:
        call = mock.Mock(return_value={"ok": True})
        for name, method, payload in (("status", "GET", None), ("abort", "POST", {})):
            self.assertEqual(hidctl.dispatch(self.parser.parse_args(["ota", name]), call), {"ok": True})
            call.assert_called_with(method, f"/ota/{name}", payload)

    def test_dry_run_checks_target_and_never_posts(self) -> None:
        call = mock.Mock(return_value=self.status)
        result = self.flash(call, "--dry-run")
        self.assertEqual(result, {"ok": True, "dry_run": True, "size": len(self.image),
                                  "sha256": hashlib.sha256(self.image).hexdigest(),
                                  "target_partition": 1, "chunk_bytes": 4096})
        call.assert_called_once_with("GET", "/ota/status", None)

    def test_preflight_rejects_unprovisioned_or_too_small_slot(self) -> None:
        for override in ({"partition_table": False}, {"target_size": 256}, {"pending_buy": True},
                         {"target_partition": -1}, {"state": "rebooting"}):
            with self.subTest(override=override):
                call = mock.Mock(return_value=self.status | override)
                with self.assertRaises(hidctl.HidctlError):
                    self.flash(call)
                call.assert_called_once_with("GET", "/ota/status", None)

    def test_retries_only_busy_chunk_and_commit_and_prints_progress_to_stderr(self) -> None:
        busy = hidctl.HttpStatusError(409, "HTTP 409 ...", "ota write busy")
        call = mock.Mock(side_effect=[self.status, {"ok": True}, {"ok": True}, busy,
                                     {"ok": True}, busy, self.commit.copy()])
        stdout, stderr = io.StringIO(), io.StringIO()
        with (mock.patch.object(hidctl.time, "sleep") as sleep, contextlib.redirect_stdout(stdout),
              contextlib.redirect_stderr(stderr)):
            result = self.flash(call)
        self.assertEqual(result, self.commit)
        chunks = call.call_args_list[2:5]
        self.assertEqual(chunks[1], chunks[2])
        self.assertEqual(chunks[0].args[2]["offset"], 0)
        self.assertEqual(chunks[1].args[2]["offset"], 4096)
        self.assertEqual(b"".join(base64.b64decode(item.args[2]["data"]) for item in chunks[:2]), self.image)
        self.assertEqual(call.call_args_list[-2:], [mock.call("POST", "/ota/commit", {})] * 2)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn(f"{len(self.image)}/{len(self.image)} bytes", stderr.getvalue())

    def test_conflicts_other_than_busy_are_not_retried(self) -> None:
        conflict = hidctl.HttpStatusError(409, "HTTP 409 ...", "OTA is not receiving")
        call = mock.Mock(side_effect=[self.status, {"ok": True}, conflict])
        with self.assertRaises(hidctl.HttpStatusError):
            self.flash(call)
        self.assertEqual(call.call_count, 3)

    def test_wait_polls_both_statuses_until_target_is_confirmed(self) -> None:
        old = {"ok": True, "ota_active_partition": 0, "ota_pending_buy": False, "version": "0.7.0"}
        trial = old | {"ota_active_partition": 1, "ota_pending_buy": True}
        new = trial | {"ota_pending_buy": False}
        trial_ota = self.status | {"active_partition": 1, "pending_buy": True}
        new_ota = trial_ota | {"pending_buy": False}
        call = mock.Mock(side_effect=[
            self.status, {"ok": True}, {"ok": True}, {"ok": True}, self.commit.copy(),
            hidctl.HttpStatusError(503, "offline"), old, self.status, trial, trial_ota, new, new_ota,
        ])
        with mock.patch.object(hidctl.time, "sleep"), contextlib.redirect_stderr(io.StringIO()):
            result = self.flash(call, "--wait")
        self.assertEqual(result, self.commit | {"confirmed": True, "active_partition": 1, "version": "0.7.0"})
        self.assertEqual(call.call_args_list[5:], [
            mock.call("GET", path, None)
            for path in ("/status", "/status", "/ota/status", "/status", "/ota/status", "/status", "/ota/status")
        ])

    def test_wait_times_out_if_old_slot_returns(self) -> None:
        call = mock.Mock(side_effect=lambda _method, path, _payload: self.status if path == "/ota/status"
                         else {"ok": True, "ota_active_partition": 0, "ota_pending_buy": False})
        with (mock.patch.object(hidctl.time, "monotonic", side_effect=[0, 0, 0, 0, 2, 2]),
              self.assertRaisesRegex(hidctl.HidctlError, "did not confirm")):
            hidctl.wait_for_ota(call, 1, 1)

    def test_main_prints_only_json_with_authenticated_relay(self) -> None:
        server = FakeServer({
            ("GET", "/d/test-device/ota/status"): (200, self.status),
            ("POST", "/d/test-device/ota/chunk"): (409, {"ok": False, "error": "ota write busy"}),
        })
        self.addCleanup(server.close)
        secrets = self.path.with_suffix(".json")
        secrets.write_text(json.dumps({"relay_url": server.url, "device_id": "test-device",
                                       "relay_client_token": FAKE_RELAY_CLIENT_TOKEN}), encoding="utf-8")
        registry = secrets.with_name("registry.json")
        registry.write_text('{"testbeds":[]}', encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = hidctl.main(["--registry", str(registry), "--secrets", str(secrets),
                              "--via", "relay", "ota", "flash", str(self.path), "--dry-run"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(out.getvalue())["dry_run"])
        self.assertEqual(len(server.requests), 1)
        self.assertEqual(server.requests[0]["auth"], f"Bearer {FAKE_RELAY_CLIENT_TOKEN}")
        with self.assertRaises(hidctl.HttpStatusError) as caught:
            hidctl.http_json(server.url + "/d/test-device/ota/chunk", "POST", {})
        self.assertEqual((caught.exception.status, caught.exception.error), (409, "ota write busy"))

    def test_ota_build_and_flash_dry_run_builds_and_prints_only_json(self) -> None:
        uf2 = self.path.with_suffix(".uf2")
        uf2.write_bytes(uf2_block(0, 1, b"Z" * 256))
        secrets = self.path.with_name("fake-secrets.json")
        call = mock.Mock(return_value=self.status)
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, *, stdout=None, check=False):
            seen_cmds.append(cmd)
            if stdout is not None:
                stdout.write("ninja: build ok\n")
            return mock.Mock(returncode=0)

        out, err = io.StringIO(), io.StringIO()
        with (mock.patch.object(hidctl, "OTA_DEFAULT_UF2", uf2),
              mock.patch.object(hidctl.subprocess, "run", side_effect=fake_run),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            res = hidctl.dispatch(
                self.parser.parse_args(["--secrets", str(secrets),
                                        "ota", "build-and-flash", "--clean", "--dry-run"]),
                call,
            )
        self.assertEqual(out.getvalue(), "")
        self.assertIn("ninja: build ok", err.getvalue())
        self.assertEqual(len(seen_cmds), 1)
        self.assertIn("--build-only", seen_cmds[0])
        self.assertIn("--clean", seen_cmds[0])
        self.assertIn(str(secrets), seen_cmds[0])
        self.assertTrue(res["dry_run"])
        self.assertTrue(res["built"])
        self.assertEqual(res["image"], str(uf2))
        self.assertEqual(res["size"], 256)
        call.assert_called_once_with("GET", "/ota/status", None)

    def test_ota_build_and_flash_preflights_before_building_and_waits_by_default(self) -> None:
        # Unprovisioned target fails fast before invoking build-and-flash.py.
        bad_call = mock.Mock(return_value=self.status | {"partition_table": False})
        with mock.patch.object(hidctl.subprocess, "run") as run_mock:
            with self.assertRaises(hidctl.HidctlError):
                hidctl.dispatch(self.parser.parse_args(["ota", "build-and-flash"]), bad_call)
            run_mock.assert_not_called()

        # Provisioned target builds, uploads, commits, and waits by default.
        uf2 = self.path.with_suffix(".uf2")
        uf2.write_bytes(uf2_block(0, 1, b"Q" * 256))
        new_status = {"ok": True, "ota_active_partition": 1, "ota_pending_buy": False, "version": "0.8.0"}
        new_ota = self.status | {"active_partition": 1, "pending_buy": False}
        call = mock.Mock(side_effect=[self.status, {"ok": True}, {"ok": True}, self.commit.copy(),
                                      new_status, new_ota])
        with (mock.patch.object(hidctl, "OTA_DEFAULT_UF2", uf2),
              mock.patch.object(hidctl.subprocess, "run", return_value=mock.Mock(returncode=0)),
              mock.patch.object(hidctl.time, "sleep"),
              contextlib.redirect_stderr(io.StringIO())):
            res = hidctl.dispatch(self.parser.parse_args(["ota", "build-and-flash"]), call)
        self.assertTrue(res["built"])
        self.assertTrue(res["confirmed"])
        self.assertEqual(res["active_partition"], 1)

        # --no-wait skips waiting; build failure raises HidctlError.
        call_nowait = mock.Mock(side_effect=[self.status, {"ok": True}, {"ok": True}, self.commit.copy()])
        with (mock.patch.object(hidctl, "OTA_DEFAULT_UF2", uf2),
              mock.patch.object(hidctl.subprocess, "run", return_value=mock.Mock(returncode=0)),
              contextlib.redirect_stderr(io.StringIO())):
            res2 = hidctl.dispatch(self.parser.parse_args(["ota", "build-and-flash", "--no-wait"]), call_nowait)
        self.assertNotIn("confirmed", res2)
        with (mock.patch.object(hidctl.subprocess, "run", return_value=mock.Mock(returncode=2)),
              self.assertRaisesRegex(hidctl.HidctlError, "firmware build failed")):
            hidctl.dispatch(self.parser.parse_args(["ota", "build-and-flash"]),
                            mock.Mock(return_value=self.status))

    def test_build_and_flash_script_ota_mode_delegates_to_hidctl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            secrets = tmp_path / "secrets.json"
            secrets.write_text(json.dumps({"token": FAKE_TOKEN, "networks": []}), encoding="utf-8")
            build_dir = tmp_path / "build"
            build_dir.mkdir()
            (build_dir / "build.ninja").write_text("", encoding="utf-8")
            uf2 = build_dir / "pico_wireless_hid.uf2"
            uf2.write_bytes(b"\0" * 1024)
            gen = build_dir / "generated" / "generated_config.h"
            calls: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return mock.Mock(returncode=0)

            with (mock.patch.object(build_and_flash, "BUILD_DIR", build_dir),
                  mock.patch.object(build_and_flash, "GEN_HEADER", gen),
                  mock.patch.object(build_and_flash, "UF2_PATH", uf2),
                  mock.patch.object(build_and_flash, "report_size"),
                  mock.patch.object(build_and_flash.subprocess, "run", side_effect=fake_run),
                  mock.patch.object(sys, "argv", ["build-and-flash.py", "--secrets", str(secrets),
                                                  "--ota", "--via", "relay", "--timeout-s", "60"]),
                  contextlib.redirect_stdout(io.StringIO())):
                rc = build_and_flash.main()
            self.assertEqual(rc, 0)
            self.assertEqual(calls[0][:2], ["cmake", "--build"])
            ota_cmd = calls[1]
            self.assertIn("--via", ota_cmd)
            self.assertIn("relay", ota_cmd)
            self.assertIn("ota", ota_cmd)
            self.assertIn("flash", ota_cmd)
            self.assertIn("--wait", ota_cmd)
            self.assertIn("60.0", ota_cmd)

            with (mock.patch.object(sys, "argv", ["build-and-flash.py", "--ota", "--provision-ota"]),
                  contextlib.redirect_stderr(io.StringIO())):
                self.assertEqual(build_and_flash.main(), 1)


@unittest.skipUnless(shutil.which("picotool"), "picotool not on PATH")
class OtaProvisioningTests(unittest.TestCase):
    def test_real_picotool_partition_table_and_provision_command_ranges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "partition_table.uf2"
            binary = Path(tmp) / "firmware.bin"
            binary.write_bytes(b"\xff" * 256)
            info = io.StringIO()
            with (mock.patch.object(build_and_flash, "PARTITION_UF2", artifact),
                  mock.patch.object(build_and_flash, "BIN_PATH", binary), contextlib.redirect_stdout(info)):
                commands = build_and_flash.provision_ota_commands()
            self.assertTrue(artifact.exists())
            self.assertIn("partition 0 (A):       00002000->001fe000", info.getvalue())
            self.assertIn("partition 1 (B w/ 0):  001fe000->003fa000", info.getvalue())
            self.assertIn("hash:                  verified", info.getvalue())
            self.assertIn("'rp2350-arm-s'", info.getvalue())
            self.assertEqual(commands[0][:5], ["picotool", "load", "--ignore-partitions", "-v", str(artifact)])
            self.assertEqual(commands[1][4:7], [str(binary), "-o", "0x10002000"])
            self.assertEqual(commands[2][:3], ["picotool", "reboot", "-a"])


class FakeServer:
    """Loopback HTTP server that records requests and replies from a route table.

    routes maps (method, path) -> (status, body_dict) or the string "drop" to
    close the connection without replying."""

    def __init__(self, routes: dict | None = None, default: tuple = (200, {"ok": True})):
        self.routes = routes or {}
        self.default = default
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output quiet
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                outer.requests.append({
                    "method": self.command,
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": json.loads(raw) if raw else None,
                })
                route = outer.routes.get((self.command, self.path), outer.default)
                if route == "drop":
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                status, body = route
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = _handle
            do_POST = _handle

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _registry_entry(dongle_id: str, secrets_file: str, mdns_host: str | None = None) -> dict:
    entry = {
        "id": dongle_id,
        "machine_control": {
            "alias": dongle_id,
            "platform": "usb-hid",
            "profile": "pico2w-wireless-hid",
            "interface": "native",
            "environment": {
                "USB_HID_DONGLE": dongle_id,
                "USB_HID_SECRETS_FILE": secrets_file,
            },
        },
        "hardware": {"board": "pico2_w"},
    }
    if mdns_host:
        entry["hardware"]["mdns_host"] = mdns_host
    return entry


class TempWorld(unittest.TestCase):
    """Base with a temporary directory and an empty, isolated environment."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.env: dict[str, str] = {}
        # Never let real defaults leak into tests.
        patcher = mock.patch.object(hidctl, "DEFAULT_REGISTRIES", ())
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(hidctl, "DEFAULT_SECRETS", str(self.tmp / "missing-default.json"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_secrets(self, name: str = "secrets.json", **extra) -> Path:
        cfg = {
            "hostname": "pico-test",
            "port": 8080,
            "country": "WORLDWIDE",
            "token": FAKE_TOKEN,
            "networks": [{"ssid": "ExampleWiFi", "password": FAKE_WIFI_PASSWORD}],
        }
        cfg.update(extra)
        path = self.tmp / name
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return path

    def write_registry(self, entries: list[dict], name: str = "registry.json") -> Path:
        other = {"id": "winvm", "machine_control": {"platform": "windows", "alias": "winvm"}}
        path = self.tmp / name
        path.write_text(json.dumps({"schema_version": 1, "testbeds": [other, *entries]}), encoding="utf-8")
        return path


class ParseComboTests(unittest.TestCase):
    def test_modifiers_and_key(self) -> None:
        self.assertEqual(hidctl.parse_combo("cmd+space"), (0x08, [0x2C]))
        self.assertEqual(hidctl.parse_combo("ctrl+alt+del"), (0x01 | 0x04, [0x4C]))

    def test_case_and_whitespace(self) -> None:
        self.assertEqual(hidctl.parse_combo(" Shift + A "), (0x02, [0x04]))

    def test_hex_and_function_keys(self) -> None:
        self.assertEqual(hidctl.parse_combo("0x65"), (0, [0x65]))
        self.assertEqual(hidctl.parse_combo("f12"), (0, [0x45]))

    def test_at_most_six_keys(self) -> None:
        _, keys = hidctl.parse_combo("a+b+c+d+e+f+g")
        self.assertEqual(len(keys), 6)

    def test_unknown_key(self) -> None:
        with self.assertRaises(ValueError):
            hidctl.parse_combo("cmd+nosuchkey")


class ParseConsumerTests(unittest.TestCase):
    def test_all_friendly_names(self) -> None:
        expected = {
            "vol_up": 0x00E9, "vol_down": 0x00EA, "mute": 0x00E2, "play_pause": 0x00CD,
            "next": 0x00B5, "prev": 0x00B6, "home": 0x0223, "back": 0x0224, "power": 0x0030,
            "menu": 0x0040, "menu_pick": 0x0041, "menu_up": 0x0042, "menu_down": 0x0043,
            "menu_left": 0x0044, "menu_right": 0x0045, "stop": 0x00B7, "sleep": 0x0032,
            "search": 0x0221, "captions": 0x0061, "brightness_up": 0x006F, "brightness_down": 0x0070,
        }
        for name, usage in expected.items():
            with self.subTest(name=name):
                self.assertEqual(hidctl.parse_consumer(name), usage)
        self.assertEqual(set(hidctl.CONSUMER_USAGES), set(expected))

    def test_name_variants(self) -> None:
        self.assertEqual(hidctl.parse_consumer("VOL_UP"), 0x00E9)
        self.assertEqual(hidctl.parse_consumer("menu-pick"), 0x0041)

    def test_hex_and_decimal(self) -> None:
        self.assertEqual(hidctl.parse_consumer("0x00E9"), 0x00E9)
        self.assertEqual(hidctl.parse_consumer("0x3ff"), 0x03FF)
        self.assertEqual(hidctl.parse_consumer("233"), 0x00E9)

    def test_out_of_range_and_unknown(self) -> None:
        for bad in ("0x0000", "0x0400", "0xFFFF", "-1", "volume", "0xZZ"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hidctl.parse_consumer(bad)


class CoordinateTests(unittest.TestCase):
    def test_normalized(self) -> None:
        self.assertEqual(hidctl.to_abs_coord(0.0, True), 0)
        self.assertEqual(hidctl.to_abs_coord(1.0, True), 32767)
        self.assertEqual(hidctl.to_abs_coord(0.5, True), 16384)
        self.assertEqual(hidctl.to_abs_coord(0.25, True), 8192)

    def test_normalized_clamps(self) -> None:
        self.assertEqual(hidctl.to_abs_coord(-0.2, True), 0)
        self.assertEqual(hidctl.to_abs_coord(1.7, True), 32767)

    def test_raw_units(self) -> None:
        self.assertEqual(hidctl.to_abs_coord(1234.4, False), 1234)
        self.assertEqual(hidctl.to_abs_coord(-5, False), 0)
        self.assertEqual(hidctl.to_abs_coord(40000, False), 32767)


class DragTests(unittest.TestCase):
    def test_sequence_shape(self) -> None:
        seq = hidctl.drag_sequence(100, 200, 1300, 1400, 1, 12)
        self.assertEqual(len(seq), 12 + 3)
        self.assertEqual(seq[0], {"x": 100, "y": 200, "buttons": 0})
        self.assertEqual(seq[1], {"x": 100, "y": 200, "buttons": 1})
        self.assertEqual(seq[-2], {"x": 1300, "y": 1400, "buttons": 1})
        self.assertEqual(seq[-1], {"x": 1300, "y": 1400, "buttons": 0})
        for step in seq[1:-1]:
            self.assertEqual(step["buttons"], 1)
        xs = [s["x"] for s in seq[2:-1]]
        self.assertEqual(xs, sorted(xs))
        self.assertEqual(seq[2], {"x": 200, "y": 300, "buttons": 1})

    def test_single_step(self) -> None:
        seq = hidctl.drag_sequence(0, 0, 10, 10, 2, 1)
        self.assertEqual(seq, [
            {"x": 0, "y": 0, "buttons": 0},
            {"x": 0, "y": 0, "buttons": 2},
            {"x": 10, "y": 10, "buttons": 2},
            {"x": 10, "y": 10, "buttons": 0},
        ])

    def test_invalid_steps(self) -> None:
        with self.assertRaises(ValueError):
            hidctl.drag_sequence(0, 0, 1, 1, 1, 0)

    def test_dispatch_normalized_middle_button(self) -> None:
        calls = []
        args = hidctl.build_parser().parse_args([
            "drag", "--from-x", "0", "--from-y", "0", "--to-x", "1", "--to-y", "0.5",
            "--norm", "--button", "middle", "--steps", "4",
        ])
        res = hidctl.dispatch(args, lambda m, p, b: calls.append((m, p, b)) or {"ok": True})
        self.assertEqual(res, {"ok": True, "events": 7})
        self.assertTrue(all(m == "POST" and p == "/mouse/abs" for m, p, _ in calls))
        self.assertEqual(calls[0][2], {"x": 0, "y": 0, "buttons": 0})
        self.assertEqual(calls[1][2]["buttons"], 4)
        self.assertEqual(calls[-1][2], {"x": 32767, "y": 16384, "buttons": 0})

    def test_failure_releases_button(self) -> None:
        calls = []

        def call(method, path, body):
            calls.append(body)
            if len(calls) == 4:
                raise hidctl.HidctlError("boom")
            return {"ok": True}

        seq = hidctl.drag_sequence(0, 0, 100, 100, 1, 5)
        with self.assertRaises(hidctl.HidctlError):
            hidctl.run_drag(call, seq)
        self.assertEqual(calls[-1]["buttons"], 0)
        self.assertEqual(len(calls), 5)


class DispatchPayloadTests(unittest.TestCase):
    def run_cmd(self, *argv: str) -> list[tuple]:
        calls = []
        args = hidctl.build_parser().parse_args(list(argv))
        hidctl.dispatch(args, lambda m, p, b: calls.append((m, p, b)) or {"ok": True})
        return calls

    def test_consumer_payload(self) -> None:
        self.assertEqual(self.run_cmd("consumer", "vol_up"),
                         [("POST", "/consumer/key", {"usage": 0x00E9, "hold_ms": 40})])
        self.assertEqual(self.run_cmd("consumer", "0x0223", "--hold-ms", "100"),
                         [("POST", "/consumer/key", {"usage": 0x0223, "hold_ms": 100})])

    def test_key_payload(self) -> None:
        self.assertEqual(self.run_cmd("key", "cmd+l"),
                         [("POST", "/kbd/key", {"modifiers": 8, "keys": [0x0F], "action": "tap", "hold_ms": 20})])

    def test_click_and_abs(self) -> None:
        self.assertEqual(self.run_cmd("click", "--x", "0.5", "--y", "0.5", "--norm"),
                         [("POST", "/mouse/click", {"button": 1, "count": 1, "x": 16384, "y": 16384})])
        self.assertEqual(self.run_cmd("abs", "100", "200"),
                         [("POST", "/mouse/abs", {"x": 100, "y": 200})])

    def test_click_requires_both_coords(self) -> None:
        with self.assertRaises(ValueError):
            self.run_cmd("click", "--x", "0.5")

    def test_release_and_reboots(self) -> None:
        self.assertEqual(self.run_cmd("release"), [("POST", "/kbd/release", {})])
        self.assertEqual(self.run_cmd("bootsel"), [("POST", "/reboot/bootsel", {})])
        self.assertEqual(self.run_cmd("reboot"), [("POST", "/reboot", {})])


class TransportFlagTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("USB_HID_TRANSPORT", None)

    def run_cmd(self, *argv: str) -> list[tuple]:
        calls = []
        args = hidctl.build_parser().parse_args(list(argv))
        hidctl.dispatch(args, lambda m, p, b: calls.append((m, p, b)) or {"ok": True})
        return calls

    def test_default_omits_transport(self) -> None:
        for argv in (("type", "hi"), ("key", "enter"), ("consumer", "home"), ("release",),
                     ("move", "1", "2"), ("scroll", "-3"), ("click",), ("abs", "1", "2")):
            with self.subTest(argv=argv):
                for _, _, body in self.run_cmd(*argv):
                    self.assertNotIn("transport", body)

    def test_global_transport_added_to_hid_commands(self) -> None:
        cases = {
            ("type", "hi"): ("/kbd/type", {"text": "hi", "delay_ms": 12, "transport": "ble"}),
            ("key", "enter"): ("/kbd/key", {"modifiers": 0, "keys": [0x28], "action": "tap",
                                            "hold_ms": 20, "transport": "ble"}),
            ("consumer", "home"): ("/consumer/key", {"usage": 0x0223, "hold_ms": 40, "transport": "ble"}),
            ("release",): ("/kbd/release", {"transport": "ble"}),
            ("move", "5", "-5"): ("/mouse/move", {"dx": 5, "dy": -5, "transport": "ble"}),
            ("scroll", "-3", "--pan", "1"): ("/mouse/scroll", {"wheel": -3, "pan": 1, "transport": "ble"}),
            ("click", "--button", "right"): ("/mouse/click", {"button": 2, "count": 1, "transport": "ble"}),
        }
        for argv, (path, body) in cases.items():
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cmd("--transport", "ble", *argv), [("POST", path, body)])

    def test_explicit_auto_is_sent(self) -> None:
        self.assertEqual(self.run_cmd("--transport", "auto", "type", "a"),
                         [("POST", "/kbd/type", {"text": "a", "delay_ms": 12, "transport": "auto"})])

    def test_subcommand_flag_and_override(self) -> None:
        self.assertEqual(self.run_cmd("type", "a", "--transport", "usb")[0][2]["transport"], "usb")
        self.assertEqual(self.run_cmd("--transport", "usb", "move", "1", "1", "--transport", "ble")[0][2]["transport"],
                         "ble")
        # The global value survives when the subcommand does not repeat it.
        self.assertEqual(self.run_cmd("--transport", "usb", "consumer", "mute")[0][2]["transport"], "usb")

    def test_env_default(self) -> None:
        os.environ["USB_HID_TRANSPORT"] = "ble"
        self.assertEqual(self.run_cmd("key", "esc")[0][2]["transport"], "ble")
        os.environ["USB_HID_TRANSPORT"] = "bogus"
        with self.assertRaises(ValueError):
            self.run_cmd("key", "esc")

    def test_invalid_choice_rejected_by_parser(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            hidctl.build_parser().parse_args(["--transport", "bluetooth", "type", "x"])

    def test_absolute_commands_refuse_ble(self) -> None:
        for argv in (("abs", "1", "2"), ("click", "--x", "1", "--y", "2"),
                     ("drag", "--from-x", "0", "--from-y", "0", "--to-x", "9", "--to-y", "9")):
            with self.subTest(argv=argv):
                calls = []
                args = hidctl.build_parser().parse_args(["--transport", "ble", *argv])
                with self.assertRaisesRegex(ValueError, "only exists on USB"):
                    hidctl.dispatch(args, lambda m, p, b: calls.append((m, p, b)) or {"ok": True})
                self.assertEqual(calls, [])

    def test_absolute_commands_carry_usb(self) -> None:
        self.assertEqual(self.run_cmd("--transport", "usb", "abs", "1", "2"),
                         [("POST", "/mouse/abs", {"x": 1, "y": 2, "transport": "usb"})])
        drag = self.run_cmd("--transport", "usb", "drag", "--from-x", "0", "--from-y", "0",
                            "--to-x", "9", "--to-y", "9", "--steps", "2")
        self.assertEqual(len(drag), 5)
        self.assertTrue(all(body["transport"] == "usb" for _, _, body in drag))

    def test_drag_failure_release_keeps_transport(self) -> None:
        calls = []

        def call(method, path, body):
            calls.append(body)
            if len(calls) == 3:
                raise hidctl.HidctlError("boom")
            return {"ok": True}

        seq = [dict(p, transport="usb") for p in hidctl.drag_sequence(0, 0, 10, 10, 1, 4)]
        with self.assertRaises(hidctl.HidctlError):
            hidctl.run_drag(call, seq)
        self.assertEqual(calls[-1]["buttons"], 0)
        self.assertEqual(calls[-1]["transport"], "usb")


class BleCommandTests(unittest.TestCase):
    def run_cmd(self, *argv: str) -> list[tuple]:
        calls = []
        args = hidctl.build_parser().parse_args(list(argv))
        hidctl.dispatch(args, lambda m, p, b: calls.append((m, p, b)) or {"ok": True})
        return calls

    def test_slots(self) -> None:
        self.assertEqual(self.run_cmd("ble", "slots"), [("GET", "/ble/slots", None)])

    def test_pair_payloads(self) -> None:
        self.assertEqual(self.run_cmd("ble", "pair", "0"),
                         [("POST", "/ble/pair", {"slot": 0, "timeout_s": 60})])
        self.assertEqual(self.run_cmd("ble", "pair", "5", "--name", "office-tv", "--timeout-s", "120"),
                         [("POST", "/ble/pair", {"slot": 5, "timeout_s": 120, "name": "office-tv"})])
        self.assertEqual(self.run_cmd("ble", "pair", "15", "--name", "slot-fifteen"),
                         [("POST", "/ble/pair", {"slot": 15, "timeout_s": 60, "name": "slot-fifteen"})])
        self.assertEqual(self.run_cmd("ble", "pair", "2", "--name", "Living Room.TV_2")[0][2]["name"],
                         "Living Room.TV_2")

    def test_pair_validation(self) -> None:
        bad = (
            ("ble", "pair", "16"),
            ("ble", "pair", "-1"),
            ("ble", "pair", "tv"),
            ("ble", "pair", "0", "--timeout-s", "0"),
            ("ble", "pair", "0", "--timeout-s", "301"),
            ("ble", "pair", "0", "--name", "bad/name"),
            ("ble", "pair", "0", "--name", "\"quoted\""),
            ("ble", "pair", "0", "--name", "123"),
            ("ble", "pair", "0", "--name", "x" * 32),
            ("ble", "pair", "0", "--name", ""),
        )
        for argv in bad:
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                self.run_cmd(*argv)

    def test_select_by_slot_or_name(self) -> None:
        self.assertEqual(self.run_cmd("ble", "select", "3"), [("POST", "/ble/select", {"slot": 3})])
        self.assertEqual(self.run_cmd("ble", "select", "15"), [("POST", "/ble/select", {"slot": 15})])
        self.assertEqual(self.run_cmd("ble", "select", "office-tv"),
                         [("POST", "/ble/select", {"name": "office-tv"})])
        for value in ("16", "-2", "no/slash", "x" * 32):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.run_cmd("ble", "select", value)

    def test_disconnect_and_forget(self) -> None:
        self.assertEqual(self.run_cmd("ble", "disconnect"), [("POST", "/ble/disconnect", {})])
        self.assertEqual(self.run_cmd("ble", "forget", "1"), [("POST", "/ble/forget", {"slot": 1})])
        self.assertEqual(self.run_cmd("ble", "forget", "15"), [("POST", "/ble/forget", {"slot": 15})])
        self.assertEqual(self.run_cmd("ble", "forget", "iphone-se"),
                         [("POST", "/ble/forget", {"name": "iphone-se"})])

    def test_ble_requires_subcommand(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            hidctl.build_parser().parse_args(["ble"])

    def test_transport_flag_not_sent_for_ble_commands(self) -> None:
        self.assertEqual(self.run_cmd("--transport", "ble", "ble", "select", "0"),
                         [("POST", "/ble/select", {"slot": 0})])

    def test_helpers(self) -> None:
        self.assertEqual(hidctl.parse_ble_slot(" 4 "), 4)
        self.assertEqual(hidctl.ble_slot_selector("+1"), {"slot": 1})
        self.assertEqual(hidctl.validate_ble_name("tv 2"), "tv 2")
        with self.assertRaises(ValueError):
            hidctl.parse_ble_slot("1.5")


class RegistryDiscoveryTests(TempWorld):
    def test_registry_env_and_explicit(self) -> None:
        reg = self.write_registry([])
        self.assertEqual(hidctl.find_registry(str(reg), {}), reg)
        self.assertEqual(hidctl.find_registry(None, {"USB_HID_REGISTRY": str(reg)}), reg)
        self.assertIsNone(hidctl.find_registry(None, {}))

    def test_registry_default_fallback_order(self) -> None:
        first = self.tmp / "a" / "registry.json"
        second = self.tmp / "b" / "registry.json"
        second.parent.mkdir()
        second.write_text("{}", encoding="utf-8")
        with mock.patch.object(hidctl, "DEFAULT_REGISTRIES", (str(first), str(second))):
            self.assertEqual(hidctl.find_registry(None, {}), second)
            first.parent.mkdir()
            first.write_text("{}", encoding="utf-8")
            self.assertEqual(hidctl.find_registry(None, {}), first)

    def test_filters_usb_hid_entries(self) -> None:
        reg = self.write_registry([_registry_entry("pico-a", "x"), _registry_entry("pico-b", "y")])
        ids = [e["id"] for e in hidctl.load_registry_dongles(reg)]
        self.assertEqual(ids, ["pico-a", "pico-b"])

    def test_single_entry_resolves_with_registry_secrets_and_host(self) -> None:
        secrets = self.write_secrets()
        reg = self.write_registry([_registry_entry("pico-a", str(secrets), "dongle-a.local")])
        d = hidctl.resolve_dongle(registry=str(reg), env=self.env)
        self.assertEqual(d.id, "pico-a")
        self.assertEqual(d.host, "dongle-a.local")
        self.assertEqual(d.port, 8080)
        self.assertEqual(d.secrets_file, secrets)
        self.assertEqual(d.token, FAKE_TOKEN)
        self.assertEqual(d.base_url, "http://dongle-a.local:8080")

    def test_host_falls_back_to_secrets_hostname(self) -> None:
        secrets = self.write_secrets()
        reg = self.write_registry([_registry_entry("pico-a", str(secrets))])
        d = hidctl.resolve_dongle(registry=str(reg), env=self.env)
        self.assertEqual(d.host, "pico-test.local")

    def test_select_by_dongle_flag_and_env(self) -> None:
        s1 = self.write_secrets("s1.json", hostname="one")
        s2 = self.write_secrets("s2.json", hostname="two", token="other-token")
        reg = self.write_registry([_registry_entry("pico-a", str(s1)), _registry_entry("pico-b", str(s2))])
        self.assertEqual(hidctl.resolve_dongle("pico-b", registry=str(reg), env=self.env).host, "two.local")
        env = {"USB_HID_DONGLE": "pico-a", "USB_HID_REGISTRY": str(reg)}
        self.assertEqual(hidctl.resolve_dongle(env=env).host, "one.local")

    def test_multiple_without_selection_errors(self) -> None:
        reg = self.write_registry([_registry_entry("pico-a", "x"), _registry_entry("pico-b", "y")])
        with self.assertRaisesRegex(hidctl.HidctlError, "multiple dongles"):
            hidctl.resolve_dongle(registry=str(reg), env=self.env)

    def test_unknown_dongle_errors(self) -> None:
        reg = self.write_registry([_registry_entry("pico-a", "x")])
        with self.assertRaisesRegex(hidctl.HidctlError, "not found"):
            hidctl.resolve_dongle("nope", registry=str(reg), env=self.env)

    def test_tilde_secrets_locator_expands(self) -> None:
        home = self.tmp / "home"
        (home / ".secrets").mkdir(parents=True)
        (home / ".secrets" / "dongle.json").write_text(json.dumps({"token": FAKE_TOKEN}), encoding="utf-8")
        reg = self.write_registry([_registry_entry("pico-a", "~/.secrets/dongle.json")])
        with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            d = hidctl.resolve_dongle(registry=str(reg), env=self.env)
        self.assertEqual(d.secrets_file, home / ".secrets" / "dongle.json")
        self.assertEqual(d.token, FAKE_TOKEN)

    def test_secrets_precedence(self) -> None:
        reg_secrets = self.write_secrets("reg.json", token="reg-token")
        env_secrets = self.write_secrets("env.json", token="env-token")
        cli_secrets = self.write_secrets("cli.json", token="cli-token")
        reg = self.write_registry([_registry_entry("pico-a", str(reg_secrets))])
        env = {"USB_HID_SECRETS_FILE": str(env_secrets)}
        self.assertEqual(hidctl.resolve_dongle(registry=str(reg), env=env).token, "env-token")
        self.assertEqual(
            hidctl.resolve_dongle(registry=str(reg), secrets=str(cli_secrets), env=env).token, "cli-token")

    def test_credentials_locator_used_when_environment_missing(self) -> None:
        secrets = self.write_secrets()
        entry = _registry_entry("pico-a", "unused")
        del entry["machine_control"]["environment"]["USB_HID_SECRETS_FILE"]
        entry["credentials"] = [{"id": "x", "file": str(secrets), "environment": "USB_HID_SECRETS_FILE"}]
        reg = self.write_registry([entry])
        self.assertEqual(hidctl.resolve_dongle(registry=str(reg), env=self.env).secrets_file, secrets)

    def test_no_registry_falls_back_to_default_secrets(self) -> None:
        default = self.write_secrets("default.json", hostname="fallback")
        with mock.patch.object(hidctl, "DEFAULT_SECRETS", str(default)):
            d = hidctl.resolve_dongle(env=self.env)
        self.assertIsNone(d.id)
        self.assertEqual(d.host, "fallback.local")
        self.assertEqual(d.token, FAKE_TOKEN)

    def test_no_registry_no_secrets_uses_builtin_defaults(self) -> None:
        d = hidctl.resolve_dongle(env=self.env)
        self.assertEqual((d.host, d.port, d.token), ("pico-hid.local", 80, ""))

    def test_overrides(self) -> None:
        secrets = self.write_secrets()
        reg = self.write_registry([_registry_entry("pico-a", str(secrets), "dongle-a.local")])
        d = hidctl.resolve_dongle(registry=str(reg), host="10.0.0.9", port=9000, env=self.env)
        self.assertEqual(d.base_url, "http://10.0.0.9:9000")


class ListOutputTests(TempWorld):
    def run_list(self, *extra: str, env: dict | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env or {}, clear=False), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for key in ("USB_HID_REGISTRY", "USB_HID_DONGLE", "USB_HID_SECRETS_FILE"):
                if not env or key not in env:
                    os.environ.pop(key, None)
            rc = hidctl.main([*extra, "list"])
        return rc, out.getvalue(), err.getvalue()

    def assert_no_secrets(self, text: str) -> None:
        self.assertNotIn(FAKE_TOKEN, text)
        self.assertNotIn(FAKE_WIFI_PASSWORD, text)
        self.assertNotIn("ExampleWiFi", text)

    def test_list_registry_dongles_without_secrets(self) -> None:
        s1 = self.write_secrets("s1.json")
        s2 = self.write_secrets("s2.json", hostname="two")
        reg = self.write_registry([_registry_entry("pico-a", str(s1), "a.local"), _registry_entry("pico-b", str(s2))])
        rc, out, err = self.run_list("--registry", str(reg))
        self.assertEqual(rc, 0)
        self.assert_no_secrets(out + err)
        data = json.loads(out)
        self.assertEqual([d["id"] for d in data], ["pico-a", "pico-b"])
        self.assertEqual(data[0]["host"], "a.local")
        self.assertEqual(data[1]["host"], "two.local")
        self.assertTrue(data[0]["token_configured"])
        self.assertTrue(data[0]["secrets_file_exists"])
        for d in data:
            self.assertNotIn("token", d)
            self.assertNotIn("networks", d)

    def test_list_fallback_without_secrets_leak(self) -> None:
        default = self.write_secrets("default.json")
        with mock.patch.object(hidctl, "DEFAULT_SECRETS", str(default)):
            rc, out, err = self.run_list()
        self.assertEqual(rc, 0)
        self.assert_no_secrets(out + err)
        data = json.loads(out)
        self.assertEqual(len(data), 1)
        self.assertIsNone(data[0]["id"])
        self.assertEqual(data[0]["host"], "pico-test.local")

    def test_public_view_never_contains_token(self) -> None:
        d = hidctl.Dongle(id="x", host="h", port=80, secrets_file=self.tmp / "s.json", token=FAKE_TOKEN)
        self.assertNotIn(FAKE_TOKEN, json.dumps(d.public_view()))

    def test_errors_do_not_print_secrets(self) -> None:
        secrets = self.write_secrets()
        reg = self.write_registry([_registry_entry("pico-a", str(secrets), "127.0.0.1")])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(hidctl, "api_call", side_effect=hidctl.HidctlError("HTTP 401: unauthorized")):
            rc = hidctl.main(["--registry", str(reg), "status"])
        self.assertEqual(rc, 1)
        self.assert_no_secrets(out.getvalue() + err.getvalue())


class RegistryHardwareTests(TempWorld):
    def test_mdns_host_relay_url_and_credentials_locator(self) -> None:
        secrets = self.write_secrets()
        entry = _registry_entry("pico-a", "unused", "dongle-a.local")
        del entry["machine_control"]["environment"]["USB_HID_SECRETS_FILE"]
        entry["hardware"]["relay_url"] = "https://relay.example.invalid"
        entry["credentials"] = [
            {"id": "other", "file": str(self.tmp / "other.json"), "environment": "OTHER_FILE"},
            {"id": "dongle", "kind": "json", "file": str(secrets), "environment": "USB_HID_SECRETS_FILE"},
        ]
        reg = self.write_registry([entry])
        d = hidctl.resolve_dongle(registry=str(reg), env=self.env)
        self.assertEqual(d.host, "dongle-a.local")
        self.assertEqual(d.relay_url, "https://relay.example.invalid")
        self.assertEqual(d.secrets_file, secrets)
        self.assertEqual(d.secrets_source, "registry:credentials")
        view = d.public_view()
        self.assertEqual(view["relay_url"], "https://relay.example.invalid")
        self.assertEqual(view["board"], "pico2_w")
        self.assertEqual(view["profile"], "pico2w-wireless-hid")

    def test_environment_locator_preferred_over_credentials(self) -> None:
        env_file = self.write_secrets("env-locator.json", token="a")
        cred_file = self.write_secrets("cred-locator.json", token="b")
        entry = _registry_entry("pico-a", str(env_file))
        entry["credentials"] = [{"file": str(cred_file), "environment": "USB_HID_SECRETS_FILE"}]
        reg = self.write_registry([entry])
        d = hidctl.resolve_dongle(registry=str(reg), env=self.env)
        self.assertEqual((d.token, d.secrets_source), ("a", "registry:machine_control.environment"))

    def test_secrets_source_labels(self) -> None:
        secrets = self.write_secrets()
        self.assertEqual(hidctl.resolve_dongle(env=self.env).secrets_source, "default")
        self.assertEqual(hidctl.resolve_dongle(secrets=str(secrets), env=self.env).secrets_source, "cli")
        env = {"USB_HID_SECRETS_FILE": str(secrets)}
        self.assertEqual(hidctl.resolve_dongle(env=env).secrets_source, "env:USB_HID_SECRETS_FILE")


class DoctorTests(TempWorld):
    STATUS = {
        "ok": True, "hostname": "pico-test", "version": "0.2.0", "uid": "UID", "mac": "aa:bb",
        "ssid": "ExampleWiFi", "ip": "192.0.2.10", "rssi": -50, "usb_mounted": True,
        "usb_suspended": False, "kbd_leds": 0, "queue_depth": 0, "events_sent": 3, "uptime_ms": 1000,
    }

    def dongle(self, **secrets_extra) -> hidctl.Dongle:
        secrets = self.write_secrets(**secrets_extra)
        os.chmod(secrets, 0o600)
        reg = self.write_registry([_registry_entry("pico-a", str(secrets), "dongle-a.local")])
        return hidctl.resolve_dongle(registry=str(reg), env=self.env)

    def fake_call(self, health: dict | None = None, status: dict | Exception | None = None):
        calls = []

        def call(method, path, body):
            calls.append(path)
            if path == "/health":
                if health is None:
                    raise hidctl.HidctlError("cannot reach http://dongle-a.local:8080/health: timed out")
                return health
            if isinstance(status, Exception):
                raise status
            return status

        return call, calls

    def assert_clean(self, report: dict) -> None:
        text = json.dumps(report)
        self.assertNotIn(FAKE_TOKEN, text)
        self.assertNotIn(FAKE_WIFI_PASSWORD, text)
        self.assertNotIn("ExampleWiFi", text)

    def test_ready(self) -> None:
        call, calls = self.fake_call({"ok": True, "version": "0.2.0", "usb_mounted": True}, self.STATUS)
        report = hidctl.run_doctor(self.dongle(), call)
        self.assertTrue(report["ok"])
        self.assertTrue(report["ready"])
        self.assertEqual(calls, ["/health", "/status"])
        sf = report["checks"]["secrets_file"]
        self.assertTrue(sf["ok"])
        if os.name != "nt":
            self.assertEqual(sf["mode"], "0600")
            self.assertTrue(sf["private"])
        self.assertEqual(sf["networks"], 1)
        self.assertTrue(report["checks"]["status"]["wifi_connected"])
        self.assertEqual(report["checks"]["status"]["events_sent"], 3)
        self.assertNotIn("ssid", report["checks"]["status"])
        self.assertNotIn("mac", report["checks"]["status"])
        self.assert_clean(report)

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_world_readable_secrets_flagged(self) -> None:
        d = self.dongle()
        os.chmod(d.secrets_file, 0o644)
        call, _ = self.fake_call({"ok": True, "usb_mounted": True}, self.STATUS)
        report = hidctl.run_doctor(d, call)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["secrets_file"]["private"])
        self.assertIn("chmod 600", report["checks"]["secrets_file"]["problem"])
        self.assert_clean(report)

    def test_unreachable_skips_status(self) -> None:
        call, calls = self.fake_call(None, self.STATUS)
        report = hidctl.run_doctor(self.dongle(), call)
        self.assertFalse(report["ok"])
        self.assertFalse(report["ready"])
        self.assertEqual(calls, ["/health"])
        self.assertFalse(report["checks"]["health"]["reachable"])
        self.assertEqual(report["checks"]["status"]["skipped"], "dongle unreachable")
        self.assert_clean(report)

    def test_unauthorized_status(self) -> None:
        call, _ = self.fake_call({"ok": True, "usb_mounted": True},
                                 hidctl.HidctlError("HTTP 401 from x/status: unauthorized"))
        report = hidctl.run_doctor(self.dongle(), call)
        self.assertFalse(report["ok"])
        self.assertFalse(report["checks"]["status"]["authenticated"])
        self.assert_clean(report)

    def test_missing_secrets_file(self) -> None:
        reg = self.write_registry([_registry_entry("pico-a", str(self.tmp / "absent.json"))])
        d = hidctl.resolve_dongle(registry=str(reg), env=self.env)
        call, calls = self.fake_call({"ok": True, "usb_mounted": False}, self.STATUS)
        report = hidctl.run_doctor(d, call)
        self.assertFalse(report["checks"]["secrets_file"]["exists"])
        self.assertEqual(report["checks"]["status"]["skipped"], "no token configured")
        self.assertEqual(calls, ["/health"])
        self.assertFalse(report["ready"])

    def test_ready_over_ble_only(self) -> None:
        status = dict(self.STATUS, usb_mounted=False, ble_enabled=True, ble_connected=True,
                      ble_slot=2, ble_pairing=False, ble_state="ready")
        call, _ = self.fake_call({"ok": True, "usb_mounted": False}, status)
        report = hidctl.run_doctor(self.dongle(), call)
        self.assertTrue(report["ready"])
        self.assertEqual(report["transports"], ["ble"])
        self.assertEqual(report["ble_slot"], 2)
        st = report["checks"]["status"]
        self.assertTrue(st["ble_connected"])
        self.assertEqual(st["ble_slot"], 2)
        self.assertEqual(st["ble_state"], "ready")
        self.assert_clean(report)

    def test_not_ready_without_usb_or_ble(self) -> None:
        status = dict(self.STATUS, usb_mounted=False, ble_enabled=True, ble_connected=False,
                      ble_slot=0, ble_pairing=True, ble_state="pairing")
        call, _ = self.fake_call({"ok": True, "usb_mounted": False}, status)
        report = hidctl.run_doctor(self.dongle(), call)
        self.assertFalse(report["ready"])
        self.assertEqual(report["transports"], [])
        self.assertTrue(report["checks"]["status"]["ble_pairing"])

    def test_both_transports_listed(self) -> None:
        status = dict(self.STATUS, ble_connected=True, ble_slot=1)
        call, _ = self.fake_call({"ok": True, "usb_mounted": True}, status)
        report = hidctl.run_doctor(self.dongle(), call)
        self.assertEqual(report["transports"], ["usb", "ble"])

    def test_cli_doctor_prints_clean_json(self) -> None:
        d = self.dongle()
        out, err = io.StringIO(), io.StringIO()

        def fake_api(dongle, method, path, payload=None, timeout=5.0):
            return {"ok": True, "usb_mounted": True, "version": "0.2.0"} if path == "/health" else self.STATUS

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(hidctl, "api_call", side_effect=fake_api):
            rc = hidctl.main(["--registry", str(d.registry), "doctor"])
        self.assertEqual(rc, 0)
        report = json.loads(out.getvalue())
        self.assertTrue(report["ready"])
        self.assertEqual(report["dongle"]["id"], "pico-a")
        self.assertNotIn(FAKE_TOKEN, out.getvalue() + err.getvalue())
        self.assertNotIn(FAKE_WIFI_PASSWORD, out.getvalue() + err.getvalue())

    def test_cli_doctor_resolution_error_is_json(self) -> None:
        reg = self.write_registry([_registry_entry("pico-a", "x"), _registry_entry("pico-b", "y")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = hidctl.main(["--registry", str(reg), "doctor"])
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(out.getvalue())["ok"])


class RelaySettingsTests(unittest.TestCase):
    def test_parse_relay_url(self) -> None:
        u = hidctl.parse_relay_url("https://relay.example.invalid/")
        self.assertEqual((u.host, u.port, u.use_tls, u.path_prefix, u.base_url),
                         ("relay.example.invalid", 443, True, "", "https://relay.example.invalid"))
        u = hidctl.parse_relay_url("http://relay.example.invalid:8080/hid/relay")
        self.assertEqual((u.port, u.use_tls, u.path_prefix, u.base_url),
                         (8080, False, "/hid/relay", "http://relay.example.invalid:8080/hid/relay"))
        u = hidctl.parse_relay_url("wss://relay.example.invalid:8443")
        self.assertEqual((u.port, u.use_tls, u.base_url), (8443, True, "https://relay.example.invalid:8443"))
        for bad in ("", "ftp://x.invalid", "https://", "https://u:p@x.invalid", "https://x.invalid/?q=1",
                    "https://x.invalid/a b", "https://x.invalid:99999"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hidctl.parse_relay_url(bad)

    def test_token_and_device_id_fallbacks(self) -> None:
        self.assertEqual(hidctl.relay_device_id_from({"device_id": "a", "hostname": "b"}), "a")
        self.assertEqual(hidctl.relay_device_id_from({"hostname": "b"}), "b")
        self.assertEqual(hidctl.relay_device_id_from({}), "pico-hid-1")
        self.assertEqual(hidctl.relay_client_token_from({"relay_client_token": "x", "token": "t"}), "x")
        self.assertEqual(hidctl.relay_client_token_from({"client_token": "y", "token": "t"}), "y")
        self.assertEqual(hidctl.relay_client_token_from({"token": "t"}), "t")
        self.assertEqual(hidctl.relay_device_token_from({"relay_device_token": "x", "token": "t"}), "x")
        self.assertEqual(hidctl.relay_device_token_from({"device_token": "y", "token": "t"}), "y")
        self.assertEqual(hidctl.relay_device_token_from({"token": "t"}), "t")


class RelayRoutingTests(TempWorld):
    def setUp(self) -> None:
        super().setUp()
        self.servers: list[FakeServer] = []

    def tearDown(self) -> None:
        for server in self.servers:
            server.close()
        super().tearDown()

    def server(self, routes: dict | None = None, default: tuple = (200, {"ok": True})) -> FakeServer:
        s = FakeServer(routes, default)
        self.servers.append(s)
        return s

    def relay_secrets(self, relay: FakeServer, **extra) -> Path:
        cfg = dict(relay_url=relay.url + "/", device_id="pico-test-1",
                   relay_client_token=FAKE_RELAY_CLIENT_TOKEN, relay_device_token=FAKE_RELAY_DEVICE_TOKEN)
        cfg.update(extra)
        return self.write_secrets(**cfg)

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.dict(os.environ, {}, clear=False):
            for key in ("USB_HID_REGISTRY", "USB_HID_DONGLE", "USB_HID_SECRETS_FILE", "USB_HID_VIA",
                        "USB_HID_TRANSPORT"):
                os.environ.pop(key, None)
            rc = hidctl.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def assert_no_tokens(self, text: str) -> None:
        for secret in (FAKE_TOKEN, FAKE_RELAY_CLIENT_TOKEN, FAKE_RELAY_DEVICE_TOKEN, FAKE_WIFI_PASSWORD):
            self.assertNotIn(secret, text)

    def test_auto_falls_back_to_relay_when_lan_unreachable(self) -> None:
        relay = self.server(default=(200, {"ok": True, "chars": 2}))
        secrets = self.relay_secrets(relay)
        rc, out, err = self.run_cli("--secrets", str(secrets), "--host", "127.0.0.1",
                                    "--port", str(closed_port()), "type", "hi")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), {"ok": True, "chars": 2})
        self.assertEqual(relay.requests, [{
            "method": "POST", "path": "/d/pico-test-1/kbd/type",
            "auth": f"Bearer {FAKE_RELAY_CLIENT_TOKEN}", "body": {"text": "hi", "delay_ms": 12},
        }])
        self.assertIn("using relay", err)
        self.assert_no_tokens(out + err)

    def test_auto_does_not_fall_back_on_lan_http_errors(self) -> None:
        for status in (401, 400, 429):
            with self.subTest(status=status):
                lan = self.server(default=(status, {"ok": False, "error": "nope"}))
                relay = self.server()
                secrets = self.relay_secrets(relay)
                rc, out, err = self.run_cli("--secrets", str(secrets), "--host", "127.0.0.1",
                                            "--port", str(lan.port), "type", "hi")
                self.assertEqual(rc, 1)
                self.assertIn(f"HTTP {status}", err)
                self.assertEqual(len(lan.requests), 1)
                self.assertEqual(lan.requests[0]["auth"], f"Bearer {FAKE_TOKEN}")
                self.assertEqual(relay.requests, [])
                self.assert_no_tokens(out + err)

    def test_auto_prefers_lan_when_reachable(self) -> None:
        lan = self.server(default=(200, {"ok": True, "via": "lan"}))
        relay = self.server()
        secrets = self.relay_secrets(relay)
        rc, out, _ = self.run_cli("--secrets", str(secrets), "--host", "127.0.0.1",
                                  "--port", str(lan.port), "status")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["via"], "lan")
        self.assertEqual(relay.requests, [])

    def test_auto_uses_relay_directly_with_only_relay_credentials(self) -> None:
        lan = self.server(default=(401, {"error": "unauthorized"}))
        relay = self.server(default=(200, {"ok": True, "chars": 2}))
        secrets = self.relay_secrets(relay, token="")
        rc, out, err = self.run_cli("--secrets", str(secrets), "--host", "127.0.0.1",
                                    "--port", str(lan.port), "type", "hi")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), {"ok": True, "chars": 2})
        self.assertEqual(err, "")
        self.assertEqual(lan.requests, [])
        self.assertEqual(relay.requests[0]["auth"], f"Bearer {FAKE_RELAY_CLIENT_TOKEN}")

    def test_post_dropped_after_connect_is_not_retried(self) -> None:
        lan = self.server(routes={("POST", "/kbd/type"): "drop", ("GET", "/status"): "drop"})
        relay = self.server(default=(200, {"ok": True}))
        secrets = self.relay_secrets(relay)
        rc, _, err = self.run_cli("--secrets", str(secrets), "--host", "127.0.0.1",
                                  "--port", str(lan.port), "type", "hi")
        self.assertEqual(rc, 1)
        self.assertIn("not retried", err)
        self.assertEqual(relay.requests, [])
        # A GET is idempotent, so the same failure does fall back.
        rc, _, err = self.run_cli("--secrets", str(secrets), "--host", "127.0.0.1",
                                  "--port", str(lan.port), "status")
        self.assertEqual(rc, 0, err)
        self.assertEqual([r["path"] for r in relay.requests], ["/d/pico-test-1/status"])

    def test_auto_fallback_is_sticky_within_one_command(self) -> None:
        relay = self.server()
        secrets = self.relay_secrets(relay)
        rc, _, err = self.run_cli("--secrets", str(secrets), "--host", "127.0.0.1", "--port",
                                  str(closed_port()), "drag", "--from-x", "0", "--from-y", "0",
                                  "--to-x", "100", "--to-y", "100", "--steps", "3")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(relay.requests), 6)
        self.assertEqual(err.count("using relay"), 1)

    def test_auto_slow_name_resolution_falls_back_quickly(self) -> None:
        relay = self.server()
        secrets = self.relay_secrets(relay)
        real = socket.getaddrinfo

        def slow(host, *args, **kwargs):
            if host == "absent-dongle.local":
                time.sleep(1.5)
                raise socket.gaierror("not found")
            return real(host, *args, **kwargs)

        d = hidctl.resolve_dongle(secrets=str(secrets), host="absent-dongle.local", env=self.env)
        router = hidctl.Router(d, "auto", timeout=5.0, connect_timeout=0.3)
        started = time.monotonic()
        with mock.patch.object(hidctl.socket, "getaddrinfo", side_effect=slow), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(router("GET", "/status", None), {"ok": True})
        self.assertLess(time.monotonic() - started, 1.2)
        self.assertEqual(router.route_used, "relay")

    def test_via_relay_uses_relay_path_and_client_token(self) -> None:
        lan = self.server()
        relay = self.server(default=(200, {"ok": True, "usage": 233}))
        secrets = self.relay_secrets(relay)
        rc, out, err = self.run_cli("--secrets", str(secrets), "--host", "127.0.0.1",
                                    "--port", str(lan.port), "--via", "relay", "consumer", "vol_up")
        self.assertEqual(rc, 0, err)
        self.assertEqual(lan.requests, [])
        self.assertEqual(relay.requests, [{
            "method": "POST", "path": "/d/pico-test-1/consumer/key",
            "auth": f"Bearer {FAKE_RELAY_CLIENT_TOKEN}", "body": {"usage": 0xE9, "hold_ms": 40},
        }])
        self.assert_no_tokens(out + err)

    def test_via_relay_path_prefix_and_token_fallback(self) -> None:
        relay = self.server()
        secrets = self.write_secrets(relay_url=relay.url + "/hid", hostname="dongle-x")
        rc, _, err = self.run_cli("--secrets", str(secrets), "--via", "relay", "status")
        self.assertEqual(rc, 0, err)
        self.assertEqual(relay.requests[0]["path"], "/hid/d/dongle-x/status")
        self.assertEqual(relay.requests[0]["auth"], f"Bearer {FAKE_TOKEN}")

    def test_via_relay_reports_relay_errors(self) -> None:
        relay = self.server(default=(503, {"ok": False, "error": "device offline"}))
        secrets = self.relay_secrets(relay)
        rc, out, err = self.run_cli("--secrets", str(secrets), "--via", "relay", "status")
        self.assertEqual(rc, 1)
        self.assertIn("HTTP 503", err)
        self.assertIn("device offline", err)
        self.assert_no_tokens(out + err)

    def test_via_lan_never_uses_relay(self) -> None:
        relay = self.server()
        secrets = self.relay_secrets(relay)
        rc, _, err = self.run_cli("--secrets", str(secrets), "--host", "127.0.0.1",
                                  "--port", str(closed_port()), "--via", "lan", "status")
        self.assertEqual(rc, 1)
        self.assertIn("cannot reach", err)
        self.assertEqual(relay.requests, [])

    def test_via_relay_without_config_errors(self) -> None:
        secrets = self.write_secrets()
        rc, _, err = self.run_cli("--secrets", str(secrets), "--via", "relay", "status")
        self.assertEqual(rc, 1)
        self.assertIn("relay", err)

    def test_devices_lists_relay_devices_without_tokens(self) -> None:
        listing = {"ok": True, "devices": [{
            "id": "pico-test-1", "connected": True, "connected_at": "2026-12-10T00:00:00Z",
            "last_seen_at": "2026-12-10T00:00:05Z", "inflight": 0, "remote_addr": "192.0.2.5",
        }]}
        relay = self.server(routes={("GET", "/devices"): (200, listing)})
        secrets = self.relay_secrets(relay)
        rc, out, err = self.run_cli("--secrets", str(secrets), "devices")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), listing)
        self.assertEqual(relay.requests[0]["auth"], f"Bearer {FAKE_RELAY_CLIENT_TOKEN}")
        self.assert_no_tokens(out + err)

    def test_devices_errors_without_relay_or_on_401(self) -> None:
        rc, _, err = self.run_cli("--secrets", str(self.write_secrets()), "devices")
        self.assertEqual(rc, 1)
        self.assertIn("no relay configured", err)
        relay = self.server(default=(401, {"ok": False, "error": "unauthorized"}))
        rc, out, err = self.run_cli("--secrets", str(self.relay_secrets(relay)), "devices")
        self.assertEqual(rc, 1)
        self.assertIn("HTTP 401", err)
        self.assert_no_tokens(out + err)

    def test_list_reports_relay_without_tokens(self) -> None:
        relay = self.server()
        secrets = self.relay_secrets(relay)
        rc, out, err = self.run_cli("--secrets", str(secrets), "list")
        self.assertEqual(rc, 0)
        view = json.loads(out)[0]
        self.assertTrue(view["relay_configured"])
        self.assertEqual(view["relay_device_id"], "pico-test-1")
        self.assertTrue(view["relay_token_configured"])
        self.assert_no_tokens(out + err)
        self.assertNotIn(FAKE_RELAY_CLIENT_TOKEN, repr(hidctl.resolve_dongle(secrets=str(secrets), env={})))

    def test_doctor_reports_relay(self) -> None:
        lan = self.server(routes={
            ("GET", "/health"): (200, {"ok": True, "version": "0.3.0", "usb_mounted": True}),
            ("GET", "/status"): (200, {**DoctorTests.STATUS, "version": "0.3.0",
                                       "relay_configured": True, "relay_connected": True}),
        })
        relay = self.server(routes={
            ("GET", "/health"): (200, {"ok": True, "service": "usb-hid-relay", "connected_devices": 1}),
            ("GET", "/devices"): (200, {"ok": True, "devices": [{"id": "pico-test-1", "connected": True}]}),
        })
        secrets = self.relay_secrets(relay)
        os.chmod(secrets, 0o600)
        rc, out, err = self.run_cli("--secrets", str(secrets), "--host", "127.0.0.1",
                                    "--port", str(lan.port), "doctor")
        report = json.loads(out)
        self.assertEqual(rc, 0, out)
        relay_check = report["checks"]["relay"]
        self.assertTrue(relay_check["relay_configured"])
        self.assertEqual(relay_check["relay_url"], relay.url + "/")
        self.assertTrue(relay_check["relay_health"]["reachable"])
        self.assertTrue(relay_check["device_connected"])
        self.assertTrue(report["checks"]["status"]["relay_connected"])
        self.assertEqual(report["checks"]["health"]["route"], "lan")
        self.assertIsNone(relay.requests[0]["auth"])  # /health is unauthenticated
        self.assertEqual(relay.requests[1]["auth"], f"Bearer {FAKE_RELAY_CLIENT_TOKEN}")
        self.assert_no_tokens(out + err)

    def test_doctor_authenticates_with_only_relay_credentials(self) -> None:
        relay = self.server(routes={
            ("GET", "/d/pico-test-1/health"): (200, {"ok": True, "version": "0.9.2"}),
            ("GET", "/d/pico-test-1/status"): (200, {
                **DoctorTests.STATUS, "usb_mounted": False, "ble_connected": True, "ble_slot": 2,
            }),
            ("GET", "/devices"): (200, {"devices": [{"id": "pico-test-1", "connected": True}]}),
        })
        secrets = self.relay_secrets(relay, token="")
        os.chmod(secrets, 0o600)
        for via in ("auto", "relay"):
            with self.subTest(via=via):
                rc, out, err = self.run_cli("--secrets", str(secrets), "--via", via, "doctor")
                report = json.loads(out)
                self.assertEqual(rc, 0, out + err)
                self.assertTrue(report["ready"])
                self.assertEqual(report["transports"], ["ble"])
                self.assertEqual(report["checks"]["health"]["route"], "relay")
                self.assertTrue(report["checks"]["status"]["authenticated"])
                self.assertFalse(report["checks"]["secrets_file"]["token_configured"])
                self.assertTrue(report["checks"]["secrets_file"]["relay_token_configured"])
                self.assert_no_tokens(out + err)

    def test_doctor_relay_unreachable_or_device_offline(self) -> None:
        secrets = self.write_secrets(relay_url="https://relay.example.invalid", device_id="pico-test-1",
                                     relay_client_token=FAKE_RELAY_CLIENT_TOKEN)
        d = hidctl.resolve_dongle(secrets=str(secrets), env=self.env)

        def down(path, auth):
            raise hidctl.UnreachableError("cannot reach https://relay.example.invalid/health: timed out")

        check = hidctl.check_relay(d, down)
        self.assertFalse(check["ok"])
        self.assertFalse(check["relay_health"]["reachable"])

        def offline(path, auth):
            return {"ok": True, "connected_devices": 0} if path == "/health" else {"ok": True, "devices": []}

        check = hidctl.check_relay(d, offline)
        self.assertFalse(check["ok"])
        self.assertFalse(check["device_connected"])
        self.assert_no_tokens(json.dumps(check))

    def test_doctor_without_relay_is_unchanged(self) -> None:
        d = hidctl.resolve_dongle(secrets=str(self.write_secrets()), env=self.env)
        self.assertEqual(hidctl.check_relay(d, None), {"ok": True, "relay_configured": False})


class BleEndToEndTests(TempWorld):
    """hidctl ble/transport commands against a loopback HTTP server."""

    SLOTS = {
        "ok": True, "enabled": True, "active_slot": 1, "connected": True, "pairing": False,
        "state": "ready", "slots": [
            {"slot": i, "name": n, "paired": bool(n), "active": i == 1, "addr": f"c{i}:00:00:00:00:0{i}"}
            for i, n in enumerate(["office-tv", "iphone-se", "", "", "", ""])
        ],
    }

    def setUp(self) -> None:
        super().setUp()
        self.servers: list[FakeServer] = []

    def tearDown(self) -> None:
        for server in self.servers:
            server.close()
        super().tearDown()

    def server(self, routes: dict | None = None, default: tuple = (200, {"ok": True})) -> FakeServer:
        s = FakeServer(routes, default)
        self.servers.append(s)
        return s

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.dict(os.environ, {}, clear=False):
            for key in ("USB_HID_REGISTRY", "USB_HID_DONGLE", "USB_HID_SECRETS_FILE", "USB_HID_VIA",
                        "USB_HID_TRANSPORT"):
                os.environ.pop(key, None)
            rc = hidctl.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def assert_no_tokens(self, text: str) -> None:
        for secret in (FAKE_TOKEN, FAKE_RELAY_CLIENT_TOKEN, FAKE_RELAY_DEVICE_TOKEN, FAKE_WIFI_PASSWORD):
            self.assertNotIn(secret, text)

    def lan_args(self, lan: FakeServer) -> list[str]:
        return ["--secrets", str(self.write_secrets()), "--host", "127.0.0.1", "--port", str(lan.port)]

    def test_slots_over_lan(self) -> None:
        lan = self.server({("GET", "/ble/slots"): (200, self.SLOTS)})
        rc, out, err = self.run_cli(*self.lan_args(lan), "ble", "slots")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["slots"][0]["name"], "office-tv")
        self.assertEqual(lan.requests, [{"method": "GET", "path": "/ble/slots",
                                         "auth": f"Bearer {FAKE_TOKEN}", "body": None}])
        self.assert_no_tokens(out + err)

    def test_pair_select_forget_disconnect_over_lan(self) -> None:
        lan = self.server()
        args = self.lan_args(lan)
        for argv in (("ble", "pair", "0", "--name", "office-tv"), ("ble", "select", "office-tv"),
                     ("ble", "forget", "4"), ("ble", "disconnect")):
            rc, _, err = self.run_cli(*args, *argv)
            self.assertEqual(rc, 0, err)
        self.assertEqual([(r["path"], r["body"]) for r in lan.requests], [
            ("/ble/pair", {"slot": 0, "timeout_s": 60, "name": "office-tv"}),
            ("/ble/select", {"name": "office-tv"}),
            ("/ble/forget", {"slot": 4}),
            ("/ble/disconnect", {}),
        ])

    def test_select_via_relay(self) -> None:
        relay = self.server(default=(200, {"ok": True, "slot": 1, "selected": True}))
        secrets = self.write_secrets(relay_url=relay.url, device_id="pico-test-1",
                                     relay_client_token=FAKE_RELAY_CLIENT_TOKEN)
        rc, out, err = self.run_cli("--secrets", str(secrets), "--via", "relay", "ble", "select", "1")
        self.assertEqual(rc, 0, err)
        self.assertEqual(relay.requests, [{
            "method": "POST", "path": "/d/pico-test-1/ble/select",
            "auth": f"Bearer {FAKE_RELAY_CLIENT_TOKEN}", "body": {"slot": 1},
        }])
        self.assert_no_tokens(out + err)

    def test_firmware_errors_are_reported(self) -> None:
        cases = {
            ("ble", "select", "2"): (("POST", "/ble/select"), 409, "slot not paired"),
            ("ble", "select", "nope"): (("POST", "/ble/select"), 404, "no slot with that name"),
            ("ble", "pair", "0"): (("POST", "/ble/pair"), 503, "ble unavailable"),
            ("--transport", "ble", "type", "hi"): (("POST", "/kbd/type"), 409, "ble not connected"),
        }
        for argv, (route, status, message) in cases.items():
            with self.subTest(argv=argv):
                lan = self.server({route: (status, {"ok": False, "error": message})})
                rc, out, err = self.run_cli(*self.lan_args(lan), *argv)
                self.assertEqual(rc, 1)
                self.assertIn(f"HTTP {status}", err)
                self.assertIn(message, err)
                self.assertEqual(out, "")
                self.assert_no_tokens(out + err)

    def test_client_side_validation_sends_nothing(self) -> None:
        lan = self.server()
        for argv in (("ble", "pair", "16"), ("ble", "select", "bad/name"),
                     ("--transport", "ble", "abs", "1", "1")):
            with self.subTest(argv=argv):
                rc, out, err = self.run_cli(*self.lan_args(lan), *argv)
                self.assertEqual(rc, 1)
                self.assertTrue(err.startswith("error: "), err)
        self.assertEqual(lan.requests, [])

    def test_transport_sent_over_lan(self) -> None:
        lan = self.server(default=(200, {"ok": True, "transport": "ble"}))
        rc, out, err = self.run_cli(*self.lan_args(lan), "--transport", "ble", "consumer", "play_pause")
        self.assertEqual(rc, 0, err)
        self.assertEqual(lan.requests[0]["body"], {"usage": 0xCD, "hold_ms": 40, "transport": "ble"})
        self.assertEqual(json.loads(out)["transport"], "ble")


class BuildScriptRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.header = self.tmp / "generated" / "generated_config.h"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def macros(self) -> dict[str, str]:
        out = {}
        for line in self.header.read_text(encoding="utf-8").splitlines():
            if line.startswith("#define "):
                _, name, value = line.split(" ", 2)
                out[name] = value
        return out

    def test_dummy_config_enables_tls_relay(self) -> None:
        relay = build_and_flash.write_generated_header(dict(build_and_flash.DUMMY_CONFIG), self.header)
        self.assertIsNotNone(relay)
        m = self.macros()
        self.assertEqual(m["HID_RELAY_HOST"], '"relay.example.invalid"')
        self.assertEqual(m["HID_RELAY_PORT"], "443")
        self.assertEqual(m["HID_RELAY_USE_TLS"], "1")
        self.assertEqual(m["HID_RELAY_PATH_PREFIX"], '""')
        self.assertEqual(m["HID_RELAY_DEVICE_ID"], '"pico-hid-1"')
        self.assertEqual(m["HID_RELAY_DEVICE_TOKEN"], f'"{build_and_flash.DUMMY_CONFIG["relay_device_token"]}"')
        self.assertNotIn("HID_RELAY_CA_PEM", m)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.header.stat().st_mode), 0o600)

    def test_http_url_port_prefix_and_fallbacks(self) -> None:
        cfg = {"hostname": "dongle-x", "token": FAKE_TOKEN, "networks": [],
               "relay_url": "http://relay.example.invalid:8080/hid/"}
        build_and_flash.write_generated_header(cfg, self.header)
        m = self.macros()
        self.assertEqual((m["HID_RELAY_PORT"], m["HID_RELAY_USE_TLS"], m["HID_RELAY_PATH_PREFIX"]),
                         ("8080", "0", '"/hid"'))
        self.assertEqual(m["HID_RELAY_DEVICE_ID"], '"dongle-x"')
        self.assertEqual(m["HID_RELAY_DEVICE_TOKEN"], f'"{FAKE_TOKEN}"')

    def test_no_relay_url_disables_relay(self) -> None:
        cfg = {"hostname": "pico-hid", "token": FAKE_TOKEN, "networks": []}
        self.assertIsNone(build_and_flash.write_generated_header(cfg, self.header))
        m = self.macros()
        self.assertEqual((m["HID_RELAY_HOST"], m["HID_RELAY_DEVICE_ID"], m["HID_RELAY_DEVICE_TOKEN"]),
                         ('""', '""', '""'))

    def test_ca_override_is_c_escaped(self) -> None:
        pem = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
        cfg = dict(build_and_flash.DUMMY_CONFIG, relay_ca_pem=pem)
        build_and_flash.write_generated_header(cfg, self.header)
        self.assertEqual(self.macros()["HID_RELAY_CA_PEM"],
                         '"-----BEGIN CERTIFICATE-----\\nAAAA\\n-----END CERTIFICATE-----\\n"')

    def test_invalid_relay_settings_raise_without_leaking(self) -> None:
        base = dict(build_and_flash.DUMMY_CONFIG)
        cases = [
            dict(base, relay_url="ftp://relay.example.invalid"),
            dict(base, device_id="bad id!"),
            dict(base, relay_device_token="short"),
            dict(base, relay_device_token="has space " + "x" * 20),
            dict(base, relay_ca_pem="not a pem"),
        ]
        for cfg in cases:
            with self.subTest(cfg={k: cfg[k] for k in ("relay_url", "device_id")}):
                with self.assertRaises(build_and_flash.ConfigError) as ctx:
                    build_and_flash.write_generated_header(cfg, self.header)
                self.assertNotIn(cfg["relay_device_token"], str(ctx.exception))

    def test_dummy_build_main_writes_relay_header(self) -> None:
        build_dir = self.tmp / "build"
        header = build_dir / "generated" / "generated_config.h"
        uf2 = build_dir / "pico_wireless_hid.uf2"
        calls = []

        def fake_run(cmd, *args, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ["cmake", "--build"]:
                uf2.write_bytes(b"\0" * 2048)
            return subprocess.CompletedProcess(cmd, 0)

        out = io.StringIO()
        with mock.patch.object(build_and_flash, "BUILD_DIR", build_dir), \
                mock.patch.object(build_and_flash, "GEN_HEADER", header), \
                mock.patch.object(build_and_flash, "UF2_PATH", uf2), \
                mock.patch.object(build_and_flash, "report_size", lambda: None), \
                mock.patch.object(build_and_flash.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(sys, "argv", ["build-and-flash.py", "--dummy-build"]), \
                contextlib.redirect_stdout(out):
            rc = build_and_flash.main()
        self.assertEqual(rc, 0)
        self.assertIn("Relay client: enabled (wss://relay.example.invalid:443/ws/device/pico-hid-1)",
                      out.getvalue())
        self.assertNotIn(build_and_flash.DUMMY_CONFIG["relay_device_token"], out.getvalue())
        self.assertIn('#define HID_RELAY_HOST "relay.example.invalid"', header.read_text())
        self.assertFalse(any("picotool" in c[0] for c in calls))

    def test_relay_bootsel_fallback(self) -> None:
        relay = FakeServer(default=(200, {"ok": True, "rebooting": "bootsel"}))
        try:
            cfg = {"hostname": "pico-hid", "token": FAKE_TOKEN, "relay_url": relay.url,
                   "device_id": "pico-test-1", "relay_client_token": FAKE_RELAY_CLIENT_TOKEN}
            self.assertTrue(build_and_flash.trigger_relay_bootsel(cfg, timeout=3))
            self.assertEqual(relay.requests, [{
                "method": "POST", "path": "/d/pico-test-1/reboot/bootsel",
                "auth": f"Bearer {FAKE_RELAY_CLIENT_TOKEN}", "body": {},
            }])
            self.assertFalse(build_and_flash.trigger_relay_bootsel({"token": FAKE_TOKEN}))
        finally:
            relay.close()


class FirmwareTlsConfigTests(unittest.TestCase):
    """Guards the relay TLS settings needed for current Let's Encrypt chains
    (leaf P-256 -> YE1 -> Root YE -> ISRG Root X2 cross-signed by ISRG Root X1)."""

    FIRMWARE = SCRIPTS.parent / "firmware"
    ROOT_FINGERPRINTS = {
        # ISRG Root X1 (RSA 4096) and ISRG Root X2 (ECDSA P-384), SHA-256 of the DER
        "96bcec06264976f37460779acf28c5a7cfe8a3c0aae11a8ffcee05c0bddf08c6",
        "69729b8e15a86efc177a57afb7171dfc64add28c2fca8cf1507e34453ccb1470",
    }

    def test_mbedtls_config_enables_chain_requirements(self) -> None:
        import re
        text = (self.FIRMWARE / "mbedtls_config.h").read_text(encoding="utf-8")
        defined = set(re.findall(r"^#define\s+(MBEDTLS_\w+)", text, re.M))
        required = {
            "MBEDTLS_ECP_DP_SECP256R1_ENABLED", "MBEDTLS_ECP_DP_SECP384R1_ENABLED",
            "MBEDTLS_SHA256_C", "MBEDTLS_SHA384_C", "MBEDTLS_SHA512_C",
            "MBEDTLS_RSA_C", "MBEDTLS_PKCS1_V15", "MBEDTLS_ECDSA_C", "MBEDTLS_ECDH_C",
            "MBEDTLS_KEY_EXCHANGE_ECDHE_ECDSA_ENABLED", "MBEDTLS_KEY_EXCHANGE_ECDHE_RSA_ENABLED",
            "MBEDTLS_GCM_C", "MBEDTLS_SSL_SERVER_NAME_INDICATION", "MBEDTLS_X509_CRT_PARSE_C",
            "MBEDTLS_PEM_PARSE_C",
        }
        self.assertEqual(required - defined, set())
        in_len = int(re.search(r"^#define\s+MBEDTLS_SSL_IN_CONTENT_LEN\s+(\d+)", text, re.M).group(1))
        self.assertGreaterEqual(in_len, 8192)
        lwip = (self.FIRMWARE / "lwipopts.h").read_text(encoding="utf-8")
        self.assertRegex(lwip, r"#define\s+ALTCP_MBEDTLS_AUTHMODE\s+MBEDTLS_SSL_VERIFY_REQUIRED")

    def test_default_ca_bundle_pins_isrg_x1_and_x2(self) -> None:
        import base64
        import hashlib
        import re
        src = (self.FIRMWARE / "relay_client.c").read_text(encoding="utf-8")
        block = src.split("static const char relay_ca_pem[] =\n", 1)[1].split(";\n", 1)[0]
        pem = "".join(s.replace("\\n", "\n") for s in re.findall(r'"((?:[^"\\]|\\.)*)"', block))
        ders = [base64.b64decode("".join(body.split()))
                for body in re.findall(r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", pem, re.S)]
        self.assertEqual({hashlib.sha256(d).hexdigest() for d in ders}, self.ROOT_FINGERPRINTS)


if __name__ == "__main__":
    unittest.main()


class FirmwareBleConfigTests(unittest.TestCase):
    """Static guards for the BLE HID firmware (no hardware): report map sizes
    match what ble_hid_send_* transmits, the GATT profile requires encryption,
    and the slot sector stays clear of BTstack's TLV flash bank."""

    FIRMWARE = SCRIPTS.parent / "firmware"

    def report_map(self) -> list[int]:
        import hid_desc_util  # tests/ helper: compiles the real initializer
        return hid_desc_util.ble_report_map()

    @staticmethod
    def report_bits(desc: list[int]) -> dict:
        """Minimal HID short-item parser: bits per (main item kind, report id)."""
        bits: dict = {}
        size = count = rid = 0
        i = 0
        while i < len(desc):
            prefix = desc[i]
            n = (0, 1, 2, 4)[prefix & 0x03]
            data = int.from_bytes(bytes(desc[i + 1:i + 1 + n]), "little") if n else 0
            tag_type = prefix & 0xFC
            if tag_type == 0x74:
                size = data
            elif tag_type == 0x94:
                count = data
            elif tag_type == 0x84:
                rid = data
            elif tag_type in (0x80, 0x90, 0xB0):  # Input, Output, Feature
                key = ({0x80: "in", 0x90: "out", 0xB0: "feat"}[tag_type], rid)
                bits[key] = bits.get(key, 0) + size * count
            i += 1 + n
        return bits

    def test_report_sizes_match_sent_reports(self) -> None:
        bits = self.report_bits(self.report_map())
        self.assertEqual(bits, {("in", 1): 64, ("out", 1): 8, ("in", 2): 40, ("in", 3): 16,
                                ("in", 4): 56, ("feat", 4): 8, ("in", 5): 56})
        src = (self.FIRMWARE / "ble_hid.c").read_text(encoding="utf-8")
        self.assertIn("uint8_t r[8] = {modifiers, 0,", src)
        self.assertIn("uint8_t r[5] = {(uint8_t)(buttons & 0x1F)", src)
        self.assertIn("uint8_t r[2] = {(uint8_t)(usage & 0xFF)", src)
        self.assertIn("uint8_t r[PH_TOUCH_REPORT_LEN];\n    ph_pack_touch(", src)
        self.assertIn("uint8_t r[PH_GAMEPAD_REPORT_LEN];\n    ph_pack_gamepad(", src)
        header = (self.FIRMWARE / "hid_report_desc.h").read_text(encoding="utf-8")
        self.assertIn("#define PH_TOUCH_REPORT_LEN  7", header)
        self.assertIn("#define PH_GAMEPAD_REPORT_LEN 7", header)

    def test_gatt_profile(self) -> None:
        import re
        gatt = (self.FIRMWARE / "ble_hid.gatt").read_text(encoding="utf-8")
        self.assertIn("PRIMARY_SERVICE, ORG_BLUETOOTH_SERVICE_HUMAN_INTERFACE_DEVICE", gatt)
        self.assertIn("#import <battery_service.gatt>", gatt)
        self.assertIn("#import <device_information_service.gatt>", gatt)
        refs = re.findall(r"^REPORT_REFERENCE, READ, (\d+), (\d+)", gatt, re.M)
        self.assertEqual(refs, [("1", "1"), ("1", "2"), ("2", "1"), ("3", "1"), ("4", "1"), ("4", "3"),
                                ("5", "1")])
        reports = [line for line in gatt.splitlines()
                   if line.startswith("CHARACTERISTIC, ORG_BLUETOOTH_CHARACTERISTIC_REPORT,")]
        self.assertEqual(len(reports), 7)
        self.assertTrue(all("ENCRYPTION_KEY_SIZE_16" in line for line in reports))
        src = (self.FIRMWARE / "ble_hid.c").read_text(encoding="utf-8")
        self.assertIn("#define HID_REPORT_COUNT 7", src)
        # Single GATT DB keeps GATT_DATABASE_HASH constant across slots and OTA updates.
        self.assertNotIn("att_set_db", src)
        self.assertFalse((self.FIRMWARE / "ble_hid_standard.gatt").exists())
        self.assertIn("SM_AUTHREQ_SECURE_CONNECTION | SM_AUTHREQ_BONDING", src)
        self.assertIn("IO_CAPABILITY_NO_INPUT_NO_OUTPUT", src)

    def test_slot_sector_below_btstack_bank(self) -> None:
        src = (self.FIRMWARE / "ble_hid.c").read_text(encoding="utf-8")
        layout = (self.FIRMWARE / "flash_layout.h").read_text(encoding="utf-8")
        self.assertIn("#define SLOT_STORE_OFFSET (PICO_FLASH_BANK_STORAGE_OFFSET - FLASH_SECTOR_SIZE)", layout)
        self.assertIn("SLOT_STORE_OFFSET + FLASH_SECTOR_SIZE <= PICO_FLASH_BANK_STORAGE_OFFSET", src)
        self.assertIn("flash_safe_execute(flash_write_slot_sector", src)
        # Defaults for pico2_w (4 MiB, RP2350 A2 support): TLV bank at
        # 0x3FD000..0x3FEFFF, last sector reserved for erratum RP2350-E10.
        flash, sector = 4 * 1024 * 1024, 4096
        bank_offset = flash - sector - 2 * sector
        slot_offset = bank_offset - sector
        self.assertEqual((slot_offset, bank_offset), (0x3FC000, 0x3FD000))

    def test_ble_slot_constants_match_hidctl(self) -> None:
        import re
        header = (self.FIRMWARE / "ble_hid.h").read_text(encoding="utf-8")
        self.assertEqual(int(re.search(r"#define BLE_SLOT_COUNT (\d+)", header).group(1)), hidctl.BLE_SLOT_COUNT)
        self.assertEqual(int(re.search(r"#define BLE_PAIR_TIMEOUT_MAX_S (\d+)", header).group(1)),
                         hidctl.BLE_PAIR_TIMEOUT_MAX)
        self.assertEqual(int(re.search(r"#define BLE_SLOT_NAME_MAX (\d+)", header).group(1)) - 1, 31)
        main_c = (self.FIRMWARE / "main.c").read_text(encoding="utf-8")
        self.assertIn('#define FW_VERSION "0.9.2"', main_c)
        self.assertEqual(hidctl.BLE_SLOT_COUNT, 16)
        btstack = (self.FIRMWARE / "btstack_config.h").read_text(encoding="utf-8")
        self.assertIn("#define MAX_NR_LE_DEVICE_DB_ENTRIES 16", btstack)
        self.assertIn("#define NVM_NUM_DEVICE_DB_ENTRIES 16", btstack)
        self.assertIn('{\\"ok\\":false,\\"error\\":\\"absolute mouse requires usb transport\\"}', main_c)


class M6CommandTests(unittest.TestCase):
    """usb on|off, keepawake, and batch payloads (Pico Hands v0.5.0)."""

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("USB_HID_TRANSPORT", None)

    def run_cmd(self, *argv: str) -> list[tuple]:
        calls = []
        args = hidctl.build_parser().parse_args(list(argv))
        hidctl.dispatch(args, lambda m, p, b: calls.append((m, p, b)) or {"ok": True})
        return calls

    def test_usb_on_off(self) -> None:
        self.assertEqual(self.run_cmd("usb", "off"), [("POST", "/usb/enable", {"enabled": False})])
        self.assertEqual(self.run_cmd("usb", "on"), [("POST", "/usb/enable", {"enabled": True})])

    def test_led_query_and_set(self) -> None:
        self.assertEqual(self.run_cmd("led"), [("GET", "/led", None)])
        for mode in ("auto", "off", "on"):
            self.assertEqual(self.run_cmd("led", mode), [("POST", "/led", {"mode": mode})])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            hidctl.build_parser().parse_args(["led", "blink"])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            hidctl.build_parser().parse_args(["usb", "maybe"])

    def test_keepawake_payloads(self) -> None:
        self.assertEqual(self.run_cmd("keepawake", "on"), [("POST", "/keepawake", {"enabled": True})])
        self.assertEqual(self.run_cmd("keepawake", "on", "--interval-s", "30", "--transport", "ble"),
                         [("POST", "/keepawake", {"enabled": True, "interval_s": 30, "transport": "ble"})])
        self.assertEqual(self.run_cmd("--transport", "usb", "keepawake", "off"),
                         [("POST", "/keepawake", {"enabled": False, "transport": "usb"})])
        for bad in ("4", "3601"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "--interval-s must be 5-3600"):
                self.run_cmd("keepawake", "on", "--interval-s", bad)

    def test_batch_from_json_flag(self) -> None:
        batch = {"steps": [{"op": "key", "key": "cmd+space"}, {"op": "wait", "ms": 200},
                           {"op": "type", "text": "notes\n"}]}
        calls = self.run_cmd("batch", "--json", json.dumps(batch))
        self.assertEqual(calls, [("POST", "/batch", {"steps": [
            {"op": "key", "modifiers": 0x08, "keys": [0x2C]},
            {"op": "wait", "ms": 200},
            {"op": "type", "text": "notes\n"},
        ]})])

    def test_batch_from_file_and_stdin(self) -> None:
        steps = [{"op": "consumer", "key": "play_pause"}]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "macro.json"
            path.write_text(json.dumps(steps), encoding="utf-8")
            self.assertEqual(self.run_cmd("batch", "--file", str(path)),
                             [("POST", "/batch", {"steps": [{"op": "consumer", "usage": 0x00CD}]})])
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"steps": steps}))):
            self.assertEqual(self.run_cmd("batch", "--transport", "ble"),
                             [("POST", "/batch", {"transport": "ble",
                                                  "steps": [{"op": "consumer", "usage": 0x00CD}]})])
        with mock.patch.object(sys, "stdin", io.StringIO("[]")):
            with self.assertRaisesRegex(ValueError, "non-empty"):
                self.run_cmd("batch", "--file", "-")

    def test_batch_source_errors(self) -> None:
        with self.assertRaisesRegex(ValueError, "not both"):
            hidctl.load_batch_source("[]", "x.json")
        with self.assertRaisesRegex(ValueError, "invalid batch JSON from --json"):
            hidctl.load_batch_source("{nope", None)
        with self.assertRaisesRegex(ValueError, "cannot read batch file"):
            hidctl.load_batch_source(None, "/nonexistent/macro.json")
        tty = mock.Mock()
        tty.isatty.return_value = True
        with self.assertRaisesRegex(ValueError, "--json, --file, or JSON on stdin"):
            hidctl.load_batch_source(None, None, stdin=tty)

    def test_batch_duplicate_keys_rejected(self) -> None:
        # Python keeps the last duplicate, the firmware reads the first.
        for raw, key in (('[{"op": "wait", "ms": 1, "ms": 2}]', "ms"),
                         ('{"steps": [{"op": "wait", "ms": 1}], "steps": []}', "steps"),
                         ('[{"op": "key", "key": 4, "op": "wait"}]', "op")):
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(ValueError, f"duplicate key '{key}'"):
                    hidctl.load_batch_source(raw, None)
        self.assertEqual(hidctl.load_batch_source('[{"op": "wait", "ms": 1}, {"op": "wait", "ms": 2}]', None),
                         [{"op": "wait", "ms": 1}, {"op": "wait", "ms": 2}])

    def test_batch_step_byte_limit(self) -> None:
        # {"op":"type","text":"..."} is 23 bytes plus the escaped text. A
        # 1023-byte step passes the byte check but, at 1024 events, can never
        # fit the queue.
        fits = [{"op": "type", "text": "\n" * 488 + "a" * 24}]  # 1023 bytes serialized
        with self.assertRaisesRegex(ValueError, r"^batch expands to 1024 HID events"):
            hidctl.normalize_batch(fits)
        over = [{"op": "wait", "ms": 1}, {"op": "type", "text": "\n" * 489 + "a" * 23}]  # 1024 bytes
        with self.assertRaisesRegex(ValueError, r"^steps\[1\]: step is 1024 bytes serialized \(max 1023\)"):
            hidctl.normalize_batch(over)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(hidctl, "resolve_dongle", side_effect=AssertionError("resolved")):
            rc = hidctl.main(["batch", "--dry-run", "--json", json.dumps(over)])
        self.assertNotEqual(rc, 0)
        self.assertNotIn('"dry_run"', out.getvalue())

    def test_batch_event_count_per_op(self) -> None:
        cases = [
            ({"op": "key", "key": 4}, 2), ({"op": "key", "key": 4, "action": "down"}, 1),
            ({"op": "key", "action": "up"}, 1), ({"op": "type", "text": "abc"}, 6),
            ({"op": "mouse_move"}, 1), ({"op": "mouse_move", "dx": 127}, 1), ({"op": "mouse_move", "dx": 128}, 2),
            ({"op": "mouse_move", "dx": -254, "dy": 255}, 3), ({"op": "mouse_move", "wheel": 8128}, 64),
            ({"op": "mouse_click"}, 2), ({"op": "mouse_click", "count": 3}, 6),
            ({"op": "mouse_abs", "x": 1}, 1), ({"op": "mouse_abs", "x": 1, "click": True}, 3),
            ({"op": "mouse_scroll", "dy": 1}, 1), ({"op": "consumer", "usage": 0xE9}, 2),
            ({"op": "wait", "ms": 0}, 0), ({"op": "wait", "ms": 1}, 1),
            ({"op": "touch_tap", "x": 1, "y": 1}, 2), ({"op": "touch_down", "x": 1, "y": 1}, 1),
            ({"op": "touch_move", "x": 1, "y": 1}, 1), ({"op": "touch_up"}, 1),
            ({"op": "touch_swipe", "x1": 0, "y1": 0, "x2": 1, "y2": 1}, 14),
            ({"op": "touch_swipe", "x1": 0, "y1": 0, "x2": 1, "y2": 1, "steps": 2}, 4),
            ({"op": "gamepad_state"}, 1), ({"op": "gamepad_press", "buttons": 1}, 2), ({"op": "gamepad_release"}, 1),
        ]
        for step, events in cases:
            with self.subTest(step=step):
                self.assertEqual(hidctl.batch_step_events(step), events)
        body = hidctl.normalize_batch([c[0] for c in cases[:20]])
        self.assertEqual(hidctl.batch_event_count(body), sum(c[1] for c in cases[:20]))

    def test_batch_over_queue_slots_rejected(self) -> None:
        ok = [{"op": "type", "text": "a" * 255}, {"op": "wait", "ms": 1}]  # 511 events
        self.assertEqual(hidctl.batch_event_count(hidctl.normalize_batch(ok)), hidctl.BATCH_QUEUE_SLOTS)
        for over in (ok + [{"op": "wait", "ms": 2}],
                     [{"op": "touch_swipe", "x1": 0, "y1": 0, "x2": 1, "y2": 1, "steps": 40}] * 12
                     + [{"op": "type", "text": "abcd"}],  # 504 + 8
                     [{"op": "mouse_move", "dx": 8128}] * 8 + [{"op": "mouse_click"}]):
            with self.subTest(n=len(over)), self.assertRaisesRegex(
                    ValueError, r"^batch expands to (51[2-9]|5[2-9]\d) HID events, more than the dongle's 511 queue slots"):
                hidctl.normalize_batch(over)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(hidctl, "resolve_dongle", side_effect=AssertionError("resolved")):
            rc = hidctl.main(["batch", "--dry-run", "--json", json.dumps(ok + [{"op": "wait", "ms": 2}])])
        self.assertNotEqual(rc, 0)
        self.assertNotIn('"dry_run"', out.getvalue())

    def test_batch_dry_run_reports_event_count(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(hidctl, "resolve_dongle", side_effect=AssertionError("resolved")):
            rc = hidctl.main(["batch", "--dry-run", "--json",
                              '[{"op":"type","text":"hi"},{"op":"touch_swipe","x1":0,"y1":0,"x2":1,"y2":1,'
                              '"steps":5}]'])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["events"], 4 + 7)

    def test_swipe_pacing_documented(self) -> None:
        readme = (SCRIPTS.parent / "README.md").read_text(encoding="utf-8")
        skill = (SCRIPTS.parents[2] / "skills" / "usb-hid" / "SKILL.md").read_text(encoding="utf-8")
        for doc in (readme, skill):
            text = " ".join(doc.split())
            self.assertIn("scheduling target", text)
            self.assertIn("USB every 5 ms" if doc is skill else "USB interrupt endpoints every 5 ms", text)
            self.assertIn("connection interval", text)
        self.assertIn("511 expanded HID events", " ".join(skill.split()))

    def test_batch_dry_run_needs_no_dongle(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(hidctl, "resolve_dongle", side_effect=AssertionError("resolved")):
            rc = hidctl.main(["batch", "--dry-run", "--json", '[{"op":"mouse_click","button":"right"}]'])
        self.assertEqual(rc, 0)
        res = json.loads(out.getvalue())
        self.assertEqual(res["request"], {"method": "POST", "path": "/batch",
                                          "body": {"steps": [{"op": "mouse_click", "button": 2}]}})

    def test_new_consumer_names_in_payloads(self) -> None:
        for name, usage in (("stop", 0xB7), ("sleep", 0x32), ("search", 0x221), ("captions", 0x61),
                            ("brightness_up", 0x6F), ("brightness-down", 0x70)):
            with self.subTest(name=name):
                self.assertEqual(self.run_cmd("consumer", name),
                                 [("POST", "/consumer/key", {"usage": usage, "hold_ms": 40})])


class NormalizeBatchTests(unittest.TestCase):
    def test_conveniences(self) -> None:
        body = hidctl.normalize_batch([
            {"op": "key", "key": "shift+tab", "hold_ms": 50},
            {"op": "key", "keys": ["ctrl", "c"]},
            {"op": "key", "key": 0x28},
            {"op": "mouse_abs", "x": 1.0, "y": 0.25, "norm": True, "click": True, "button": "left"},
            {"op": "mouse_abs", "x": 100, "y": 200},
            {"op": "consumer", "usage": "0x0223"},
            {"op": "consumer", "key": "vol_up", "transport": "ble"},
        ], transport="usb")
        self.assertEqual(body, {"transport": "usb", "steps": [
            {"op": "key", "hold_ms": 50, "modifiers": 0x02, "keys": [0x2B]},
            {"op": "key", "keys": [0x06], "modifiers": 0x01},
            {"op": "key", "key": 0x28},
            {"op": "mouse_abs", "x": 32767, "y": 8192, "click": True, "button": 1},
            {"op": "mouse_abs", "x": 100, "y": 200},
            {"op": "consumer", "usage": 0x0223},
            {"op": "consumer", "transport": "ble", "usage": 0x00E9},
        ]})

    def test_batch_transport_wins_over_flag(self) -> None:
        body = hidctl.normalize_batch({"transport": "ble", "steps": [{"op": "wait", "ms": 1}]}, transport="usb")
        self.assertEqual(body["transport"], "ble")
        self.assertNotIn("transport", hidctl.normalize_batch([{"op": "wait", "ms": 1}]))

    def test_rejections(self) -> None:
        cases = [
            ("nope", "JSON object"),
            ({"steps": []}, "non-empty"),
            ({"steps": [{"op": "wait", "ms": 1}], "extra": 1}, "unknown batch field"),
            ({"transport": "wifi", "steps": [{"op": "wait", "ms": 1}]}, "batch transport"),
            ([{"op": "wait", "ms": 0}] * 65, "max 64"),
            ([{"op": "fly"}], r"steps\[0\]: op must be one of"),
            ([1], "step must be an object"),
            ([{"op": "key", "key": "cmd+bogus"}], "Unknown key"),
            ([{"op": "key", "keys": ["a", 5]}], "all key names or all keycodes"),
            ([{"op": "type"}], "text string"),
            ([{"op": "type", "text": "é"}], "printable US-ASCII"),
            ([{"op": "type", "text": "x" * 513}], "longer than 512"),
            ([{"op": "mouse_click", "button": "thumb"}], "unknown button"),
            ([{"op": "mouse_abs", "x": 1, "y": 1, "transport": "ble"}], "only exists on USB"),
            ({"transport": "ble", "steps": [{"op": "mouse_abs", "x": 1, "y": 1}]}, "only exists on USB"),
            ([{"op": "consumer", "key": "warp"}], "Unknown consumer usage"),
            ([{"op": "wait", "ms": 5001}], "0-5000"),
            ([{"op": "wait", "ms": True}], "0-5000"),
            ([{"op": "wait", "ms": 5000}] * 7, "30000"),
            ([{"op": "key", "key": 4, "transport": "x"}], r"steps\[0\]: transport"),
            ([{"op": "type", "text": "a" * 500, "delay_ms": 4}] * 20, "bytes"),
        ]
        for data, pattern in cases:
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ValueError, pattern):
                hidctl.normalize_batch(data)

    def test_strict_field_types_ranges_and_conflicts(self) -> None:
        # Every case must raise a step-indexed ValueError (never TypeError or
        # a silently accepted body), mirroring firmware/main.c batch_step_*.
        cases = [
            ({"op": "mouse_move", "dx": 9000}, r"steps\[0\]: dx must be an integer -8128\.\.8128"),
            ({"op": "mouse_move", "dy": None}, r"steps\[0\]: dy must be an integer"),
            ({"op": "mouse_move", "dx": True}, r"steps\[0\]: dx must be an integer"),
            ({"op": "mouse_move", "dx": 1.5}, r"steps\[0\]: dx must be an integer"),
            ({"op": "mouse_move", "buttons": 32}, r"steps\[0\]: button mask 32 out of range"),
            ({"op": "mouse_abs", "x": None, "y": 1}, r"steps\[0\]: x must be an integer 0\.\.32767"),
            ({"op": "mouse_abs", "x": 40000}, r"steps\[0\]: x must be an integer"),
            ({"op": "mouse_abs", "x": -1}, r"steps\[0\]: x must be an integer"),
            ({"op": "mouse_abs", "x": 10.5}, r"steps\[0\]: x must be an integer"),
            ({"op": "mouse_abs", "x": "1"}, r"steps\[0\]: x must be an integer"),
            ({"op": "mouse_abs", "x": 1.5, "norm": True}, r"steps\[0\]: x must be a number 0\.\.1"),
            ({"op": "mouse_abs", "x": True, "norm": True}, r"steps\[0\]: x must be a number 0\.\.1"),
            ({"op": "mouse_abs", "x": 0.5, "norm": "yes"}, r"steps\[0\]: norm must be true or false"),
            ({"op": "mouse_abs", "click": "yes"}, r"steps\[0\]: click must be true or false"),
            ({"op": "mouse_abs", "button": 0}, r"steps\[0\]: button mask 0 out of range \(1-31\)"),
            ({"op": "mouse_abs", "button": None}, r"steps\[0\]: button must be a name or an integer"),
            ({"op": "mouse_click", "count": 4}, r"steps\[0\]: count must be an integer 1\.\.3"),
            ({"op": "mouse_click", "count": None}, r"steps\[0\]: count must be an integer"),
            ({"op": "mouse_click", "button": 99}, r"steps\[0\]: button mask 99 out of range"),
            ({"op": "mouse_click", "hold_ms": 1}, r"steps\[0\]: hold_ms must be an integer 4\.\.2000"),
            ({"op": "mouse_scroll", "dy": 200}, r"steps\[0\]: dy must be an integer -127\.\.127"),
            ({"op": "mouse_scroll", "dy": 1, "wheel": 2}, r"steps\[0\]: use dy or wheel, not both"),
            ({"op": "mouse_scroll", "dx": 1, "pan": 2}, r"steps\[0\]: use dx or pan, not both"),
            ({"op": "key", "key": "cmd+a", "keys": [4]}, r"steps\[0\]: use key or keys, not both"),
            ({"op": "key", "key": "a", "keys": ["b"]}, r"steps\[0\]: use key or keys, not both"),
            ({"op": "key", "key": None}, r"steps\[0\]: key must be a key combo string or a keycode"),
            ({"op": "key", "key": 256}, r"steps\[0\]: key must be a key combo string or a keycode"),
            ({"op": "key", "key": True}, r"steps\[0\]: key must be a key combo string or a keycode"),
            ({"op": "key", "keys": [4, None]}, r"steps\[0\]: keys must be keycodes 0\.\.255"),
            ({"op": "key", "keys": [4, 256]}, r"steps\[0\]: keys must be keycodes 0\.\.255"),
            ({"op": "key", "keys": "a"}, r"steps\[0\]: keys must be a list"),
            ({"op": "key", "keys": [1, 2, 3, 4, 5, 6, 7]}, r"steps\[0\]: at most 6 keys"),
            ({"op": "key", "key": "a+b+c+d+e+f+g"}, r"steps\[0\]: at most 6 keys"),
            ({"op": "key", "key": "cmd+a", "modifiers": None}, r"steps\[0\]: modifiers must be an integer"),
            ({"op": "key", "key": "cmd+a", "modifiers": "1"}, r"steps\[0\]: modifiers must be an integer"),
            ({"op": "key", "modifiers": 256}, r"steps\[0\]: modifiers must be an integer 0\.\.255"),
            ({"op": "key", "key": 4, "action": "hold"}, r"steps\[0\]: action must be tap, down or up"),
            ({"op": "key", "key": 4, "action": None}, r"steps\[0\]: action must be tap, down or up"),
            ({"op": "key"}, r"steps\[0\]: key step needs key, keys or modifiers"),
            ({"op": "key", "key": "0x1ff"}, r"steps\[0\]: Unknown key or modifier"),
            ({"op": "type", "text": "hi", "delay_ms": 300}, r"steps\[0\]: delay_ms must be an integer 4\.\.200"),
            ({"op": "consumer", "usage": 0xE9, "key": "mute"}, r"steps\[0\]: use usage or key, not both"),
            ({"op": "consumer", "usage": None}, r"steps\[0\]: usage must be a name or an integer"),
            ({"op": "consumer", "usage": 0x400}, r"steps\[0\]: usage must be a name or an integer"),
            ({"op": "consumer", "key": 5}, r"steps\[0\]: key must be a consumer key name"),
            ({"op": "consumer"}, r"steps\[0\]: consumer step needs usage or key"),
            ({"op": "consumer", "key": "warp"}, r"steps\[0\]: Unknown consumer usage"),
            ({"op": "wait", "ms": None}, r"steps\[0\]: wait ms must be an integer"),
            ({"op": "wait", "ms": 1, "dx": 3}, r"steps\[0\]: unknown field\(s\) for wait: dx"),
            ({"op": "key", "key": 4, "transport": None}, r"steps\[0\]: transport must be one of"),
            ({"op": "key", "key": 4, "transport": ["usb"]}, r"steps\[0\]: transport must be one of"),
            ({"op": ["key"]}, r"steps\[0\]: op must be one of"),
        ]
        for step, pattern in cases:
            with self.subTest(step=step):
                with self.assertRaisesRegex(ValueError, pattern):
                    hidctl.normalize_batch([step])
                # The same step later in a batch reports its own index.
                with self.assertRaisesRegex(ValueError, pattern.replace(r"steps\[0\]", r"steps\[1\]")):
                    hidctl.normalize_batch([{"op": "wait", "ms": 1}, step])
        with self.assertRaisesRegex(ValueError, "batch transport"):
            hidctl.normalize_batch({"transport": None, "steps": [{"op": "wait", "ms": 1}]})

    def test_valid_edge_values_are_accepted(self) -> None:
        body = hidctl.normalize_batch([
            {"op": "mouse_move", "dx": 8128, "dy": -8128, "buttons": "left"},
            {"op": "mouse_abs", "x": 0, "y": 32767, "buttons": 0, "click": False},
            {"op": "mouse_abs", "x": 0, "y": 1, "norm": True},
            {"op": "mouse_scroll", "wheel": -127, "pan": 127},
            {"op": "key", "action": "up"},
            {"op": "key", "key": "cmd"},
            {"op": "key", "keys": [], "modifiers": 2},
            {"op": "consumer", "usage": 1, "hold_ms": 4},
        ])
        self.assertEqual(body["steps"], [
            {"op": "mouse_move", "dx": 8128, "dy": -8128, "buttons": 1},
            {"op": "mouse_abs", "x": 0, "y": 32767, "buttons": 0, "click": False},
            {"op": "mouse_abs", "x": 0, "y": 32767},
            {"op": "mouse_scroll", "wheel": -127, "pan": 127},
            {"op": "key", "action": "up"},
            {"op": "key", "modifiers": 0x08},
            {"op": "key", "modifiers": 2},
            {"op": "consumer", "usage": 1, "hold_ms": 4},
        ])

    def test_dry_run_reports_invalid_step_cleanly(self) -> None:
        for raw in ('[{"op":"mouse_abs","x":null}]', '[{"op":"mouse_move","dx":9000}]',
                    '[{"op":"key","key":"cmd+a","keys":[4]}]', '[{"op":"key","key":"a","modifiers":null}]'):
            with self.subTest(raw=raw):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                        mock.patch.object(hidctl, "resolve_dongle", side_effect=AssertionError("resolved")):
                    rc = hidctl.main(["batch", "--dry-run", "--json", raw])
                self.assertNotEqual(rc, 0)
                self.assertNotIn('"dry_run": true', out.getvalue())
                self.assertIn("steps[0]", out.getvalue() + err.getvalue())
                self.assertNotIn("Traceback", out.getvalue() + err.getvalue())

    def test_limits_match_firmware(self) -> None:
        main_c = (SCRIPTS.parent / "firmware" / "main.c").read_text(encoding="utf-8")
        import re
        consts = dict(re.findall(r"#define (BATCH_\w+)\s+(\d+)", main_c))
        self.assertEqual(int(consts["BATCH_MAX_STEPS"]), hidctl.BATCH_MAX_STEPS)
        self.assertEqual(int(consts["BATCH_WAIT_MAX_MS"]), hidctl.BATCH_WAIT_MAX_MS)
        self.assertEqual(int(consts["BATCH_TOTAL_WAIT_MS"]), hidctl.BATCH_TOTAL_WAIT_MAX_MS)
        self.assertEqual(int(consts["BATCH_TEXT_MAX"]), hidctl.BATCH_TEXT_MAX)
        self.assertIn("#define BATCH_MOVE_MAX         (127 * 64)", main_c)
        self.assertEqual(hidctl.BATCH_MOVE_MAX, 127 * 64)
        req = int(re.search(r"#define HTTP_REQ_BUF_SIZE (\d+)", main_c).group(1))
        self.assertGreaterEqual(req, hidctl.BATCH_MAX_BYTES + 512)
        relay_c = (SCRIPTS.parent / "firmware" / "relay_client.c").read_text(encoding="utf-8")
        msg = int(re.search(r"#define RELAY_MAX_MSG\s+(\d+)", relay_c).group(1))
        self.assertGreaterEqual(msg, hidctl.BATCH_MAX_BYTES + 256)
        server = (SCRIPTS.parent / "relay" / "server.mjs").read_text(encoding="utf-8")
        self.assertIn(f"maxBodyBytes: {{ min: 1, max: 65536, default: {hidctl.BATCH_MAX_BYTES} }}", server)
        self.assertIn("#define KEEPAWAKE_INTERVAL_MIN_S 5", main_c)
        self.assertIn("#define KEEPAWAKE_INTERVAL_MAX_S 3600", main_c)

    def test_compact_request_bodies(self) -> None:
        server = FakeServer()
        try:
            hidctl.http_json(f"{server.url}/batch", "POST", {"steps": [{"op": "wait", "ms": 1}]})
        finally:
            server.close()
        self.assertEqual(server.requests[0]["body"], {"steps": [{"op": "wait", "ms": 1}]})


class DoctorM6Tests(TempWorld):
    STATUS = DoctorTests.STATUS
    dongle = DoctorTests.dongle
    fake_call = DoctorTests.fake_call
    assert_clean = DoctorTests.assert_clean
    M6_STATUS = dict(DoctorTests.STATUS, version="0.5.0", usb_enabled=True, ble_enabled=True,
                     ble_connected=False, ble_slot=1, ble_pairing=False, ble_state="advertising",
                     ble_adv_mode="directed", ble_connect_count=3, ble_last_connected_ms=42000,
                     ble_last_disconnect_reason=0x13, keepawake_enabled=True, keepawake_interval_s=60,
                     keepawake_transport="auto", keepawake_nudges=7)

    def test_m6_fields_and_diagnostics(self) -> None:
        call, _ = self.fake_call({"ok": True, "usb_mounted": True}, self.M6_STATUS)
        report = hidctl.run_doctor(self.dongle(), call)
        self.assertTrue(report["ready"])
        self.assertTrue(report["usb_enabled"])
        self.assertEqual(report["keepawake"], {"enabled": True, "interval_s": 60, "transport": "auto"})
        self.assertEqual(report["ble"], {"ble_state": "advertising", "ble_adv_mode": "directed",
                                         "ble_connect_count": 3, "ble_last_connected_ms": 42000,
                                         "ble_last_disconnect_reason": 0x13,
                                         "last_disconnect_reason_name":
                                             "remote user terminated (host disconnected)"})
        st = report["checks"]["status"]
        for key in ("usb_enabled", "ble_adv_mode", "ble_connect_count", "ble_last_connected_ms",
                    "ble_last_disconnect_reason", "keepawake_enabled", "keepawake_interval_s",
                    "keepawake_transport", "keepawake_nudges"):
            self.assertIn(key, st)
        text = "\n".join(report["diagnostics"])
        self.assertIn("advertising (directed)", text)
        self.assertIn("0x13: remote user terminated", text)
        self.assertIn("keep-awake is on", text)
        self.assert_clean(report)

    def test_usb_detached_guidance(self) -> None:
        status = dict(self.M6_STATUS, usb_enabled=False, usb_mounted=False, ble_connected=True,
                      ble_adv_mode="off", ble_state="ready", ble_last_disconnect_reason=0,
                      keepawake_enabled=False)
        call, _ = self.fake_call({"ok": True, "usb_mounted": False}, status)
        report = hidctl.run_doctor(self.dongle(), call)
        self.assertEqual(report["transports"], ["ble"])
        self.assertFalse(report["usb_enabled"])
        self.assertTrue(any("hid usb on" in n for n in report["diagnostics"]))
        self.assertFalse(any("reason" in n for n in report["diagnostics"]))

    def test_old_firmware_and_idle_ble(self) -> None:
        call, _ = self.fake_call({"ok": True, "usb_mounted": True},
                                 dict(self.STATUS, version="0.4.0", ble_enabled=True, ble_connected=False,
                                      ble_state="idle", ble_slot=0))
        report = hidctl.run_doctor(self.dongle(), call)
        self.assertIsNone(report["keepawake"])
        self.assertIsNone(report["ble"])
        self.assertIsNone(report["usb_enabled"])
        self.assertTrue(any("predates 0.5.0" in n for n in report["diagnostics"]))

    def test_unreachable_has_no_diagnostics(self) -> None:
        call, _ = self.fake_call(None, self.M6_STATUS)
        self.assertEqual(hidctl.run_doctor(self.dongle(), call)["diagnostics"], [])

    def test_diagnostic_helper(self) -> None:
        notes = hidctl.doctor_diagnostics({"version": "0.5.0", "usb_mounted": False, "usb_enabled": True,
                                           "usb_suspended": True, "ble_enabled": True, "ble_pairing": True,
                                           "ble_slot": 4, "ble_connected": False, "ble_connect_count": 0,
                                           "ble_last_disconnect_reason": 0x3D})
        text = "\n".join(notes)
        self.assertIn("USB is not mounted", text)
        self.assertIn("suspended", text)
        self.assertIn("slot 4 is in pairing mode", text)
        self.assertIn("MIC failure", text)
        self.assertIn("no verified BLE connection since boot", text)

    def test_doctor_exposes_led_mode_and_state(self) -> None:
        status = dict(self.M6_STATUS, version="0.8.0", led_mode="off", led_on=False)
        call, _ = self.fake_call({"ok": True, "usb_mounted": True}, status)
        report = hidctl.run_doctor(self.dongle(), call)
        self.assertEqual(report["led_mode"], "off")
        self.assertIs(report["led_on"], False)
        self.assertEqual(report["checks"]["status"]["led_mode"], "off")
        self.assertIs(report["checks"]["status"]["led_on"], False)
        # Pre-0.8.0 firmware omits led_mode/led_on cleanly.
        old_call, _ = self.fake_call({"ok": True, "usb_mounted": True}, self.M6_STATUS)
        old_report = hidctl.run_doctor(self.dongle(), old_call)
        self.assertIsNone(old_report["led_mode"])
        self.assertIsNone(old_report["led_on"])

    def test_ble_profile_cli_and_cccd_doctor_diagnostic(self) -> None:
        parser = hidctl.build_parser()
        call = mock.Mock(return_value={"ok": True})
        hidctl.dispatch(parser.parse_args(["ble", "pair", "5", "--name", "pixel9", "--profile", "full"]), call)
        call.assert_called_with("POST", "/ble/pair", {"slot": 5, "timeout_s": 60, "name": "pixel9", "profile": "full"})
        hidctl.dispatch(parser.parse_args(["ble", "pair", "3", "--name", "chromebook", "--profile", "desktop"]), call)
        call.assert_called_with("POST", "/ble/pair", {"slot": 3, "timeout_s": 60, "name": "chromebook", "profile": "desktop"})
        hidctl.dispatch(parser.parse_args(["ble", "pair", "1", "--name", "iphone"]), call)
        call.assert_called_with("POST", "/ble/pair", {"slot": 1, "timeout_s": 60, "name": "iphone"})
        hidctl.dispatch(parser.parse_args(["ble", "profile", "pixel9", "full"]), call)
        call.assert_called_with("POST", "/ble/profile", {"name": "pixel9", "profile": "full"})
        hidctl.dispatch(parser.parse_args(["ble", "profile", "chromebook", "desktop"]), call)
        call.assert_called_with("POST", "/ble/profile", {"name": "chromebook", "profile": "desktop"})
        hidctl.dispatch(parser.parse_args(["ble", "profile", "1", "standard"]), call)
        call.assert_called_with("POST", "/ble/profile", {"slot": 1, "profile": "standard"})
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["ble", "profile", "1", "turbo"])

        # Cached-CCCD reconnects (ble_cccd_mask=0, ble_last_send_status=0) must not false-alarm;
        # nonzero ble_last_send_status surfaces a diagnostic note.
        notes_ok = hidctl.doctor_diagnostics({
            "version": "0.9.0", "ble_enabled": True, "ble_connected": True,
            "ble_cccd_mask": 0, "ble_last_send_status": 0, "ble_profile": "full",
        })
        self.assertEqual(notes_ok, [])
        notes_err = hidctl.doctor_diagnostics({
            "version": "0.9.0", "ble_enabled": True, "ble_connected": True,
            "ble_cccd_mask": 0, "ble_last_send_status": 0x05, "ble_profile": "full",
        })
        self.assertTrue(any("0x05" in n for n in notes_err), notes_err)


class M7CommandTests(unittest.TestCase):
    """touch and gamepad payloads (Pico Hands v0.6.0)."""

    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("USB_HID_TRANSPORT", None)

    def run_cmd(self, *argv: str) -> list[tuple]:
        calls = []
        args = hidctl.build_parser().parse_args(list(argv))
        hidctl.dispatch(args, lambda m, p, b: calls.append((m, p, b)) or {"ok": True})
        return calls

    def test_touch_payloads(self) -> None:
        cases = [
            (("touch", "tap", "100", "32767"), "/touch/tap", {"x": 100, "y": 32767}),
            (("touch", "tap", "0.5", "0.25", "--norm", "--hold-ms", "80"), "/touch/tap",
             {"x": 16384, "y": 8192, "hold_ms": 80}),
            (("touch", "down", "1", "0", "--norm"), "/touch/down", {"x": 32767, "y": 0}),
            (("touch", "move", "12.0", "34"), "/touch/move", {"x": 12, "y": 34}),
            (("touch", "up"), "/touch/up", {}),
            (("touch", "up", "5", "6", "--transport", "ble"), "/touch/up", {"x": 5, "y": 6, "transport": "ble"}),
            (("touch", "swipe", "0", "0.5", "1", "0.5", "--norm", "--duration-ms", "400", "--steps", "20"),
             "/touch/swipe", {"x1": 0, "y1": 16384, "x2": 32767, "y2": 16384, "duration_ms": 400, "steps": 20}),
            (("--transport", "usb", "touch", "swipe", "1", "2", "3", "4"), "/touch/swipe",
             {"x1": 1, "y1": 2, "x2": 3, "y2": 4, "transport": "usb"}),
        ]
        for argv, path, body in cases:
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cmd(*argv), [("POST", path, body)])

    def test_touch_rejections(self) -> None:
        cases = [
            (("touch", "tap", "1.5", "2"), "must be an integer 0..32767"),
            (("touch", "tap", "32768", "2"), "must be an integer 0..32767"),
            (("touch", "tap", "-1", "2"), "must be an integer"),
            (("touch", "tap", "1.5", "0.5", "--norm"), "0..1 with norm"),
            (("touch", "tap", "1", "2", "--hold-ms", "0"), "hold_ms"),
            (("touch", "tap", "1", "2", "--hold-ms", "5001"), "hold_ms"),
            (("touch", "up", "5"), "touch up takes X Y or no coordinates"),
            (("touch", "swipe", "0", "0", "1", "1", "--steps", "1"), "steps"),
            (("touch", "swipe", "0", "0", "1", "1", "--steps", "41"), "steps"),
            (("touch", "swipe", "0", "0", "1", "1", "--duration-ms", "19"), "duration_ms"),
            (("touch", "swipe", "0", "0", "1", "1", "--duration-ms", "5001"), "duration_ms"),
        ]
        for argv, msg in cases:
            with self.subTest(argv=argv), self.assertRaisesRegex(ValueError, msg):
                self.run_cmd(*argv)

    def test_gamepad_payloads(self) -> None:
        cases = [
            (("gamepad", "press", "a"), "/gamepad/press", {"buttons": 0x0001}),
            (("gamepad", "press", "a", "b", "--hold-ms", "250"), "/gamepad/press", {"buttons": 0x0003, "hold_ms": 250}),
            (("gamepad", "press", "dpad_up"), "/gamepad/press", {"buttons": 0, "hat": 0}),
            (("gamepad", "press", "dpad_down+dpad_right", "start"), "/gamepad/press", {"buttons": 0x0800, "hat": 3}),
            (("gamepad", "press", "btn16", "home", "--transport", "ble"), "/gamepad/press",
             {"buttons": 0x9000, "transport": "ble"}),
            (("gamepad", "state", "--buttons", "a+lb", "--hat", "left", "--lx", "-127", "--ry", "50"),
             "/gamepad/state", {"buttons": 0x0041, "hat": 6, "lx": -127, "ry": 50}),
            (("gamepad", "state", "--buttons", "0x8001", "--hat", "8"), "/gamepad/state", {"buttons": 0x8001, "hat": 8}),
            (("gamepad", "state", "--hat", "center"), "/gamepad/state", {"hat": 8}),
            (("gamepad", "state",), "/gamepad/state", {}),
            (("gamepad", "release",), "/gamepad/release", {}),
        ]
        for argv, path, body in cases:
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cmd(*argv), [("POST", path, body)])

    def test_gamepad_rejections(self) -> None:
        cases = [
            (("gamepad", "press", "turbo"), "unknown gamepad button 'turbo'"),
            (("gamepad", "press", "3"), "ambiguous button"),
            (("gamepad", "press", "dpad_up", "dpad_down"), "opposite d-pad"),
            (("gamepad", "press", "a", "--hold-ms", "0"), "hold_ms"),
            (("gamepad", "state", "--hat", "9"), "hat must be 0..8"),
            (("gamepad", "state", "--hat", "sideways"), "unknown hat"),
            (("gamepad", "state", "--lx", "128"), "lx"),
            (("gamepad", "state", "--ry", "-128"), "ry"),
            (("gamepad", "state", "--buttons", "0x10000"), "unknown gamepad button|0..65535"),
            (("gamepad", "state", "--buttons", "dpad_up", "--hat", "down"), "dpad_\\* buttons or hat, not both"),
        ]
        for argv, msg in cases:
            with self.subTest(argv=argv), self.assertRaisesRegex(ValueError, msg):
                self.run_cmd(*argv)

    def test_button_numbers_follow_evdev_order(self) -> None:
        # HID Button n maps to BTN_GAMEPAD + n - 1 on Linux/Android/ChromeOS.
        order = ["a", "b", "c", "x", "y", "z", "lb", "rb", "lt", "rt", "select", "start", "home", "l3", "r3"]
        self.assertEqual([hidctl.GAMEPAD_BUTTON_NUMBERS[n] for n in order], list(range(1, 16)))
        for alias, name in (("l1", "lb"), ("r1", "rb"), ("l2", "lt"), ("r2", "rt"), ("back", "select"),
                            ("menu", "start"), ("guide", "home")):
            self.assertEqual(hidctl.GAMEPAD_BUTTON_NUMBERS[alias], hidctl.GAMEPAD_BUTTON_NUMBERS[name])
        self.assertEqual([hidctl.parse_hat(n) for n in ("up", "up_right", "right", "down_right", "down",
                                                         "down_left", "left", "up_left", "center")],
                         list(range(9)))
        self.assertEqual(hidctl.parse_gamepad_buttons(["dpad_up", "dpad_left"]), (0, 7))
        self.assertEqual(hidctl.parse_gamepad_buttons("A, Start"), (0x0801, None))

    def test_batch_normalization(self) -> None:
        body = hidctl.normalize_batch([
            {"op": "touch_tap", "x": 0.5, "y": 1, "norm": True, "hold_ms": 5},
            {"op": "touch_down", "x": 10, "y": 20.0},
            {"op": "touch_move", "x": 11, "y": 21},
            {"op": "touch_up"},
            {"op": "touch_swipe", "x1": 0, "y1": 0, "x2": 1, "y2": 1, "norm": True, "steps": 2},
            {"op": "gamepad_state", "buttons": "lb+dpad_down", "lx": 1},
            {"op": "gamepad_press", "hat": "up", "transport": "ble"},
            {"op": "gamepad_press", "buttons": 4},
            {"op": "gamepad_release"},
        ])
        self.assertEqual(body["steps"], [
            {"op": "touch_tap", "x": 16384, "y": 32767, "hold_ms": 5},
            {"op": "touch_down", "x": 10, "y": 20},
            {"op": "touch_move", "x": 11, "y": 21},
            {"op": "touch_up"},
            {"op": "touch_swipe", "x1": 0, "y1": 0, "x2": 32767, "y2": 32767, "steps": 2},
            {"op": "gamepad_state", "buttons": 0x0040, "hat": 4, "lx": 1},
            {"op": "gamepad_press", "hat": 0, "transport": "ble"},
            {"op": "gamepad_press", "buttons": 4},
            {"op": "gamepad_release"},
        ])

    def test_batch_rejections(self) -> None:
        cases = [
            ({"op": "touch_tap", "x": 1}, "steps\\[0\\]: touch_tap needs x and y"),
            ({"op": "touch_swipe", "x1": 1, "y1": 1, "x2": 1}, "touch_swipe needs x1 and y1 and x2 and y2"),
            ({"op": "touch_down", "x": 1, "y": 1, "hold_ms": 5}, "unknown field\\(s\\) for touch_down: hold_ms"),
            ({"op": "touch_move", "x": 2, "y": 1, "norm": True}, "0..1 with norm"),
            ({"op": "touch_move", "x": 1, "y": 1, "norm": "yes"}, "norm must be true or false"),
            ({"op": "touch_tap", "x": 1, "y": 1, "hold_ms": 5001}, "hold_ms"),
            ({"op": "touch_swipe", "x1": 0, "y1": 0, "x2": 1, "y2": 1, "steps": 41}, "steps"),
            ({"op": "gamepad_press"}, "gamepad_press needs buttons or a hat direction"),
            ({"op": "gamepad_press", "hat": "center"}, "needs buttons or a hat direction"),
            ({"op": "gamepad_state", "lx": 1.5}, "lx"),
            ({"op": "gamepad_state", "buttons": True}, "buttons"),
            ({"op": "gamepad_release", "buttons": 1}, "unknown field"),
        ]
        for step, msg in cases:
            with self.subTest(step=step), self.assertRaisesRegex(ValueError, msg):
                hidctl.normalize_batch([step])

    def test_batch_dry_run_cli(self) -> None:
        out = io.StringIO()
        steps = json.dumps([{"op": "touch_swipe", "x1": 0, "y1": 0, "x2": 1, "y2": 1, "norm": True},
                            {"op": "gamepad_press", "buttons": "a"}])
        with contextlib.redirect_stdout(out):
            rc = hidctl.main(["batch", "--dry-run", "--json", steps])
        self.assertEqual(rc, 0)
        body = json.loads(out.getvalue())["request"]["body"]
        self.assertEqual(body["steps"][0], {"op": "touch_swipe", "x1": 0, "y1": 0, "x2": 32767, "y2": 32767})
        self.assertEqual(body["steps"][1], {"op": "gamepad_press", "buttons": 1})

    def test_limits_match_firmware(self) -> None:
        import re
        firmware = SCRIPTS.parent / "firmware"
        src = (firmware / "main.c").read_text(encoding="utf-8")
        consts = {k: int(v) for k, v in re.findall(r"#define ((?:TOUCH|GAMEPAD|HOLD|SWIPE)_\w+)\s+(\d+)\n", src)}
        for name in ("TOUCH_HOLD_DEFAULT_MS", "GAMEPAD_HOLD_DEFAULT_MS", "HOLD_MAX_MS", "SWIPE_DURATION_DEFAULT_MS",
                     "SWIPE_DURATION_MIN_MS", "SWIPE_DURATION_MAX_MS", "SWIPE_STEPS_DEFAULT", "SWIPE_STEPS_MIN",
                     "SWIPE_STEPS_MAX"):
            self.assertEqual(consts[name], getattr(hidctl, name), name)
        header = (firmware / "hid_report_desc.h").read_text(encoding="utf-8")
        self.assertEqual(int(re.search(r"#define PH_TOUCH_COORD_MAX\s+(\d+)", header).group(1)), hidctl.ABS_MAX)
        self.assertEqual(int(re.search(r"#define PH_GAMEPAD_AXIS_MAX\s+(\d+)", header).group(1)),
                         hidctl.GAMEPAD_AXIS_MAX)
        self.assertEqual(int(re.search(r"#define PH_GAMEPAD_HAT_CENTER\s+(\d+)", header).group(1)),
                         hidctl.GAMEPAD_HAT_CENTER)
        for op in ("touch_tap", "touch_down", "touch_move", "touch_up", "touch_swipe", "gamepad_state",
                   "gamepad_press", "gamepad_release"):
            self.assertIn(f'"{op}"', src)
            self.assertIn(op, hidctl.BATCH_OPS)

    def test_doctor_m7_notes(self) -> None:
        notes = "\n".join(hidctl.doctor_diagnostics({"version": "0.5.0", "usb_mounted": True}))
        self.assertIn("predates 0.6.0: touch and gamepad need a reflash", notes)
        self.assertNotIn("predates 0.5.0", notes)
        notes = "\n".join(hidctl.doctor_diagnostics({"version": "0.6.0", "usb_mounted": True,
                                                      "touch_down": True, "gamepad_active": True}))
        self.assertNotIn("predates", notes)
        self.assertIn("touch contact is held down", notes)
        self.assertIn("hid gamepad release", notes)
        self.assertIn("touch_down", hidctl.STATUS_FIELDS)
        self.assertIn("gamepad_active", hidctl.STATUS_FIELDS)


class BrandingTests(unittest.TestCase):
    def test_help_mentions_pico_hands_and_new_commands(self) -> None:
        text = hidctl.build_parser().format_help()
        self.assertIn("Pico Hands", text)
        for cmd in ("usb", "batch", "keepawake", "touch", "gamepad"):
            self.assertIn(cmd, text)

    def test_ble_profile_re_pair_note_goes_to_stderr(self) -> None:
        calls = []

        def fake_call(method, path, payload=None):
            calls.append((method, path, payload))
            return {"ok": True, "slot": 5, "name": "pixel9", "paired": True,
                    "profile": "full", "updated": True, "re_pair_required": True}

        args = hidctl.build_parser().parse_args(["ble", "profile", "pixel9", "full"])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            resp = hidctl.dispatch_ble(args, fake_call)
        self.assertEqual(calls, [("POST", "/ble/profile", {"name": "pixel9", "profile": "full"})])
        self.assertTrue(resp["re_pair_required"])
        self.assertIn("cache the HID Report Map", err.getvalue())

    def test_doctor_ble_send_status_and_cccd_reconnect_no_false_alarm(self) -> None:
        # Bonded Android reconnects reuse cached TLV CCCDs (ble_cccd_mask=0) cleanly.
        notes_ok = hidctl.doctor_diagnostics({
            "version": "0.9.0", "ble_enabled": True, "ble_connected": True,
            "ble_connect_count": 1, "ble_cccd_mask": 0, "ble_last_send_status": 0,
        })
        self.assertEqual(notes_ok, [])
        notes_err = "\n".join(hidctl.doctor_diagnostics({
            "version": "0.9.0", "ble_enabled": True, "ble_connected": True,
            "ble_connect_count": 1, "ble_cccd_mask": 0, "ble_last_send_status": 0x16,
        }))
        self.assertIn("0x16", notes_err)
