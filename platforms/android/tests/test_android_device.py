from __future__ import annotations

import json
import os
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import android_device
from providers.adb import RemoteHost


def setUpModule() -> None:
    patch = mock.patch.dict(os.environ, {"MC_ADB_NO_FLEET": "1"})
    patch.start()
    unittest.addModuleCleanup(patch.stop)


class SelectionClient(android_device.AndroidClient):
    def __init__(
        self,
        devices: list[android_device.AdbDevice],
        requested: str | None = None,
    ) -> None:
        self.adb = "adb"
        self.requested_serial = requested
        self.server_socket = None
        self.remote_host_id = None
        self.explicit_server_socket = False
        self.local_protocol_version = 41
        self.tcp_endpoints = ()
        self._devices = devices

    def devices(self, *, timeout=None) -> list[android_device.AdbDevice]:
        return self._devices

    def mdns_services(self):
        return []

    def handheld_like(self, device: android_device.AdbDevice) -> bool:
        return device.attributes.get("class") == "handheld"


class FakeUnlockClient:
    server_socket = None
    adb_transport = "usb"

    def select_handheld(self, *, allow_connect: bool = True) -> str:
        return "PRIVATE-SERIAL"

    def shell(self, *_args, **_kwargs) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(["adb"], 0, "", "")


def config(root: Path) -> android_device.Config:
    return android_device.Config(
        serial="PRIVATE-SERIAL",
        adb_path="adb",
        state_dir=root / "state",
        sdk_root=root / "sdk",
    )


def locked_status(*, wipe: int | None = 0, credential: str = "pin") -> dict:
    return {
        "currentUserId": 0,
        "bootCompleted": True,
        "bootGeneration": "android-generation",
        "wakeState": "awake",
        "userState": "RUNNING_UNLOCKED",
        "userUnlocked": True,
        "apiLevel": "35",
        "battery": {},
        "interaction": "protected",
        "keyguard": {
            "showing": True,
            "deviceLocked": True,
            "secure": credential != "none",
            "credentialKind": credential,
        },
        "maximumFailedPasswordsForWipe": wipe,
    }


def unlocked_status() -> dict:
    value = locked_status()
    value["interaction"] = "unlocked"
    value["keyguard"] = {
        "showing": False,
        "deviceLocked": False,
        "secure": True,
        "credentialKind": "pin",
    }
    return value


