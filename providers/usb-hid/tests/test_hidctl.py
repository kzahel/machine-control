"""Unit tests for providers/usb-hid/scripts/hidctl.py (no network, no real secrets)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import hidctl  # noqa: E402

FAKE_TOKEN = "tok-" + "f" * 60
FAKE_WIFI_PASSWORD = "wifi-pass-do-not-print-0123"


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


if __name__ == "__main__":
    unittest.main()
