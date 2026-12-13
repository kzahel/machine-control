from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import quest
from providers.adb import RemoteHost


def setUpModule() -> None:
    patch = mock.patch.dict(os.environ, {"MC_ADB_NO_FLEET": "1"})
    patch.start()
    unittest.addModuleCleanup(patch.stop)


def completed(
    argv: list[str], returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


class SelectionClient(quest.AdbClient):
    def __init__(
        self, devices: list[quest.AdbDevice], requested: str | None = None
    ) -> None:
        self.adb = "adb"
        self.requested_serial = requested
        self.server_socket = None
        self.remote_host_id = None
        self.explicit_server_socket = False
        self.local_protocol_version = 41
        self._devices = devices

    def devices(self) -> list[quest.AdbDevice]:
        return self._devices

    def quest_like(self, device: quest.AdbDevice) -> bool:
        return device.attributes.get("model") == "Quest_3"


class FakeClient:
    adb_server = None

    def __init__(self) -> None:
        self.adb = "adb"
        self.settings: dict[tuple[str, str], str] = {
            ("global", "stay_on_while_plugged_in"): "0",
            ("secure", "skip_launch_check_requires_controllers_enabled"): "0",
        }
        self.proximity = "0"
        self.remote_files: dict[str, str] = {}
        self.commands: list[tuple[str, ...]] = []
        self.battery_level = 80
        self.powered = True

    def shell_text(
        self, serial: str, argv: list[str], *, check: bool = True
    ) -> str:
        del serial, check
        if argv[:2] == ["settings", "get"]:
            return self.settings.get((argv[2], argv[3]), "null")
        if argv[:2] == ["getprop", "sys.boot_completed"]:
            return "1"
        if argv[:2] == ["getprop", "debug.oculus.disableProximity"]:
            return self.proximity
        if argv[:2] == ["getprop", "ro.product.manufacturer"]:
            return "Meta"
        if argv[:2] == ["getprop", "ro.product.model"]:
            return "Quest 3"
        if argv[:2] == ["getprop", "ro.product.name"]:
            return "eureka"
        if argv[:2] == ["getprop", "ro.build.version.sdk"]:
            return "32"
        if argv[:2] == ["getprop", "ro.product.cpu.abi"]:
            return "arm64-v8a"
        if argv == ["dumpsys", "power"]:
            return "mWakefulness=Asleep"
        if argv == ["dumpsys", "battery"]:
            powered = "true" if self.powered else "false"
            return f"USB powered: {powered}\nlevel: {self.battery_level}\nstatus: 3\n"
        if argv == ["dumpsys", "activity", "activities"]:
            return ""
        return ""

    def shell(
        self,
        serial: str,
        argv: list[str],
        *,
        check: bool = True,
        capture: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        del serial, capture
        self.commands.append(tuple(argv))
        returncode = 0
        stdout = ""
        if argv[:2] == ["settings", "get"]:
            stdout = self.settings.get((argv[2], argv[3]), "null") + "\n"
        elif argv[:2] == ["settings", "put"]:
            self.settings[(argv[2], argv[3])] = argv[4]
        elif argv[:2] == ["settings", "delete"]:
            self.settings.pop((argv[2], argv[3]), None)
        elif argv[:2] == ["setprop", "debug.oculus.disableProximity"]:
            self.proximity = argv[2]
        elif argv[0] == "cat":
            if argv[1] in self.remote_files:
                stdout = self.remote_files[argv[1]]
            else:
                returncode = 1
        elif argv[0] == "mv":
            self.remote_files[argv[2]] = self.remote_files.pop(argv[1])
        elif argv[:2] == ["rm", "-f"]:
            self.remote_files.pop(argv[2], None)
        result = completed(argv, returncode, stdout)
        if check and returncode:
            raise subprocess.CalledProcessError(returncode, argv)
        return result

    def run(
        self,
        argv: list[str],
        *,
        serial: str | None = None,
        check: bool = True,
        capture: bool = True,
        text: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        del serial, capture, text
        self.commands.append(tuple(argv))
        if argv[0] == "push":
            self.remote_files[argv[2]] = Path(argv[1]).read_text(encoding="utf-8")
        result = completed(argv)
        if check and result.returncode:
            raise subprocess.CalledProcessError(result.returncode, argv)
        return result


class FakeWirelessClient(quest.AdbClient):
    def __init__(self) -> None:
        self.adb = "adb"
        self.requested_serial = "QUEST123"
        self.server_socket = None
        self.remote_host_id = None
        self.explicit_server_socket = False
        self.configured_serial = "QUEST123"
        self.usb_serial = "QUEST123"
        self.endpoint = "192.168.50.20:5555"
        self.identity = "QUEST123"
        self.endpoint_identity = "QUEST123"
        self.enabled = False
        self.connected = False
        self.secure = True

    def devices(self) -> list[quest.AdbDevice]:
        devices = [
            quest.AdbDevice(
                self.usb_serial, "device", {"model": "Quest_3"}
            )
        ]
        if self.connected:
            devices.append(
                quest.AdbDevice(
                    self.endpoint, "device", {"model": "Quest_3"}
                )
            )
        return devices

    def quest_like(self, device: quest.AdbDevice) -> bool:
        return device.attributes.get("model") == "Quest_3"

    def shell_text(
        self, serial: str, argv: list[str], *, check: bool = True
    ) -> str:
        del check
        if argv == ["cmd", "adb", "is-wifi-supported"]:
            return "true"
        if argv == ["cmd", "adb", "is-wifi-qr-supported"]:
            return "true"
        if argv == ["getprop", "ro.adb.secure"]:
            return "1" if self.secure else "0"
        if argv == ["getprop", "ro.serialno"]:
            return self.endpoint_identity if serial == self.endpoint else self.identity
        if argv == ["getprop", "service.adb.tcp.port"]:
            return "5555" if self.enabled else ""
        if argv == ["getprop", "persist.adb.tcp.port"]:
            return ""
        if argv == ["settings", "get", "global", "adb_wifi_enabled"]:
            return "0"
        if argv == ["ip", "-o", "-4", "addr", "show", "wlan0"]:
            return "7: wlan0 inet 192.168.50.20/24 scope global wlan0"
        return ""

    def shell(
        self,
        serial: str,
        argv: list[str],
        *,
        check: bool = True,
        capture: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        del serial, capture
        result = completed(argv, returncode=1 if argv[0] == "cat" else 0)
        if check and result.returncode:
            raise subprocess.CalledProcessError(result.returncode, argv)
        return result

    def run(
        self,
        argv: list[str],
        *,
        serial: str | None = None,
        check: bool = True,
        capture: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        del check, capture
        if argv == ["get-devpath"]:
            stdout = "usb:1-1\n" if serial == self.usb_serial else "unknown\n"
            return completed(argv, stdout=stdout)
        if argv == ["tcpip", "5555"] and serial == self.usb_serial:
            self.enabled = True
            return completed(argv, stdout="restarting in TCP mode port: 5555\n")
        if argv == ["connect", self.endpoint]:
            if self.enabled:
                self.connected = True
                return completed(argv, stdout=f"connected to {self.endpoint}\n")
            return completed(argv, returncode=1, stderr="connection refused")
        if argv == ["disconnect", self.endpoint]:
            self.connected = False
            return completed(argv)
        if argv == ["usb"]:
            self.enabled = False
            self.connected = False
            return completed(argv, stdout="restarting in USB mode\n")
        return completed(argv)


class DeviceSelectionTests(unittest.TestCase):
    def test_selects_one_quest_and_ignores_emulator(self) -> None:
        client = SelectionClient(
            [
                quest.AdbDevice("emulator-5554", "device", {"model": "sdk"}),
                quest.AdbDevice("QUEST123", "device", {"model": "Quest_3"}),
            ]
        )
        self.assertEqual(client.select_quest(), "QUEST123")

    def test_requires_serial_for_multiple_quests(self) -> None:
        client = SelectionClient(
            [
                quest.AdbDevice("ONE", "device", {"model": "Quest_3"}),
                quest.AdbDevice("TWO", "device", {"model": "Quest_3"}),
            ]
        )
        with self.assertRaisesRegex(quest.TestbedError, "multiple Quest"):
            client.select_quest()

    def test_reports_unauthorized_device(self) -> None:
        client = SelectionClient([quest.AdbDevice("QUEST123", "unauthorized", {})])
        with mock.patch.object(client, "discover_remote_devices") as discover:
            with self.assertRaisesRegex(quest.TestbedError, "this controller's USB debugging RSA prompt"):
                client.select_quest()
        discover.assert_not_called()

    def test_unauthorized_remote_target_names_usb_host(self) -> None:
        locked = quest.AdbDevice("LOCKED", "unauthorized", {})
        for serial in (None, locked.serial):
            with self.subTest(serial=serial):
                client = SelectionClient([locked], requested=serial)
                client.bind_remote("fixture", "tcp:192.0.2.10:5037")
                with self.assertRaisesRegex(quest.TestbedError, "USB debugging RSA prompt for USB host 'fixture'"):
                    client.select_quest()

    def test_rejects_explicit_non_quest(self) -> None:
        client = SelectionClient(
            [quest.AdbDevice("PHONE", "device", {"model": "Pixel_9"})], "PHONE"
        )
        with self.assertRaisesRegex(quest.TestbedError, "not recognized as a Quest"):
            client.select_quest()

    def test_pinned_quest_uses_fleet_before_wireless_record(self) -> None:
        host = RemoteHost("fixture", "tcp:fixture.invalid:5037")
        remote = quest.AdbDevice("REQUESTED", "device", {"model": "Quest_3"})
        client = SelectionClient([], "REQUESTED")
        with (
            mock.patch("providers.adb.fleet.load_remote_hosts", return_value=[host]),
            mock.patch("providers.adb.fleet.find_remote_serial", return_value=(host, remote)),
            mock.patch.object(quest, "read_wireless_state") as wireless,
        ):
            self.assertEqual(client.select_quest(), "REQUESTED")
        wireless.assert_not_called()
        self.assertEqual(client.server_socket, host.socket)
        self.assertEqual(client.remote_host_id, host.id)

    def test_remote_candidates_use_metadata_or_probe_their_adb_server(self) -> None:
        phone_host = RemoteHost("phone-host", "tcp:phone.invalid:5037")
        quest_host = RemoteHost("quest-host", "tcp:quest.invalid:5037")
        phone = quest.AdbDevice("PHONE", "device", {"model": "Sample_Phone"})
        headset = quest.AdbDevice("HEADSET", "device", {"model": "Quest_3"})
        locked = quest.AdbDevice("LOCKED", "unauthorized", {"model": "Quest_3"})
        with mock.patch("providers.adb.client.find_adb", return_value="adb"):
            client = quest.AdbClient()
        client.requested_serial = None
        client.explicit_server_socket = False
        client.server_socket = None

        def shell_text(probe, serial, argv, **kwargs):
            self.assertEqual(probe.server_socket, phone_host.socket)
            self.assertEqual(serial, "PHONE")
            self.assertEqual(kwargs["timeout"], 2)
            return ""

        with (
            mock.patch.object(client, "devices", return_value=[]),
            mock.patch.object(client, "discover_remote_devices", return_value=[
                (phone_host, phone), (quest_host, headset), (quest_host, locked),
            ]),
            mock.patch.object(quest.AdbClient, "shell_text", autospec=True, side_effect=shell_text),
        ):
            self.assertEqual(client.select_quest(), "HEADSET")
        self.assertEqual(client.adb_server, {"host_id": quest_host.id, "socket": quest_host.socket})

    def test_unpinned_remote_quest_requires_unique_candidate(self) -> None:
        alpha = RemoteHost("alpha", "tcp:alpha.invalid:5037")
        beta = RemoteHost("beta", "tcp:beta.invalid:5037")
        first = quest.AdbDevice("FIRST", "device", {"model": "Quest_3"})
        second = quest.AdbDevice("SECOND", "device", {"model": "Quest_3"})
        client = SelectionClient([])
        with mock.patch.object(client, "discover_remote_devices", return_value=[
            (alpha, first), (beta, second),
        ]):
            with self.assertRaisesRegex(quest.TestbedError, "multiple remote Quest"):
                client.select_quest()
        self.assertIsNone(client.server_socket)

    def test_unpinned_remote_unauthorized_names_remote_host(self) -> None:
        host = RemoteHost("laptop", "tcp:192.0.2.20:5037")
        locked = quest.AdbDevice("QUEST123", "unauthorized", {})
        client = SelectionClient([])
        with mock.patch.object(client, "discover_remote_devices", return_value=[(host, locked)]):
            with self.assertRaisesRegex(
                quest.TestbedError,
                r"QUEST123 on remote host 'laptop' \(tcp:192\.0\.2\.20:5037\)",
            ):
                client.select_quest()
        self.assertIsNone(client.server_socket)

    def test_local_device_and_explicit_server_never_trigger_discovery(self) -> None:
        headset = quest.AdbDevice("HEADSET", "device", {"model": "Quest_3"})
        local = SelectionClient([headset])
        explicit = SelectionClient([], "HEADSET")
        explicit.explicit_server_socket = True
        with (
            mock.patch.object(local, "discover_remote_devices") as remote_list,
            mock.patch.object(explicit, "discover_serial") as remote_serial,
            mock.patch.object(quest, "read_wireless_state", return_value=None),
        ):
            self.assertEqual(local.select_quest(), "HEADSET")
            with self.assertRaisesRegex(quest.TestbedError, "not connected"):
                explicit.select_quest()
        remote_list.assert_not_called()
        remote_serial.assert_not_called()


class RemoteSessionTests(unittest.TestCase):
    def test_session_exports_route_to_child_and_restores_on_same_route(self) -> None:
        client = SelectionClient([], "HEADSET")
        client.bind_remote("fixture", "tcp:fixture.invalid:5037")
        args = quest.build_parser().parse_args(["session", "--", "fixture-command"])
        journal = {"schema": quest.JOURNAL_SCHEMA}
        with (
            mock.patch.dict(os.environ, {"MC_ADB_NO_FLEET": "1", "KEEP_ME": "value"}, clear=True),
            mock.patch.object(quest, "LocalLock") as lock,
            mock.patch.object(quest, "begin_lease", return_value=journal),
            mock.patch.object(quest, "restore_journal", return_value=True) as restore,
            mock.patch.object(quest.subprocess, "Popen") as popen,
            redirect_stdout(StringIO()),
        ):
            popen.return_value.wait.return_value = 0
            self.assertEqual(quest.command_session(client, "HEADSET", args), 0)
            environment = popen.call_args.kwargs["env"]
            self.assertEqual(environment["ADB_SERVER_SOCKET"], client.server_socket)
            self.assertEqual(environment["MC_ADB_REMOTE_HOST"], "fixture")
            self.assertEqual(environment["MC_ADB_REMOTE_HOST_SOCKET"], client.server_socket)
            self.assertEqual(environment["ANDROID_SERIAL"], "HEADSET")
            self.assertEqual(environment["QUEST_TESTBED_SERIAL"], "HEADSET")
            self.assertEqual(environment["KEEP_ME"], "value")
            self.assertNotIn("ADB_SERVER_SOCKET", os.environ)
            restore.assert_called_once_with(client, "HEADSET", journal, keep_awake=False)
            lock.return_value.release.assert_called_once()

    def test_interactive_shell_preserves_stdin_and_server_route(self) -> None:
        client = SelectionClient([])
        client.bind_remote("fixture", "tcp:fixture.invalid:5037")
        args = quest.build_parser().parse_args(["shell"])
        with mock.patch.object(quest.subprocess, "run", return_value=completed([])) as run:
            self.assertEqual(quest.run_shell(client, "HEADSET", args), 0)
        self.assertEqual(run.call_args.args[0], ["adb", "-s", "HEADSET", "shell"])
        self.assertNotIn("stdin", run.call_args.kwargs)
        self.assertEqual(run.call_args.kwargs["env"]["ADB_SERVER_SOCKET"], client.server_socket)


class StatusParsingTests(unittest.TestCase):
    def test_parses_battery_and_power_source(self) -> None:
        result = quest.parse_battery(
            "AC powered: false\nUSB powered: true\nlevel: 42\nstatus: 2\n"
        )
        self.assertEqual(result["level"], 42)
        self.assertTrue(result["powered"])

    def test_parses_android_wakefulness(self) -> None:
        self.assertEqual(quest.parse_wake_state("mWakefulness=Awake"), "awake")
        self.assertEqual(quest.parse_wake_state("Wakefulness: Asleep"), "asleep")

    def test_reverse_requires_explicit_mapping(self) -> None:
        self.assertEqual(
            quest.normalize_reverse("tcp:9757=tcp:9757"),
            ("tcp:9757", "tcp:9757"),
        )
        with self.assertRaises(quest.TestbedError):
            quest.normalize_reverse("tcp:9757")

    def test_common_doctor_is_device_shaped_and_minimized(self) -> None:
        client = FakeClient()
        payload, ok = quest.doctor_payload(client, "PRIVATE-SERIAL")  # type: ignore[arg-type]
        document = quest.common_doctor_document(payload, ok)
        self.assertEqual(document["target"]["kind"], "device")
        self.assertEqual(document["target"]["platformFamily"], "android")
        self.assertEqual(document["states"]["connection"], "ready")
        self.assertNotIn("PRIVATE-SERIAL", json.dumps(document))

    def test_status_and_doctor_show_remote_adb_route(self) -> None:
        client = FakeClient()
        client.adb_server = {"host_id": "fixture", "socket": "tcp:fixture.invalid:5037"}
        payload, ok = quest.doctor_payload(client, "HEADSET")
        self.assertEqual(payload["status"]["adb_server"], client.adb_server)
        display = "remote host 'fixture' (tcp:fixture.invalid:5037)"
        self.assertIn(display, quest.status_text(payload["status"]))
        self.assertIn(display, [check["detail"] for check in payload["checks"]])
        self.assertEqual(quest.common_doctor_document(payload, ok)["extensions"]["adb_server"],
                         client.adb_server)


class WirelessTests(unittest.TestCase):
    def test_rejects_public_wifi_address(self) -> None:
        client = FakeWirelessClient()
        client.shell_text = mock.Mock(return_value="7: wlan0 inet 8.8.8.8/24")
        with self.assertRaisesRegex(quest.TestbedError, "private"):
            quest.quest_wifi_ipv4(client, client.usb_serial)  # type: ignore[arg-type]

    @mock.patch("quest.read_remote_journal", return_value={"token": "active"})
    def test_enable_refuses_an_active_lease(self, _journal: mock.Mock) -> None:
        client = FakeWirelessClient()
        with self.assertRaisesRegex(quest.TestbedError, "lease is active"):
            quest.wireless_enable(client, client.usb_serial)  # type: ignore[arg-type]
        self.assertFalse(client.enabled)

    def test_enable_refuses_insecure_adb(self) -> None:
        client = FakeWirelessClient()
        client.secure = False
        with self.assertRaisesRegex(quest.TestbedError, "unauthenticated"):
            quest.wireless_enable(client, client.usb_serial)  # type: ignore[arg-type]
        self.assertFalse(client.enabled)

    @mock.patch.dict(os.environ, {}, clear=True)
    def test_enable_verifies_and_records_exact_wireless_endpoint(self) -> None:
        client = FakeWirelessClient()
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.dict(
                os.environ, {"QUEST_TESTBED_STATE_DIR": temporary}, clear=False
            ):
                result = quest.wireless_enable(  # type: ignore[arg-type]
                    client, client.usb_serial
                )
                self.assertTrue(result["enabled"])
                self.assertTrue(result["verified"])
                self.assertEqual(result["endpoint"], client.endpoint)
                record = quest.read_wireless_state(client.usb_serial)
                self.assertIsNotNone(record)
                self.assertEqual(record["deviceIdentity"], client.identity)  # type: ignore[index]
                path = quest.wireless_state_path(client.usb_serial)
                self.assertNotIn(client.usb_serial, path.name)
                if os.name != "nt":
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    @mock.patch.dict(os.environ, {"MC_ADB_NO_FLEET": "1"}, clear=True)
    def test_pinned_usb_selector_falls_back_to_verified_wireless_state(self) -> None:
        client = FakeWirelessClient()
        client.enabled = True
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.dict(
                os.environ, {"QUEST_TESTBED_STATE_DIR": temporary}, clear=False
            ):
                quest.write_wireless_state(
                    client.usb_serial,
                    {
                        "schema": quest.WIRELESS_SCHEMA,
                        "usbSerial": client.usb_serial,
                        "deviceIdentity": client.identity,
                        "endpoint": client.endpoint,
                        "enabledAt": quest.utc_now(),
                    },
                )
                original_devices = client.devices
                client.devices = lambda: [
                    device
                    for device in original_devices()
                    if device.serial != client.usb_serial
                ]
                self.assertEqual(client.select_quest(), client.endpoint)  # type: ignore[attr-defined]

    @mock.patch.dict(os.environ, {"MC_ADB_NO_FLEET": "1"}, clear=True)
    def test_wireless_fallback_rejects_changed_identity(self) -> None:
        client = FakeWirelessClient()
        client.enabled = True
        client.endpoint_identity = "OTHER"
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.dict(
                os.environ, {"QUEST_TESTBED_STATE_DIR": temporary}, clear=False
            ):
                quest.write_wireless_state(
                    client.usb_serial,
                    {
                        "schema": quest.WIRELESS_SCHEMA,
                        "usbSerial": client.usb_serial,
                        "deviceIdentity": client.identity,
                        "endpoint": client.endpoint,
                        "enabledAt": quest.utc_now(),
                    },
                )
                original_devices = client.devices
                client.devices = lambda: [
                    device
                    for device in original_devices()
                    if device.serial != client.usb_serial
                ]
                with self.assertRaisesRegex(quest.TestbedError, "identity changed"):
                    client.select_quest()  # type: ignore[attr-defined]

    @mock.patch.dict(os.environ, {}, clear=True)
    def test_disable_observes_disconnect_and_clears_record(self) -> None:
        client = FakeWirelessClient()
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.dict(
                os.environ, {"QUEST_TESTBED_STATE_DIR": temporary}, clear=False
            ):
                quest.wireless_enable(client, client.usb_serial)  # type: ignore[arg-type]
                result = quest.wireless_disable(  # type: ignore[arg-type]
                    client, client.usb_serial
                )
                self.assertFalse(result["enabled"])
                self.assertTrue(result["verified"])
                self.assertIsNone(quest.read_wireless_state(client.usb_serial))


class LifecycleTests(unittest.TestCase):
    @mock.patch("quest.controller_name", return_value="test-controller")
    def test_lease_restores_settings_proximity_reverse_and_sleep(
        self, _controller: mock.Mock
    ) -> None:
        client = FakeClient()
        journal = quest.begin_lease(
            client,  # type: ignore[arg-type]
            "QUEST123",
            mode="external",
            owner_pid=os.getpid(),
            stop_packages=["com.example.game"],
            reverses=[("tcp:9757", "tcp:9757")],
            min_battery=15,
            sleep_on_end=True,
            wake=True,
            disable_proximity=True,
            should_dismiss_dialogs=False,
        )
        self.assertEqual(client.proximity, "1")
        self.assertEqual(
            client.settings[("global", "stay_on_while_plugged_in")], "3"
        )
        self.assertIn(quest.REMOTE_JOURNAL, client.remote_files)

        self.assertTrue(
            quest.restore_journal(  # type: ignore[arg-type]
                client, "QUEST123", journal
            )
        )
        self.assertEqual(client.proximity, "0")
        self.assertEqual(
            client.settings[("global", "stay_on_while_plugged_in")], "0"
        )
        self.assertNotIn(
            ("global", "require_controllers_for_vr_apps"), client.settings
        )
        self.assertNotIn(quest.REMOTE_JOURNAL, client.remote_files)
        self.assertIn(("am", "force-stop", "com.example.game"), client.commands)
        self.assertIn(("reverse", "--remove", "tcp:9757"), client.commands)
        self.assertIn(("input", "keyevent", "KEYCODE_SLEEP"), client.commands)

    @mock.patch("quest.controller_name", return_value="test-controller")
    def test_low_unpowered_battery_refuses_lease(self, _controller: mock.Mock) -> None:
        client = FakeClient()
        client.battery_level = 10
        client.powered = False
        with self.assertRaisesRegex(quest.TestbedError, "10%"):
            quest.begin_lease(
                client,  # type: ignore[arg-type]
                "QUEST123",
                mode="external",
                owner_pid=os.getpid(),
                stop_packages=[],
                reverses=[],
                min_battery=15,
                sleep_on_end=True,
                wake=True,
                disable_proximity=True,
                should_dismiss_dialogs=False,
            )
        self.assertNotIn(quest.REMOTE_JOURNAL, client.remote_files)

    @mock.patch("quest.controller_name", return_value="new-controller")
    def test_foreign_journal_is_not_silently_recovered(
        self, _controller: mock.Mock
    ) -> None:
        client = FakeClient()
        client.remote_files[quest.REMOTE_JOURNAL] = json.dumps(
            {
                "schema": quest.JOURNAL_SCHEMA,
                "token": "foreign",
                "controller": "other-controller",
                "owner_pid": 1,
                "mode": "external",
            }
        )
        with self.assertRaisesRegex(quest.TestbedError, "recover --force"):
            quest.begin_lease(
                client,  # type: ignore[arg-type]
                "QUEST123",
                mode="external",
                owner_pid=os.getpid(),
                stop_packages=[],
                reverses=[],
                min_battery=15,
                sleep_on_end=True,
                wake=True,
                disable_proximity=True,
                should_dismiss_dialogs=False,
            )

    @mock.patch("quest.controller_name", return_value="test-controller")
    @mock.patch("quest.pid_is_alive", return_value=False)
    def test_same_controller_stale_journal_is_recovered_before_new_lease(
        self, _alive: mock.Mock, _controller: mock.Mock
    ) -> None:
        client = FakeClient()
        old = quest.new_journal(
            client,  # type: ignore[arg-type]
            "QUEST123",
            mode="external",
            owner_pid=99999,
            stop_packages=[],
            reverses=[],
            sleep_on_end=True,
        )
        client.remote_files[quest.REMOTE_JOURNAL] = json.dumps(old)
        new = quest.begin_lease(
            client,  # type: ignore[arg-type]
            "QUEST123",
            mode="external",
            owner_pid=os.getpid(),
            stop_packages=[],
            reverses=[],
            min_battery=15,
            sleep_on_end=True,
            wake=True,
            disable_proximity=True,
            should_dismiss_dialogs=False,
        )
        self.assertNotEqual(old["token"], new["token"])
        persisted = json.loads(client.remote_files[quest.REMOTE_JOURNAL])
        self.assertEqual(persisted["token"], new["token"])


class LockTests(unittest.TestCase):
    @mock.patch("quest.controller_name", return_value="test-controller")
    @mock.patch.dict(os.environ, {}, clear=True)
    def test_stale_local_lock_is_replaced(self, _controller: mock.Mock) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.dict(
                os.environ, {"QUEST_TESTBED_STATE_DIR": temporary}, clear=False
            ):
                path = Path(temporary) / "locks" / "QUEST123.lock"
                path.mkdir(parents=True)
                (path / "owner.json").write_text(
                    json.dumps(
                        {"controller": "test-controller", "pid": 999999, "token": "old"}
                    ),
                    encoding="utf-8",
                )
                lock = quest.LocalLock("QUEST123", "new")
                lock.acquire()
                owner = json.loads((path / "owner.json").read_text(encoding="utf-8"))
                self.assertEqual(owner["token"], "new")
                lock.release()
                self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