class DoctorTests(unittest.TestCase):
    def test_unavailable_device_returns_common_doctor_json(self) -> None:
        for devices in ([], [android_device.AdbDevice("PRIVATE-SERIAL", "unauthorized", {})]):
            with self.subTest(devices=devices):
                client = SelectionClient(devices, "PRIVATE-SERIAL")
                output = StringIO()
                with (
                    mock.patch.object(android_device, "load_config", return_value=config(Path("."))),
                    mock.patch.object(android_device, "AndroidClient", return_value=client),
                    mock.patch.object(android_device, "device_status") as status,
                    redirect_stdout(output),
                ):
                    self.assertEqual(android_device.main(["doctor", "--json"]), 1)
                status.assert_not_called()
                document = json.loads(output.getvalue())
                self.assertEqual(document["schema"], "machine-control-doctor/v0")
                self.assertFalse(document["ready"])
                self.assertEqual(document["states"]["connection"], "unavailable")
                self.assertEqual(document["checks"][0]["id"], "adb_target")
                self.assertEqual(document["checks"][0]["status"], "fail")
                self.assertNotIn("generation", document["extensions"])
                self.assertIsNone(document["extensions"]["adb_transport"])
                if devices:
                    self.assertIn("unauthorized", document["checks"][0]["summary"])
                self.assertNotIn("PRIVATE-SERIAL", output.getvalue())

    def test_doctor_and_status_report_remote_route(self) -> None:
        host = RemoteHost("fixture", "tcp:fixture.invalid:5037")
        phone = android_device.AdbDevice("PHONE", "device", {"class": "handheld"})
        device_config = config(Path("."))
        status = unlocked_status()

        for command in ("doctor", "status"):
            for json_output in (False, True):
                with self.subTest(command=command, json_output=json_output):
                    client = SelectionClient([])
                    output = StringIO()
                    with (
                        mock.patch.object(android_device, "load_config", return_value=device_config),
                        mock.patch.object(android_device, "AndroidClient", return_value=client),
                        mock.patch.object(android_device, "device_status", return_value=status),
                        mock.patch.object(client, "discover_remote_devices", return_value=[(host, phone)]),
                        redirect_stdout(output),
                    ):
                        argv = [command, "--json"] if json_output else [command]
                        self.assertEqual(android_device.main(argv), 0)
                    if json_output:
                        document = json.loads(output.getvalue())
                        payload = document["extensions"] if command == "doctor" else document
                        self.assertEqual(payload["adb_server"], "fleet")
                        self.assertEqual(payload["adb_transport"], "usb")
                    else:
                        self.assertIn("ADB server: fleet", output.getvalue())
                    self.assertNotIn(host.id, output.getvalue())
                    self.assertNotIn(host.socket, output.getvalue())

    def test_status_probe_and_doctor_can_connect_and_report_neutral_transport(self) -> None:
        hardware_serial = "FIXTURE123"
        endpoint = "192.0.2.31:5555"
        with tempfile.TemporaryDirectory() as directory:
            for command, flags in (
                ("status", ["--json"]),
                ("probe", ["--json"]),
                ("doctor", ["--json"]),
                ("doctor", []),
            ):
                with self.subTest(command=command, flags=flags):
                    connected = False

                    def run(_client, argv, *, serial=None, **_kwargs):
                        nonlocal connected
                        text = ""
                        if argv == ["devices", "-l"]:
                            text = f"{endpoint} device\n" if connected else ""
                        elif argv == ["connect", endpoint]:
                            connected = True
                        elif argv == ["shell", "getprop", "ro.serialno"]:
                            self.assertEqual(serial, endpoint)
                            text = hardware_serial
                        elif argv == ["shell", "pm", "list", "features"]:
                            text = "feature:android.hardware.touchscreen"
                        return subprocess.CompletedProcess(argv, 0, text, "")

                    env = {
                        "ANDROID_TESTBED_SERIAL": hardware_serial,
                        "ANDROID_TESTBED_TCP_ENDPOINTS": endpoint,
                        "ANDROID_TESTBED_STATE_DIR": directory,
                        "MC_ADB_NO_FLEET": "1",
                    }
                    output = StringIO()
                    with (
                        mock.patch.dict(os.environ, env, clear=True),
                        mock.patch("providers.adb.client.find_adb", return_value="adb"),
                        mock.patch("providers.adb.client.tcp_endpoint_reachable", return_value=True),
                        mock.patch.object(android_device.AndroidClient, "run", autospec=True, side_effect=run),
                        mock.patch.object(android_device, "device_status", return_value=unlocked_status()),
                        redirect_stdout(output),
                    ):
                        self.assertEqual(android_device.main([command, *flags]), 0)
                    self.assertTrue(connected)
                    rendered = output.getvalue()
                    if flags:
                        document = json.loads(rendered)
                        payload = document["extensions"] if command == "doctor" else document
                        self.assertEqual(payload["adb_transport"], "tcp")
                    else:
                        self.assertIn("ADB transport: tcp", rendered)
                    self.assertNotIn(hardware_serial, rendered)
                    self.assertNotIn("192.0.2.31", rendered)


class ConfigTests(unittest.TestCase):
    @mock.patch("providers.adb.client.find_adb", return_value="adb")
    def test_tcp_endpoints_are_trimmed_and_passed_to_client(self, _find_adb) -> None:
        cfg = android_device.load_config({
            "ANDROID_TESTBED_SERIAL": "FIXTURE123",
            "ANDROID_SERIAL": "OTHER-FIXTURE",
            "ANDROID_TESTBED_TCP_ENDPOINTS": " , 192.0.2.31:5555, , [2001:db8::1]:5555, ",
        })
        self.assertEqual(cfg.serial, "FIXTURE123")
        self.assertEqual(cfg.tcp_endpoints, ("192.0.2.31:5555", "[2001:db8::1]:5555"))
        self.assertEqual(android_device.AndroidClient(cfg).tcp_endpoints, cfg.tcp_endpoints)
        self.assertEqual(android_device.load_config({"ANDROID_SERIAL": "FIXTURE"}).serial, "FIXTURE")
        self.assertEqual(android_device.load_config({}).tcp_endpoints, ())

    def test_rejects_invalid_tcp_endpoint_without_echoing_it(self) -> None:
        value = "fixture.invalid:70000"
        with self.assertRaisesRegex(android_device.TestbedError, "ANDROID_TESTBED_TCP_ENDPOINTS") as raised:
            android_device.load_config({"ANDROID_TESTBED_TCP_ENDPOINTS": value})
        self.assertNotIn(value, str(raised.exception))


