"""Unit tests for providers/usb-hid/scripts/hidctl.py (no network, no real secrets)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import socket
import stat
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
            "menu_left": 0x0044, "menu_right": 0x0045,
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
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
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
            for key in ("USB_HID_REGISTRY", "USB_HID_DONGLE", "USB_HID_SECRETS_FILE", "USB_HID_VIA"):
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
