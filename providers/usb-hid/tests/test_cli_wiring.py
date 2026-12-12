"""Tests for `bin/machine-control hid ...` wiring to hidctl.

Every test uses a temporary registry and secrets file, a temporary HOME, and a
loopback HTTP server; nothing reaches real hardware, the LAN, or ~/.secrets.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[3]
MACHINE_CONTROL = REPO / "bin" / "machine-control"
sys.path.insert(0, str(REPO / "client"))

import machine_control  # noqa: E402

FAKE_TOKEN_A = "tok-a-" + "a" * 40
FAKE_TOKEN_B = "tok-b-" + "b" * 40


class StatusServer:
    """Loopback server that records the Authorization header of each request."""

    def __init__(self) -> None:
        self.auth: list[str | None] = []
        self.posts: list[tuple[str, dict]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                outer.posts.append((self.path, json.loads(self.rfile.read(length) or b"{}")))
                self.do_GET()

            def do_GET(self):
                outer.auth.append(self.headers.get("Authorization"))
                body = json.dumps({"ok": True, "path": self.path}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class CliWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.server = StatusServer()
        self.addCleanup(self.server.close)
        self.registry = self.tmp / "registry.json"
        entries = [{"id": "winvm", "machine_control": {"platform": "windows", "alias": "winvm"}}]
        for name, token in (("dongle-a", FAKE_TOKEN_A), ("dongle-b", FAKE_TOKEN_B)):
            secrets = self.tmp / f"{name}.json"
            secrets.write_text(json.dumps({"token": token, "port": self.server.port}), encoding="utf-8")
            secrets.chmod(0o600)
            entries.append({
                "id": name,
                "machine_control": {
                    "alias": name,
                    "platform": "usb-hid",
                    "environment": {"USB_HID_DONGLE": name, "USB_HID_SECRETS_FILE": str(secrets)},
                },
                "hardware": {"board": "pico2_w", "mdns_host": "127.0.0.1"},
            })
        self.registry.write_text(json.dumps({"schema_version": 1, "testbeds": entries}), encoding="utf-8")
        home = self.tmp / "home"
        home.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("USB_HID_", "MACHINE_CONTROL_"))}
        self.env.update({"HOME": str(home), "USERPROFILE": str(home), "PYTHONDONTWRITEBYTECODE": "1"})

    def run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(MACHINE_CONTROL), *args], env=self.env,
                              capture_output=True, text=True, timeout=30)

    def test_top_level_help_lists_hid(self) -> None:
        res = self.run_cli("--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("hid [HIDCTL OPTIONS] COMMAND", res.stdout)

    def test_hid_help_is_offline_and_needs_no_target(self) -> None:
        res = self.run_cli("hid", "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("usage: machine-control hid", res.stdout)
        self.assertIn("--transport", res.stdout)
        self.assertEqual(res.stderr, "")
        self.assertEqual(self.server.auth, [])

    def test_hid_usage_error_keeps_exit_code(self) -> None:
        res = self.run_cli("hid", "no-such-command")
        self.assertEqual(res.returncode, 2)
        self.assertIn("invalid choice", res.stderr)

    def test_hid_list_uses_global_registry_without_secrets(self) -> None:
        res = self.run_cli("--registry", str(self.registry), "hid", "list")
        self.assertEqual(res.returncode, 0, res.stderr)
        dongles = json.loads(res.stdout)
        self.assertEqual([d["id"] for d in dongles], ["dongle-a", "dongle-b"])
        self.assertNotIn(FAKE_TOKEN_A, res.stdout + res.stderr)
        self.assertNotIn(FAKE_TOKEN_B, res.stdout + res.stderr)
        self.assertEqual(self.server.auth, [])

    def test_target_selects_dongle(self) -> None:
        res = self.run_cli("--registry", str(self.registry), "--target", "dongle-b", "hid", "status")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["path"], "/status")
        self.assertEqual(self.server.auth, [f"Bearer {FAKE_TOKEN_B}"])
        self.assertNotIn(FAKE_TOKEN_B, res.stdout + res.stderr)

    def test_explicit_dongle_wins_over_target(self) -> None:
        res = self.run_cli("--registry", str(self.registry), "--target", "dongle-b",
                           "hid", "--dongle", "dongle-a", "status")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.server.auth, [f"Bearer {FAKE_TOKEN_A}"])

    def test_unknown_target_fails_before_any_request(self) -> None:
        res = self.run_cli("--registry", str(self.registry), "--target", "missing", "hid", "status")
        self.assertEqual(res.returncode, 1)
        self.assertIn("'missing' not found", res.stderr)
        self.assertEqual(self.server.auth, [])

    def test_hid_help_lists_pico_hands_m6_commands(self) -> None:
        res = self.run_cli("hid", "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Pico Hands", res.stdout)
        for cmd in ("usb", "led", "batch", "keepawake", "touch", "gamepad"):
            self.assertIn(cmd, res.stdout)
        res = self.run_cli("hid", "touch", "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        for sub in ("tap", "down", "move", "up", "swipe"):
            self.assertIn(sub, res.stdout)
        res = self.run_cli("hid", "gamepad", "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        for sub in ("press", "state", "release"):
            self.assertIn(sub, res.stdout)

    def test_touch_and_gamepad_forwarded(self) -> None:
        base = ("--registry", str(self.registry), "--target", "dongle-a", "hid")
        for argv in (("touch", "tap", "0.5", "0.5", "--norm"),
                     ("touch", "swipe", "100", "200", "1100", "50", "--steps", "4", "--duration-ms", "100"),
                     ("touch", "up"),
                     ("gamepad", "press", "a", "dpad_left", "--transport", "ble"),
                     ("gamepad", "state", "--lx", "-127", "--hat", "up"),
                     ("gamepad", "release")):
            res = self.run_cli(*base, *argv)
            self.assertEqual(res.returncode, 0, (argv, res.stderr))
        self.assertEqual(self.server.posts, [
            ("/touch/tap", {"x": 16384, "y": 16384}),
            ("/touch/swipe", {"x1": 100, "y1": 200, "x2": 1100, "y2": 50, "duration_ms": 100, "steps": 4}),
            ("/touch/up", {}),
            ("/gamepad/press", {"buttons": 1, "hat": 6, "transport": "ble"}),
            ("/gamepad/state", {"hat": 0, "lx": -127}),
            ("/gamepad/release", {}),
        ])
        self.assertEqual(self.server.auth, [f"Bearer {FAKE_TOKEN_A}"] * 6)

    def test_invalid_touch_and_gamepad_send_nothing(self) -> None:
        base = ("--registry", str(self.registry), "--target", "dongle-a", "hid")
        res = self.run_cli(*base, "touch", "tap", "40000", "1")
        self.assertEqual(res.returncode, 1)
        self.assertIn("must be an integer 0..32767", res.stderr)
        res = self.run_cli(*base, "gamepad", "press", "turbo")
        self.assertEqual(res.returncode, 1)
        self.assertIn("unknown gamepad button", res.stderr)
        self.assertEqual(self.server.auth, [])

    def test_usb_keepawake_and_batch_forwarded(self) -> None:
        base = ("--registry", str(self.registry), "--target", "dongle-a", "hid")
        res = self.run_cli(*base, "usb", "off")
        self.assertEqual(res.returncode, 0, res.stderr)
        res = self.run_cli(*base, "keepawake", "on", "--interval-s", "120", "--transport", "ble")
        self.assertEqual(res.returncode, 0, res.stderr)
        res = self.run_cli(*base, "batch", "--json", '[{"op": "key", "key": "enter"}, {"op": "wait", "ms": 50}]')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.server.posts, [
            ("/usb/enable", {"enabled": False}),
            ("/keepawake", {"enabled": True, "interval_s": 120, "transport": "ble"}),
            ("/batch", {"steps": [{"op": "key", "modifiers": 0, "keys": [0x28]}, {"op": "wait", "ms": 50}]}),
        ])
        self.assertEqual(self.server.auth, [f"Bearer {FAKE_TOKEN_A}"] * 3)
        self.assertNotIn(FAKE_TOKEN_A, res.stdout + res.stderr)

    def test_led_forwarded(self) -> None:
        base = ("--registry", str(self.registry), "--target", "dongle-a", "hid")
        res = self.run_cli(*base, "led")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["path"], "/led")
        for mode in ("off", "on", "auto"):
            res = self.run_cli(*base, "led", mode)
            self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.server.posts, [
            ("/led", {"mode": "off"}),
            ("/led", {"mode": "on"}),
            ("/led", {"mode": "auto"}),
        ])
        self.assertEqual(self.server.auth, [f"Bearer {FAKE_TOKEN_A}"] * 4)
        bad = self.run_cli(*base, "led", "blink")
        self.assertEqual(bad.returncode, 2)
        self.assertEqual(len(self.server.auth), 4)

    def test_ble_desktop_profile_forwarded(self) -> None:
        base = ("--registry", str(self.registry), "--target", "dongle-a", "hid")
        res = self.run_cli(*base, "ble", "pair", "3", "--name", "chromebook", "--profile", "desktop")
        self.assertEqual(res.returncode, 0, res.stderr)
        res = self.run_cli(*base, "ble", "profile", "chromebook", "desktop")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.server.posts, [
            ("/ble/pair", {"slot": 3, "timeout_s": 60, "name": "chromebook", "profile": "desktop"}),
            ("/ble/profile", {"name": "chromebook", "profile": "desktop"}),
        ])
        self.assertEqual(self.server.auth, [f"Bearer {FAKE_TOKEN_A}"] * 2)

    def test_batch_dry_run_and_invalid_batch_send_nothing(self) -> None:
        res = self.run_cli("hid", "batch", "--dry-run", "--json", '{"steps": [{"op": "consumer", "key": "mute"}]}')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["request"]["body"],
                         {"steps": [{"op": "consumer", "usage": 0xE2}]})
        res = self.run_cli("--registry", str(self.registry), "--target", "dongle-a", "hid",
                           "batch", "--json", '[{"op": "wait", "ms": 9999}]')
        self.assertEqual(res.returncode, 1)
        self.assertIn("wait ms must be an integer 0-5000", res.stderr)
        self.assertEqual(self.server.auth, [])

    def test_ambiguous_without_target(self) -> None:
        res = self.run_cli("--registry", str(self.registry), "hid", "status")
        self.assertEqual(res.returncode, 1)
        self.assertIn("multiple dongles registered", res.stderr)
        self.assertEqual(self.server.auth, [])


class HidArgumentTests(unittest.TestCase):
    @staticmethod
    def known(**values) -> argparse.Namespace:
        base = {"registry": None, "inventory_provider": None, "target": None,
                "workspace": None, "claim": None, "provision_run": None, "help": False}
        base.update(values)
        return argparse.Namespace(**base)

    def test_no_globals_passes_arguments_through(self) -> None:
        self.assertEqual(machine_control.hid_arguments(self.known(), ["list"]), ["list"])

    def test_target_and_registry_are_prefixed(self) -> None:
        args = machine_control.hid_arguments(
            self.known(target="d1", registry="/tmp/reg.json"), ["key", "enter"])
        self.assertEqual(
            args, ["--dongle", "d1", "--registry", str(Path("/tmp/reg.json")), "key", "enter"])

    def test_explicit_hidctl_options_are_kept(self) -> None:
        args = machine_control.hid_arguments(
            self.known(target="d1", registry="/tmp/reg.json"),
            ["--dongle=d2", "--registry", "/x.json", "status"])
        self.assertEqual(args, ["--dongle=d2", "--registry", "/x.json", "status"])

    def test_inventory_provider_is_not_forwarded(self) -> None:
        args = machine_control.hid_arguments(self.known(inventory_provider="/p"), ["list"])
        self.assertEqual(args, ["list"])

    def test_main_forwards_to_hidctl_main(self) -> None:
        seen: list[list[str]] = []

        def fake_main(argv):
            seen.append(list(argv))
            print("forwarded")
            return 7

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MACHINE_CONTROL_SCOPE_FILE", None)
            module = sys.modules.get("machine_control_hidctl")
            if module is None:
                with contextlib.redirect_stdout(io.StringIO()):
                    machine_control.run_hid(self.known(), ["--help"])
                module = sys.modules["machine_control_hidctl"]
            out = io.StringIO()
            with mock.patch.object(module, "main", fake_main), contextlib.redirect_stdout(out):
                code = machine_control.main(["--target", "d9", "hid", "health"])
        self.assertEqual(code, 7)
        self.assertEqual(seen, [["--dongle", "d9", "health"]])
        self.assertEqual(out.getvalue(), "forwarded\n")

    def test_ota_subcommands_and_flags_reach_hidctl(self) -> None:
        for tail in (["ota", "status"], ["ota", "abort"],
                     ["ota", "flash", "update.uf2", "--chunk-bytes", "1024", "--wait", "--timeout-s", "45", "--dry-run"]):
            with self.subTest(tail=tail):
                argv = machine_control.hid_arguments(self.known(target="dongle"), tail)
                self.assertEqual(argv, ["--dongle", "dongle", *tail])
                with contextlib.redirect_stdout(io.StringIO()):
                    machine_control.run_hid(self.known(), ["--help"])
                module = sys.modules["machine_control_hidctl"]
                parsed = module.build_parser().parse_args(argv)
                self.assertEqual((parsed.dongle, parsed.cmd, parsed.ota_cmd), ("dongle", "ota", tail[1]))
                if parsed.ota_cmd == "flash":
                    self.assertEqual((parsed.chunk_bytes, parsed.wait, parsed.timeout_s, parsed.dry_run),
                                     (1024, True, 45, True))


if __name__ == "__main__":
    unittest.main()