class SelectionTests(unittest.TestCase):
    def test_selects_one_authorized_physical_handheld(self) -> None:
        client = SelectionClient(
            [
                android_device.AdbDevice(
                    "PHONE", "device", {"class": "handheld"}
                ),
                android_device.AdbDevice(
                    "QUEST", "device", {"class": "headset"}
                ),
            ]
        )
        self.assertEqual(client.select_handheld(), "PHONE")

    def test_refuses_ambiguous_handheld_selection(self) -> None:
        client = SelectionClient(
            [
                android_device.AdbDevice("ONE", "device", {"class": "handheld"}),
                android_device.AdbDevice("TWO", "device", {"class": "handheld"}),
            ]
        )
        with self.assertRaisesRegex(android_device.TestbedError, "multiple"):
            client.select_handheld()

    def test_explicit_quest_is_not_treated_as_handheld(self) -> None:
        client = SelectionClient(
            [android_device.AdbDevice("QUEST", "device", {"class": "headset"})],
            requested="QUEST",
        )
        with self.assertRaisesRegex(android_device.TestbedError, "not an eligible"):
            client.select_handheld()

    def test_pinned_serial_checks_remote_when_absent_locally(self) -> None:
        host = RemoteHost("fixture", "tcp:fixture.invalid:5037")
        device = android_device.AdbDevice("PHONE", "device", {"class": "handheld"})
        client = SelectionClient([], requested="PHONE")
        with (
            mock.patch("providers.adb.fleet.load_remote_hosts", return_value=[host]),
            mock.patch("providers.adb.fleet.find_remote_serial", return_value=(host, device)),
        ):
            self.assertEqual(client.select_handheld(), "PHONE")
        self.assertEqual(client.server_socket, host.socket)
        self.assertEqual(client.remote_host_id, host.id)

    def test_unpinned_checks_each_candidate_on_its_own_server(self) -> None:
        phone_host = RemoteHost("phone-host", "tcp:phone.invalid:5037")
        headset_host = RemoteHost("headset-host", "tcp:headset.invalid:5037")
        phone = android_device.AdbDevice("PHONE", "device", {})
        headset = android_device.AdbDevice("HEADSET", "device", {})
        off = android_device.AdbDevice("OFFLINE", "offline", {})
        with (
            mock.patch("providers.adb.client.find_adb", return_value="adb"),
            mock.patch.dict(os.environ, {"MC_ADB_NO_FLEET": "1"}, clear=True),
        ):
            client = android_device.AndroidClient(replace(config(Path(".")), serial=""))

        def shell_text(probe, serial, argv, *, check, timeout):
            self.assertEqual(timeout, 2)
            self.assertIn(serial, {"PHONE", "HEADSET"})
            host = phone_host if serial == "PHONE" else headset_host
            self.assertEqual(probe.server_socket, host.socket)
            if argv == ["pm", "list", "features"]:
                return ("feature:android.hardware.touchscreen" if serial == "PHONE"
                        else "feature:oculus.hardware.standalone_vr")
            return ""

        with (
            mock.patch.object(client, "devices", return_value=[]),
            mock.patch.object(client, "discover_remote_devices", return_value=[
                (headset_host, headset), (phone_host, phone), (phone_host, off),
            ]),
            mock.patch.object(android_device.AndroidClient, "shell_text", autospec=True, side_effect=shell_text),
        ):
            self.assertEqual(client.select_handheld(), "PHONE")
        self.assertEqual(client.server_socket, phone_host.socket)

    def test_refuses_multiple_remote_handhelds_without_binding(self) -> None:
        alpha = RemoteHost("alpha", "tcp:alpha.invalid:5037")
        beta = RemoteHost("beta", "tcp:beta.invalid:5037")
        first = android_device.AdbDevice("FIRST", "device", {"class": "handheld"})
        second = android_device.AdbDevice("SECOND", "device", {"class": "handheld"})
        client = SelectionClient([])
        with mock.patch.object(client, "discover_remote_devices", return_value=[
            (alpha, first), (beta, second),
        ]):
            with self.assertRaisesRegex(android_device.TestbedError, "multiple remote"):
                client.select_handheld()
        self.assertIsNone(client.server_socket)

    def test_explicit_server_refuses_fleet_fallback(self) -> None:
        client = SelectionClient([], requested="PHONE")
        client.explicit_server_socket = True
        with mock.patch.object(client, "discover_serial") as discover:
            with self.assertRaisesRegex(android_device.TestbedError, "not connected"):
                client.select_handheld()
        discover.assert_not_called()

    def test_local_unauthorized_target_prevents_unpinned_fleet_fallback(self) -> None:
        client = SelectionClient([android_device.AdbDevice("LOCKED", "unauthorized", {})])
        with mock.patch.object(client, "discover_remote_devices") as discover:
            with self.assertRaisesRegex(android_device.TestbedError, "this controller's USB debugging RSA prompt"):
                client.select_handheld()
        discover.assert_not_called()

    def test_unpinned_remote_unauthorized_names_usb_host_without_serial(self) -> None:
        host = RemoteHost("laptop", "tcp:192.0.2.20:5037")
        locked = android_device.AdbDevice("SECRET_SERIAL", "unauthorized", {})
        client = SelectionClient([])
        with mock.patch.object(client, "discover_remote_devices", return_value=[(host, locked)]):
            with self.assertRaises(android_device.TestbedError) as raised:
                client.select_handheld()
        message = str(raised.exception)
        self.assertIn("'laptop' (tcp:192.0.2.20:5037)", message)
        self.assertNotIn("SECRET_SERIAL", message)
        self.assertIsNone(client.server_socket)

    def test_unauthorized_remote_target_names_usb_host(self) -> None:
        locked = android_device.AdbDevice("LOCKED", "unauthorized", {})
        for serial in (None, locked.serial):
            with self.subTest(serial=serial):
                client = SelectionClient([locked], requested=serial)
                client.bind_remote("fixture", "tcp:192.0.2.10:5037")
                with self.assertRaisesRegex(android_device.TestbedError, "USB debugging RSA prompt for USB host 'fixture'"):
                    client.select_handheld()


class StateParsingTests(unittest.TestCase):
    def test_parses_current_user_lock_and_credential(self) -> None:
        self.assertEqual(
            android_device.parse_user_state(
                "Started users state: [0=RUNNING_UNLOCKED]", 0
            ),
            "RUNNING_UNLOCKED",
        )
        self.assertTrue(
            android_device.parse_device_locked(
                'User "example" (id=0, flags=0x1): deviceLocked=1', 0
            )
        )
        self.assertEqual(
            android_device.parse_credential_kind(
                "User 0\n    CredentialType: PIN\nUser 10\n    CredentialType: Password",
                0,
            ),
            "pin",
        )

    def test_pin_surface_requires_known_secure_field(self) -> None:
        field = (
            '<node package="com.android.systemui" '
            'resource-id="com.android.systemui:id/pinEntry" '
            'password="true" enabled="true" text=""/>'
        )
        for xml, expected in [
            (f"<hierarchy>{field}</hierarchy>", True),
            (f"<hierarchy>{field}{field}</hierarchy>", False),
            (field.replace('package="com.android.systemui"', 'package="example.app"'), False),
            (field.replace('password="true"', 'password="false"'), False),
            (field.replace('enabled="true"', 'enabled="false"'), False),
            (field.replace('text=""', 'text="•"'), False),
            ("not an XML hierarchy", False),
        ]:
            with self.subTest(xml=xml):
                client = mock.Mock()
                client.shell.side_effect = [
                    subprocess.CompletedProcess([], 0, "", ""),
                    subprocess.CompletedProcess([], 0, "", ""),
                    subprocess.CompletedProcess([], 0, "dumped to file", ""),
                    subprocess.CompletedProcess([], 0, xml, ""),
                    subprocess.CompletedProcess([], 0, "", ""),
                ]
                self.assertEqual(android_device.pin_surface_visible(client, "PHONE"), expected)
                dump = client.shell.call_args_list[2].args[1]
                self.assertNotEqual(dump[2], "/dev/tty")
                self.assertEqual(client.shell.call_args_list[-1].args[1], ["rm", "-f", dump[2]])

    def test_failed_hierarchy_dump_is_cleaned_up(self) -> None:
        client = mock.Mock()
        client.shell.side_effect = [
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.TimeoutExpired([], 15),
            subprocess.CompletedProcess([], 0, "", ""),
        ]
        self.assertFalse(android_device.pin_surface_visible(client, "PHONE"))
        self.assertEqual(client.shell.call_args_list[-1].args[1][:2], ["rm", "-f"])

    def test_any_positive_wipe_policy_fails_safe(self) -> None:
        self.assertEqual(
            android_device.parse_maximum_failed_passwords(
                "maximumFailedPasswordsForWipe=0\n"
                "maximumFailedPasswordsForWipe=10"
            ),
            10,
        )


class CredentialFileTests(unittest.TestCase):
    def test_reads_one_pin_and_rejects_trailing_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            path = root / "unlock.secret"
            for value, expected in [
                (b"1234", True), (b"1234\n", True), (b"1234\r\n", True),
                (b"1234\n5678", False), (b"1234\n" + b"\n" * 100, False),
                (b" 1234", False), (b"", False),
            ]:
                with self.subTest(valid=expected):
                    path.write_bytes(value)
                    path.chmod(0o600)
                    if expected:
                        result = android_device.read_pin_file(path)
                        self.assertEqual(result, bytearray(b"1234"))
                        result[:] = b"\0" * len(result)
                    else:
                        with self.assertRaises(android_device.TestbedError) as caught:
                            android_device.read_pin_file(path)
                        self.assertNotIn("1234", str(caught.exception))

    @unittest.skipIf(os.name == "nt", "POSIX permission checks")
    def test_refuses_unsafe_permissions_and_symlink_before_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            path = root / "unlock.secret"
            path.write_bytes(b"1234")
            path.chmod(0o644)
            with mock.patch("android_device.os.fdopen", side_effect=AssertionError("must not read")):
                with self.assertRaises(android_device.TestbedError):
                    android_device.read_pin_file(path)
                path.chmod(0o600)
                root.chmod(0o755)
                with self.assertRaises(android_device.TestbedError):
                    android_device.read_pin_file(path)
                root.chmod(0o700)
                link = root / "alias.secret"
                link.symlink_to(path)
                with self.assertRaises(android_device.TestbedError):
                    android_device.read_pin_file(link)

    def test_configured_file_requires_an_explicit_device(self) -> None:
        with self.assertRaises(android_device.TestbedError):
            android_device.load_config({"ANDROID_TESTBED_PIN_FILE": "/private/example.secret"})


class UnlockTests(unittest.TestCase):
    def test_refuses_explicit_and_discovered_remote_unlock_before_reading_pin(self) -> None:
        host = RemoteHost("fixture", "tcp:192.0.2.10:5037")
        phone = android_device.AdbDevice("PHONE", "device", {"class": "handheld"})
        with tempfile.TemporaryDirectory() as directory:
            for serial in ("", phone.serial):
                for explicit in (False, True):
                    with self.subTest(serial=serial, explicit=explicit):
                        cfg = replace(config(Path(directory)), serial=serial)
                        client = SelectionClient([], requested=serial or None)
                        if explicit:
                            client.server_socket = host.socket
                            client.explicit_server_socket = True
                        with (
                            mock.patch.object(android_device, "AndroidClient", return_value=client),
                            mock.patch.object(client, "devices", wraps=client.devices) as devices,
                            mock.patch("providers.adb.fleet.load_remote_hosts", return_value=[host]),
                            mock.patch("providers.adb.fleet.find_remote_serial", return_value=(host, phone)),
                            mock.patch("providers.adb.fleet.list_remote_devices", return_value=[(host, phone)]),
                            mock.patch.object(android_device, "device_status") as status,
                            self.assertRaisesRegex(android_device.TestbedError, "PIN unlock requires direct USB attachment"),
                        ):
                            reader, builder, deliverer = mock.Mock(), mock.Mock(), mock.Mock()
                            android_device.unlock_pin(
                                cfg, secret_reader=reader, helper_builder=builder, deliverer=deliverer,
                            )
                        self.assertEqual(devices.call_count, 0 if explicit else 1)
                        status.assert_not_called()
                        reader.assert_not_called()
                        builder.assert_not_called()
                        deliverer.assert_not_called()

    def test_refuses_wireless_unlock_before_secret_or_device_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for serial in (
                "192.0.2.31:5555",
                "adb-FIXTURE123-ab12cd._adb-tls-connect._tcp",
                "adb-FIXTURE123-ab12cd._adb._tcp",
            ):
                with self.subTest(serial=serial):
                    device = android_device.AdbDevice(serial, "device", {"class": "handheld"})
                    client = SelectionClient([device], requested=serial)
                    reader, builder, deliverer = mock.Mock(), mock.Mock(), mock.Mock()
                    with (
                        mock.patch.object(android_device, "AndroidClient", return_value=client),
                        mock.patch.object(android_device, "device_status") as status,
                        self.assertRaisesRegex(android_device.TestbedError, "PIN unlock requires direct USB attachment"),
                    ):
                        android_device.unlock_pin(
                            config(Path(directory)), secret_reader=reader, helper_builder=builder,
                            deliverer=deliverer,
                        )
                    status.assert_not_called()
                    reader.assert_not_called()
                    builder.assert_not_called()
                    deliverer.assert_not_called()

    @mock.patch("android_device.time.sleep")
    @mock.patch("android_device.stage_secret_helper")
    @mock.patch("android_device.pin_surface_visible", return_value=True)
    @mock.patch("android_device.AndroidClient", return_value=FakeUnlockClient())
    def test_first_unlock_does_not_require_user_storage_already_unlocked(
        self, _client, _surface, _stage, _sleep
    ) -> None:
        before = locked_status()
        before.update(userState="RUNNING_LOCKED", userUnlocked=False)
        delivery = mock.Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "android_device.device_status", side_effect=[before, before, unlocked_status()]
        ):
            result = android_device.unlock_pin(
                config(Path(directory)), secret_reader=lambda: bytearray(b"1234"),
                helper_builder=lambda _cfg: Path("helper.jar"), deliverer=delivery,
            )
        delivery.assert_called_once()
        self.assertEqual(result["effect"], "confirmed")
        self.assertEqual(result["evidence"]["userStorage"], "unlocked")

    @mock.patch("android_device.read_pin_file", side_effect=AssertionError("must not open"))
    @mock.patch("android_device.AndroidClient", return_value=FakeUnlockClient())
    def test_configured_file_is_not_opened_when_unlocked_or_preflight_refuses(self, _client, reader) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(config(Path(directory)), pin_file=Path(directory) / "missing.secret")
            for before in (unlocked_status(), locked_status(credential="password"), locked_status(wipe=5)):
                with mock.patch("android_device.device_status", return_value=before):
                    result = android_device.unlock_pin(cfg)
                self.assertEqual(result["data"]["attempts"], 0)
        reader.assert_not_called()

    @mock.patch("android_device.time.sleep")
    @mock.patch("android_device.stage_secret_helper")
    @mock.patch("android_device.pin_surface_visible", return_value=True)
    @mock.patch("android_device.AndroidClient", return_value=FakeUnlockClient())
    def test_configured_file_is_read_after_preflight_delivered_once_and_cleared(
        self, _client, _surface, _stage, _sleep
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o700)
            path = root / "unlock.secret"
            path.write_bytes(b"1234\n")
            path.chmod(0o600)
            cfg = replace(config(root), pin_file=path)
            delivered = []

            def deliver(_client, _serial, pin):
                self.assertEqual(pin, bytearray(b"1234"))
                delivered.append(pin)
                return subprocess.CompletedProcess([], 0, b"", b"")

            with mock.patch("android_device.device_status", side_effect=[locked_status(), locked_status(), unlocked_status()]), mock.patch(
                "android_device.read_pin", side_effect=AssertionError("stdin must not be read")
            ):
                result = android_device.unlock_pin(cfg, helper_builder=lambda _cfg: Path("helper.jar"), deliverer=deliver)
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0], bytearray(b"\0\0\0\0"))
        self.assertEqual(result["effect"], "confirmed")
        self.assertNotIn("1234", json.dumps(result))

    @mock.patch("android_device.time.sleep")
    @mock.patch("android_device.stage_secret_helper")
    @mock.patch("android_device.pin_surface_visible", return_value=True)
    @mock.patch("android_device.AndroidClient", return_value=FakeUnlockClient())
    def test_changed_generation_refuses_before_opening_configured_file(
        self, _client, _surface, _stage, _sleep
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(config(Path(directory)), pin_file=Path(directory) / "missing.secret")
            changed = locked_status()
            changed["bootGeneration"] = "new-generation"
            with mock.patch("android_device.device_status", side_effect=[locked_status(), changed]), mock.patch(
                "android_device.read_pin_file", side_effect=AssertionError("must not open")
            ) as reader:
                result = android_device.unlock_pin(cfg, helper_builder=lambda _cfg: Path("helper.jar"))
        reader.assert_not_called()
        self.assertEqual(result["errorCode"], "target_generation_changed")
        self.assertEqual(result["data"]["attempts"], 0)

    @mock.patch("android_device.unlock_pin")
    @mock.patch("android_device.config_from_args")
    def test_cli_stdin_flag_explicitly_overrides_configured_file(self, configure, unlock) -> None:
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(config(Path(directory)), pin_file=Path(directory) / "missing.secret")
            configure.return_value = cfg
            unlock.return_value = {"effect": "confirmed"}
            with mock.patch("builtins.print"):
                self.assertEqual(android_device.main(["unlock", "--stdin", "--json"]), 0)
            unlock.assert_called_once_with(cfg, secret_reader=android_device.read_pin)

    @mock.patch("android_device.observe_wipe_policy", return_value=None)
    @mock.patch("android_device.AndroidClient", return_value=FakeUnlockClient())
    def test_unknown_native_policy_refuses_before_secret(self, _client, observer) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "android_device.device_status", return_value=locked_status(wipe=None)
        ):
            reader = mock.Mock(side_effect=AssertionError("secret must not be read"))
            result = android_device.unlock_pin(config(Path(directory)), secret_reader=reader)
        reader.assert_not_called()
        observer.assert_called_once()
        self.assertEqual(result["errorCode"], "wipe_policy_not_safe")

    @mock.patch("android_device.observe_wipe_policy", return_value=0)
    @mock.patch("android_device.pin_surface_visible", return_value=False)
    @mock.patch("android_device.time.sleep")
    @mock.patch("android_device.AndroidClient", return_value=FakeUnlockClient())
    def test_native_zero_policy_still_requires_pin_surface(self, _client, _sleep, _surface, observer) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "android_device.device_status", return_value=locked_status(wipe=None)
        ):
            reader = mock.Mock(side_effect=AssertionError("secret must not be read"))
            result = android_device.unlock_pin(config(Path(directory)), secret_reader=reader)
        reader.assert_not_called()
        observer.assert_called_once()
        self.assertEqual(result["errorCode"], "credential_field_unavailable")

    @mock.patch("android_device.AndroidClient", return_value=FakeUnlockClient())
    def test_refuses_non_pin_before_reading_secret(
        self, _client: mock.Mock
    ) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "android_device.device_status",
            return_value=locked_status(credential="password"),
        ):
            reader = mock.Mock(side_effect=AssertionError("secret must not be read"))
            result = android_device.unlock_pin(
                config(Path(directory)), secret_reader=reader
            )
        reader.assert_not_called()
        self.assertFalse(result["accepted"])
        self.assertEqual(result["errorCode"], "unsupported_credential_surface")

    @mock.patch("android_device.AndroidClient", return_value=FakeUnlockClient())
    def test_refuses_unknown_or_nonzero_wipe_policy_before_secret(
        self, _client: mock.Mock
    ) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "android_device.device_status", return_value=locked_status(wipe=5)
        ):
            reader = mock.Mock(side_effect=AssertionError("secret must not be read"))
            result = android_device.unlock_pin(
                config(Path(directory)), secret_reader=reader
            )
        reader.assert_not_called()
        self.assertEqual(result["errorCode"], "wipe_policy_not_safe")

    @mock.patch("android_device.time.sleep")
    @mock.patch("android_device.stage_secret_helper")
    @mock.patch("android_device.pin_surface_visible", return_value=True)
    @mock.patch("android_device.AndroidClient", return_value=FakeUnlockClient())
    def test_delivers_once_zeros_secret_and_observes_effect(
        self,
        _client: mock.Mock,
        _surface: mock.Mock,
        _stage: mock.Mock,
        _sleep: mock.Mock,
    ) -> None:
        secret = bytearray(b"1234")
        reader = mock.Mock(return_value=secret)
        delivery = mock.Mock(
            return_value=subprocess.CompletedProcess(["adb"], 0, b"", b"")
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "android_device.device_status",
            side_effect=[locked_status(), locked_status(), unlocked_status()],
        ):
            result = android_device.unlock_pin(
                config(Path(directory)),
                secret_reader=reader,
                helper_builder=lambda _config: Path("helper.jar"),
                deliverer=delivery,
            )
        reader.assert_called_once_with()
        delivery.assert_called_once()
        self.assertEqual(secret, bytearray(b"\0\0\0\0"))
        self.assertEqual(result["delivery"], "confirmed")
        self.assertEqual(result["effect"], "confirmed")
        self.assertEqual(result["retryCount"], 0)
        self.assertNotIn("1234", json.dumps(result))

    @mock.patch("android_device.time.sleep")
    @mock.patch("android_device.stage_secret_helper")
    @mock.patch("android_device.pin_surface_visible", return_value=True)
    @mock.patch("android_device.AndroidClient", return_value=FakeUnlockClient())
    def test_delivery_timeout_is_observed_and_never_retried(
        self,
        _client: mock.Mock,
        _surface: mock.Mock,
        _stage: mock.Mock,
        _sleep: mock.Mock,
    ) -> None:
        delivery = mock.Mock(side_effect=subprocess.TimeoutExpired(["adb"], 20))
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "android_device.device_status",
            side_effect=[locked_status(), locked_status(), locked_status()],
        ):
            result = android_device.unlock_pin(
                config(Path(directory)),
                secret_reader=lambda: bytearray(b"1234"),
                helper_builder=lambda _config: Path("helper.jar"),
                deliverer=delivery,
            )
        delivery.assert_called_once()
        self.assertEqual(result["delivery"], "unknown")
        self.assertEqual(result["effect"], "no_effect")
        self.assertEqual(result["retryCount"], 0)


class PolicyObservationTests(unittest.TestCase):
    @mock.patch("android_device.build_helper", return_value=Path("policy.jar"))
    def test_effective_policy_requires_success_and_exact_current_user(self, _build) -> None:
        for code, output, expected in [
            (0, "userId=0 maximumFailedPasswordsForWipe=0\n", 0),
            (0, "userId=0 maximumFailedPasswordsForWipe=5\n", 5),
            (0, "userId=10 maximumFailedPasswordsForWipe=0\n", None),
            (2, "userId=0 maximumFailedPasswordsForWipe=0\n", None),
            (0, "", None),
            (0, "userId=0 maximumFailedPasswordsForWipe=0\nextra", None),
        ]:
            with self.subTest(code=code, output=output), tempfile.TemporaryDirectory() as directory:
                client = mock.Mock()
                client.shell.side_effect = [
                    subprocess.CompletedProcess([], 0, "", ""),
                    subprocess.CompletedProcess([], code, output, ""),
                    subprocess.CompletedProcess([], 0, "", ""),
                ]
                self.assertEqual(
                    android_device.observe_wipe_policy(config(Path(directory)), client, "PHONE", 0),
                    expected,
                )
                remote = client.run.call_args.args[0][-1]
                self.assertEqual(client.shell.call_args_list[-1].args[1], ["rm", "-f", remote])



class CaptureAndShellTests(unittest.TestCase):
    def test_black_screenshot_exits_3_unless_allowed(self) -> None:
        import struct
        from contextlib import redirect_stderr

        frame = struct.pack("<IIII", 2, 1, 1, 0) + b"\x00\x00\x00\xff" * 2
        client = mock.Mock()
        client.run.return_value = subprocess.CompletedProcess([], 0, frame, b"")
        client.shell_text.return_value = "mWakefulness=Awake"
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "shot.png"
            stderr = StringIO()
            with redirect_stdout(StringIO()), redirect_stderr(stderr):
                code = android_device.screenshot(client, "SERIAL", str(output))
                allowed = android_device.screenshot(
                    client, "SERIAL", str(output), allow_black=True
                )
            self.assertEqual(code, 3)
            self.assertEqual(allowed, 0)
            self.assertIn("FLAG_SECURE", stderr.getvalue())
            self.assertTrue(output.read_bytes().startswith(b"\x89PNG"))

    def test_shell_timeout_is_bounded_on_device(self) -> None:
        from contextlib import redirect_stderr

        client = mock.Mock()
        client.select_handheld.return_value = "SERIAL"
        client.shell.return_value = subprocess.CompletedProcess([], 124, "", "")
        with mock.patch.object(
            android_device, "AndroidClient", return_value=client
        ), mock.patch.object(
            android_device, "load_config", return_value=mock.Mock()
        ), redirect_stderr(StringIO()) as stderr:
            code = android_device.main(["shell", "--timeout", "3", "--", "sleep", "9"])
        self.assertEqual(code, 124)
        self.assertEqual(
            client.shell.call_args.args[1],
            ["timeout", "-k", "2", "3", "sh", "-c", "'sleep 9'"],
        )
        self.assertIn("exceeded 3s", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
