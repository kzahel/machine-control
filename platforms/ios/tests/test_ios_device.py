from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from collections import deque
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import ios_device
import system_log_worker


def fake_device(
    name: str = "iPhone",
    *,
    identifier: str = "PRIVATE-DEVICE-ID",
    reality: str = "physical",
    pairing: str = "paired",
    transport: str = "wired",
    tunnel: str = "connected",
) -> dict[str, object]:
    return {
        "identifier": identifier,
        "deviceProperties": {
            "name": name,
            "osVersionNumber": "26.6",
            "developerModeStatus": "enabled",
        },
        "connectionProperties": {
            "pairingState": pairing,
            "transportType": transport,
            "tunnelState": tunnel,
        },
        "hardwareProperties": {
            "udid": identifier,
            "reality": reality,
            "platform": "iOS",
            "marketingName": "iPhone SE (3rd generation)",
        },
    }


class DeviceSelectionTests(unittest.TestCase):
    @mock.patch("ios_device.run_capture")
    def test_parses_only_identifier_rows_from_developer_mode_inventory(
        self, capture: mock.Mock
    ) -> None:
        capture.return_value = mock.Mock(
            returncode=0,
            stdout=(
                "UDID Developer Mode Status\n"
                "00000000-0000000000000000 enabled\n"
                "not-an-identifier disabled\n"
            ),
        )
        self.assertEqual(
            ios_device.developer_mode_device_identifiers(),
            ["00000000-0000000000000000"],
        )

    def test_selects_only_connected_physical_candidate(self) -> None:
        selected = ios_device.select_device([fake_device()])
        self.assertEqual(
            ios_device.nested_string(selected, "deviceProperties", "name"),
            "iPhone",
        )

    def test_requires_selector_for_multiple_devices(self) -> None:
        with self.assertRaisesRegex(ios_device.TestbedError, "multiple physical"):
            ios_device.select_device([fake_device("One"), fake_device("Two")])

    def test_selects_explicit_unique_name(self) -> None:
        selected = ios_device.select_device(
            [fake_device("One"), fake_device("Two")], "Two"
        )
        self.assertEqual(
            ios_device.nested_string(selected, "deviceProperties", "name"),
            "Two",
        )

    def test_rejects_ambiguous_name(self) -> None:
        with self.assertRaisesRegex(ios_device.TestbedError, "ambiguous"):
            ios_device.select_device(
                [fake_device("iPhone", identifier="ONE"), fake_device("iPhone", identifier="TWO")],
                "iPhone",
            )

    def test_excludes_nonphysical_target(self) -> None:
        with self.assertRaisesRegex(ios_device.TestbedError, "no physical"):
            ios_device.select_device([fake_device(reality="simulator")])

    def test_summary_does_not_contain_identifier(self) -> None:
        summary = json.dumps(ios_device.device_summary(fake_device()))
        self.assertNotIn("PRIVATE-DEVICE-ID", summary)

    @mock.patch("ios_device.device_details", return_value=fake_device())
    @mock.patch(
        "ios_device.developer_mode_device_identifiers",
        return_value=["PRIVATE-DEVICE-ID"],
    )
    @mock.patch(
        "ios_device.devicectl_json", return_value={"result": {"devices": []}}
    )
    def test_discovery_merges_developer_mode_fallback(
        self,
        _list: mock.Mock,
        _identifiers: mock.Mock,
        _details: mock.Mock,
    ) -> None:
        devices = ios_device.discoverable_devices()
        self.assertEqual(len(devices), 1)
        self.assertEqual(ios_device.device_identifier(devices[0]), "PRIVATE-DEVICE-ID")

    @mock.patch("ios_device.device_details")
    @mock.patch(
        "ios_device.developer_mode_device_identifiers",
        return_value=["PRIVATE-DEVICE-ID"],
    )
    @mock.patch("ios_device.devicectl_json")
    def test_discovery_deduplicates_coredevice_and_hardware_identifiers(
        self,
        devicectl: mock.Mock,
        _identifiers: mock.Mock,
        details: mock.Mock,
    ) -> None:
        listed = fake_device(identifier="PRIVATE-DEVICE-ID")
        listed["identifier"] = "PRIVATE-COREDEVICE-ID"
        devicectl.return_value = {"result": {"devices": [listed]}}
        details.return_value = fake_device(identifier="PRIVATE-DEVICE-ID")
        devices = ios_device.discoverable_devices()
        self.assertEqual(len(devices), 1)
        details.assert_not_called()

    @mock.patch("ios_device.device_details", return_value=fake_device())
    @mock.patch(
        "ios_device.developer_mode_device_identifiers",
        return_value=["PRIVATE-DEVICE-ID"],
    )
    @mock.patch("ios_device.devicectl_json")
    def test_discovery_replaces_stale_list_entry_with_direct_details(
        self,
        devicectl: mock.Mock,
        _identifiers: mock.Mock,
        details: mock.Mock,
    ) -> None:
        stale = fake_device(
            pairing="unpaired",
            transport="wired",
            tunnel="disconnected",
        )
        devicectl.return_value = {"result": {"devices": [stale]}}
        devices = ios_device.discoverable_devices()
        self.assertTrue(ios_device.device_summary(devices[0])["available"])
        details.assert_called_once_with("PRIVATE-DEVICE-ID")


class CommandTests(unittest.TestCase):
    def config(self, root: Path) -> ios_device.Config:
        return ios_device.Config(
            device_selector="iPhone",
            team_id="TEAM123",
            runner_bundle_id="com.example.runner",
            state_dir=root / "state",
            agent_device=root / "agent-device",
            signing_identity="Apple Development",
        )

    def make_runner_cache(
        self, root: Path, *, team: str = "TEAM123", name: str = "cache-test"
    ) -> Path:
        directory = (
            root
            / ".agent-device"
            / "apple-runner"
            / "derived"
            / "ios-device"
            / name
        )
        product = directory / "Build" / "Products" / "Runner.xctestrun"
        product.parent.mkdir(parents=True)
        product.touch()
        (directory / "embedded.mobileprovision").touch()
        (directory / ".agent-device-runner-cache.json").write_text(
            json.dumps(
                {
                    "packageVersion": ios_device.PINNED_AGENT_DEVICE_VERSION,
                    "runnerBundleBuildSettings": [
                        "AGENT_DEVICE_IOS_RUNNER_APP_BUNDLE_ID=com.example.runner",
                        "AGENT_DEVICE_IOS_RUNNER_TEST_BUNDLE_ID=com.example.runner.uitests",
                    ],
                    "runnerSigningBuildSettings": [
                        "CODE_SIGN_STYLE=Automatic",
                        f"DEVELOPMENT_TEAM={team}",
                    ],
                }
            ),
            encoding="utf-8",
        )
        return directory

    @mock.patch("ios_device.selected_device_name", return_value="iPhone")
    def test_agent_argv_adds_explicit_physical_target(
        self, _selected: mock.Mock
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            argv = ios_device.agent_argv(config, ["snapshot", "-i"])
        self.assertEqual(argv[-4:], ["--platform", "ios", "--device", "iPhone"])

    @mock.patch("ios_device.selected_device_name", return_value="iPhone")
    def test_agent_argv_preserves_explicit_target(self, _selected: mock.Mock) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            argv = ios_device.agent_argv(
                config,
                ["snapshot", "--platform", "ios", "--device", "iPhone"],
            )
        self.assertEqual(argv.count("--platform"), 1)
        self.assertEqual(argv.count("--device"), 1)

    def test_redacts_coredevice_identifiers(self) -> None:
        text = "device A1B2C3D4-E5F6-7890-ABCD-EF1234567890 failed"
        self.assertEqual(ios_device.redact(text), "device <identifier> failed")

    def test_assert_alias_uses_agent_device_is_command(self) -> None:
        self.assertEqual(ios_device.FORWARDED_COMMANDS["assert"], "is")

    @mock.patch("ios_device.forward", return_value=0)
    def test_main_forwards_upstream_flags_without_separator(
        self, forwarded: mock.Mock
    ) -> None:
        result = ios_device.main(["snapshot", "-i", "--level", "digest"])
        self.assertEqual(result, 0)
        forwarded.assert_called_once()
        self.assertEqual(
            forwarded.call_args.args[1:],
            ("snapshot", ["-i", "--level", "digest"]),
        )

    def test_daemon_recovery_environment_does_not_require_signing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = ios_device.Config(
                device_selector="",
                team_id="",
                runner_bundle_id="",
                state_dir=root / "state",
                agent_device=root / "agent-device",
                signing_identity="",
            )
            with mock.patch.dict(os.environ, {}, clear=True):
                env = ios_device.daemon_environment(config)
        self.assertEqual(
            env["AGENT_DEVICE_STATE_DIR"], str(root / "state" / "agent-device")
        )
        self.assertNotIn("AGENT_DEVICE_IOS_TEAM_ID", env)

    @mock.patch("ios_device.runner_cache_available", return_value=True)
    @mock.patch(
        "ios_device.lock_state",
        return_value={"passcodeRequired": False, "unlockedSinceBoot": True},
    )
    @mock.patch("ios_device.discover_selected_device", return_value=fake_device())
    def test_common_doctor_is_device_shaped_and_minimized(
        self,
        _device: mock.Mock,
        _lock: mock.Mock,
        _cache: mock.Mock,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            checks = [ios_device.Check("device", "ok", "private device detail")]
            document = ios_device.common_doctor_document(config, checks)
        self.assertEqual(document["target"]["kind"], "device")
        self.assertEqual(document["states"]["connection"], "ready")
        self.assertNotIn("private device detail", json.dumps(document))
        self.assertNotIn("PRIVATE-DEVICE-ID", json.dumps(document))

    @mock.patch("ios_device.runner_cache_available", return_value=True)
    @mock.patch(
        "ios_device.lock_state",
        return_value={"passcodeRequired": True, "unlockedSinceBoot": False},
    )
    @mock.patch("ios_device.discover_selected_device", return_value=fake_device())
    def test_common_doctor_reports_passcoded_first_unlock_gate(
        self,
        _device: mock.Mock,
        _lock: mock.Mock,
        _cache: mock.Mock,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            document = ios_device.common_doctor_document(config, [])
        self.assertFalse(document["ready"])
        self.assertEqual(document["states"]["connection"], "ready")
        self.assertEqual(document["states"]["interaction"], "protected")
        self.assertEqual(document["states"]["runner"], "unavailable")
        self.assertEqual(
            document["extensions"]["interactionGate"],
            "manual_first_unlock_required",
        )

    @mock.patch("ios_device.runner_cache_available", return_value=True)
    @mock.patch("ios_device.lock_state", side_effect=ios_device.TestbedError("busy"))
    @mock.patch("ios_device.discover_selected_device", return_value=fake_device())
    def test_common_doctor_preserves_connection_when_lock_state_is_unavailable(
        self,
        _device: mock.Mock,
        _lock: mock.Mock,
        _cache: mock.Mock,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            document = ios_device.common_doctor_document(
                self.config(Path(directory)), []
            )
        self.assertFalse(document["ready"])
        self.assertEqual(document["states"]["connection"], "ready")
        self.assertEqual(document["states"]["interaction"], "unknown")
        self.assertEqual(
            document["extensions"]["interactionGate"], "unverified"
        )
        self.assertFalse(document["extensions"]["lockState"]["observed"])

    @mock.patch("ios_device.release_lease")
    @mock.patch("ios_device.acquire_lease")
    @mock.patch("ios_device.stop_daemon")
    @mock.patch("ios_device.devicectl_json", return_value={"result": {}})
    @mock.patch("ios_device.discover_selected_device", return_value=fake_device())
    @mock.patch(
        "ios_device.wait_for_reboot_effect",
        return_value=(
            fake_device(),
            {"passcodeRequired": False, "unlockedSinceBoot": True},
        ),
    )
    def test_reboot_observes_disconnect_and_reconnect_without_builtin_wait(
        self,
        wait: mock.Mock,
        _device: mock.Mock,
        devicectl: mock.Mock,
        _stop: mock.Mock,
        acquire: mock.Mock,
        _release: mock.Mock,
    ) -> None:
        acquire.return_value = ios_device.Lease(
            "token", 1, "controller", "command", "session", "now"
        )
        with tempfile.TemporaryDirectory() as directory:
            with redirect_stdout(io.StringIO()):
                result = ios_device.reboot_device(self.config(Path(directory)), 90)
        self.assertEqual(result, 0)
        self.assertNotIn("--wait-for-device", devicectl.call_args.args[0])
        self.assertIn("90", devicectl.call_args.args[0])
        wait.assert_called_once()

    @mock.patch("ios_device.release_lease")
    @mock.patch("ios_device.acquire_lease")
    @mock.patch("ios_device.stop_daemon")
    @mock.patch("ios_device.devicectl_json", return_value={"result": {}})
    @mock.patch("ios_device.discover_selected_device", return_value=fake_device())
    @mock.patch(
        "ios_device.wait_for_reboot_effect",
        return_value=(
            fake_device(),
            {"passcodeRequired": True, "unlockedSinceBoot": False},
        ),
    )
    def test_reboot_succeeds_with_passcoded_manual_first_unlock(
        self,
        _wait: mock.Mock,
        _device: mock.Mock,
        _devicectl: mock.Mock,
        _stop: mock.Mock,
        acquire: mock.Mock,
        _release: mock.Mock,
    ) -> None:
        acquire.return_value = ios_device.Lease(
            "token", 1, "controller", "command", "session", "now"
        )
        with tempfile.TemporaryDirectory() as directory:
            output = io.StringIO()
            with redirect_stdout(output):
                result = ios_device.reboot_device(
                    self.config(Path(directory)), 90
                )
        self.assertEqual(result, 0)
        self.assertIn("manual first unlock required", output.getvalue())

    @mock.patch(
        "ios_device.lock_state",
        return_value={"passcodeRequired": True, "unlockedSinceBoot": False},
    )
    @mock.patch("ios_device.discover_selected_device", return_value=fake_device())
    @mock.patch("ios_device.discover_listed_device")
    def test_reboot_effect_accepts_passcoded_manual_unlock_gate(
        self,
        listed: mock.Mock,
        _device: mock.Mock,
        _lock: mock.Mock,
    ) -> None:
        listed.side_effect = [ios_device.TestbedError("gone")]
        tick = iter((0.0, 0.1, 0.2))
        with tempfile.TemporaryDirectory() as directory:
            device, locked = ios_device.wait_for_reboot_effect(
                self.config(Path(directory)),
                "PRIVATE-DEVICE-ID",
                10,
                clock=lambda: next(tick),
                sleeper=lambda _seconds: None,
            )
        self.assertEqual(ios_device.device_identifier(device), "PRIVATE-DEVICE-ID")
        self.assertTrue(locked["passcodeRequired"])

    @mock.patch("ios_device.wait_for_pairing", return_value=fake_device())
    @mock.patch("ios_device.devicectl_json", return_value={"result": {}})
    @mock.patch(
        "ios_device.discoverable_devices",
        return_value=[
            fake_device(pairing="unpaired", transport="wired", tunnel="disconnected")
        ],
    )
    def test_pair_supports_unpaired_exact_device(
        self,
        _devices: mock.Mock,
        devicectl: mock.Mock,
        wait: mock.Mock,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with redirect_stdout(io.StringIO()):
                result = ios_device.pair_device(self.config(Path(directory)), 30)
        self.assertEqual(result, 0)
        self.assertEqual(devicectl.call_args.args[0][:2], ["manage", "pair"])
        wait.assert_called_once_with("PRIVATE-DEVICE-ID", 30)

    def test_pair_requires_explicit_device_selector(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = ios_device.Config(
                **{
                    **self.config(Path(directory)).__dict__,
                    "device_selector": "",
                }
            )
            with self.assertRaisesRegex(ios_device.TestbedError, "exact phone"):
                ios_device.pair_device(config, 30)

    def test_runner_cache_matches_version_team_and_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self.config(root)
            self.make_runner_cache(root)
            with mock.patch.object(ios_device.Path, "home", return_value=root):
                self.assertTrue(ios_device.runner_cache_available(config))

                wrong_team = ios_device.Config(
                    **{**config.__dict__, "team_id": "OTHERTEAM"}
                )
                self.assertFalse(ios_device.runner_cache_available(wrong_team))

    def test_personal_team_cache_refreshes_before_profile_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_runner_cache(root)
            config = ios_device.Config(
                **{**self.config(root).__dict__, "signing_profile": "personal_team"}
            )
            now = datetime(2026, 8, 11, tzinfo=timezone.utc)
            dates = (now - timedelta(days=5), now + timedelta(hours=20))
            with (
                mock.patch.object(ios_device.Path, "home", return_value=root),
                mock.patch(
                    "ios_device.provisioning_profile_dates", return_value=dates
                ),
            ):
                observed = ios_device.runner_cache_observation(config, now=now)
        self.assertTrue(observed["available"])
        self.assertEqual(observed["observedLifetime"], "short_lived")
        self.assertTrue(observed["refreshRecommended"])
        self.assertFalse(observed["declarationMismatch"])

    def test_expired_profile_makes_matching_cache_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_runner_cache(root)
            config = self.config(root)
            now = datetime(2026, 8, 11, tzinfo=timezone.utc)
            dates = (now - timedelta(days=8), now - timedelta(days=1))
            with (
                mock.patch.object(ios_device.Path, "home", return_value=root),
                mock.patch(
                    "ios_device.provisioning_profile_dates", return_value=dates
                ),
            ):
                observed = ios_device.runner_cache_observation(config, now=now)
        self.assertFalse(observed["available"])
        self.assertTrue(observed["expired"])
        self.assertTrue(observed["refreshRecommended"])

    def test_runner_refresh_removes_only_matching_derived_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            matching = self.make_runner_cache(root, name="cache-matching")
            other = self.make_runner_cache(
                root, team="OTHERTEAM", name="cache-unrelated"
            )
            with mock.patch.object(ios_device.Path, "home", return_value=root):
                removed = ios_device.refresh_matching_runner_cache(
                    self.config(root)
                )
            self.assertEqual(removed, 1)
            self.assertFalse(matching.exists())
            self.assertTrue(other.exists())

    def test_passcoded_state_becomes_ready_after_local_first_unlock(self) -> None:
        before = ios_device.interaction_observation(
            connected=True,
            locked={"passcodeRequired": True, "unlockedSinceBoot": False},
        )
        after = ios_device.interaction_observation(
            connected=True,
            locked={"passcodeRequired": False, "unlockedSinceBoot": True},
        )
        self.assertEqual(
            before, ("protected", False, "manual_first_unlock_required")
        )
        self.assertEqual(after, ("unlocked", True, "none_observed"))

    @mock.patch("ios_device.run_agent_json")
    def test_typed_capabilities_strip_provider_device_identity(
        self, run_json: mock.Mock
    ) -> None:
        run_json.return_value = (
            {
                "success": True,
                "data": {
                    "device": {
                        "platform": "ios",
                        "kind": "device",
                        "id": "PRIVATE-DEVICE-ID",
                        "name": "Private Phone",
                    },
                    "availableCommands": ["snapshot", "open"],
                },
            },
            12,
            "",
        )
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.provider_control_result(
                self.config(Path(directory)),
                "capabilities",
                ["capabilities"],
                observation=True,
            )
        rendered = json.dumps(result)
        self.assertTrue(result["accepted"])
        self.assertNotIn("PRIVATE-DEVICE-ID", rendered)
        self.assertNotIn("Private Phone", rendered)
        self.assertIn("semantic.snapshot", rendered)

    @mock.patch("ios_device.run_agent_json")
    def test_typed_provider_failure_omits_private_error_details(
        self, run_json: mock.Mock
    ) -> None:
        run_json.return_value = (
            {
                "success": False,
                "error": {
                    "code": "COMMAND_FAILED",
                    "message": "runner failed for iPhone on TEAM123",
                    "details": {
                        "deviceId": "PRIVATE-DEVICE-ID",
                        "logPath": "/private/controller/path",
                    },
                },
            },
            9,
            "",
        )
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.provider_control_result(
                self.config(Path(directory)),
                "semantic.snapshot",
                ["snapshot"],
                observation=True,
            )
        rendered = json.dumps(result)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["delivery"], "unknown")
        self.assertNotIn("PRIVATE-DEVICE-ID", rendered)
        self.assertNotIn("/private/controller/path", rendered)
        self.assertNotIn("TEAM123", rendered)
        self.assertNotIn("iPhone", result["message"])

    @mock.patch("ios_device.run_agent_json")
    def test_settled_semantic_change_confirms_effect(
        self, run_json: mock.Mock
    ) -> None:
        run_json.return_value = (
            {
                "success": True,
                "data": {
                    "settle": {
                        "settled": True,
                        "diff": {"summary": {"additions": 1, "removals": 0}},
                    }
                },
            },
            5,
            "",
        )
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.provider_control_result(
                self.config(Path(directory)),
                "semantic.press",
                ["press", "label=General", "--settle"],
            )
        self.assertEqual(result["delivery"], "confirmed")
        self.assertEqual(result["effect"], "confirmed")

    def test_url_validation_refuses_local_and_incomplete_urls(self) -> None:
        for value in ("file:///tmp/private", "https:///missing-host", "relative"):
            with self.subTest(value=value), self.assertRaises(
                ios_device.TestbedError
            ):
                ios_device.require_url({"url": value})

    def test_crash_report_path_refuses_absolute_and_traversal(self) -> None:
        for value in ("/Diagnostic/report.ips", "../report.ips", "report.bin"):
            with self.subTest(value=value), self.assertRaises(
                ios_device.TestbedError
            ):
                ios_device.require_crash_report_path({"source": value})

    @mock.patch("ios_device.installed_app_records")
    @mock.patch("ios_device.selected_device_name", return_value="iPhone")
    def test_application_list_projects_only_stable_development_fields(
        self, _selected: mock.Mock, records: mock.Mock
    ) -> None:
        records.return_value = [
            {
                "bundleIdentifier": "com.example.fixture",
                "name": "Fixture",
                "version": "1.2",
                "bundleVersion": "3",
                "builtByDeveloper": True,
                "removable": True,
                "defaultApp": False,
                "url": "file:///private/device/path/Fixture.app",
            }
        ]
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.application_list_result(
                self.config(Path(directory)), None
            )
        rendered = json.dumps(result)
        self.assertTrue(result["accepted"])
        self.assertNotIn("file:///private/device/path", rendered)
        self.assertEqual(
            result["data"]["applications"][0]["applicationId"],
            "com.example.fixture",
        )

    @mock.patch("ios_device.installed_app_records")
    @mock.patch("ios_device.selected_device_name", return_value="iPhone")
    def test_application_list_excludes_non_development_apps(
        self, _selected: mock.Mock, records: mock.Mock
    ) -> None:
        records.return_value = [
            {
                "bundleIdentifier": "com.example.store-app",
                "name": "Store App",
                "builtByDeveloper": False,
                "defaultApp": False,
                "removable": True,
            },
            {
                "bundleIdentifier": "com.apple.Preferences",
                "name": "Settings",
                "builtByDeveloper": True,
                "defaultApp": True,
                "removable": False,
            },
        ]
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.application_list_result(
                self.config(Path(directory)), None
            )
        self.assertEqual(result["data"]["applications"], [])

    @mock.patch("ios_device.devicectl_json", return_value={"result": {}})
    @mock.patch("ios_device.require_development_app")
    @mock.patch("ios_device.selected_device_name", return_value="iPhone")
    def test_open_url_reports_direct_payload_without_claiming_system_routing(
        self,
        _selected: mock.Mock,
        _application: mock.Mock,
        devicectl: mock.Mock,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.open_url_result(
                self.config(Path(directory)),
                "com.example.fixture",
                "https://example.test/path",
                True,
            )
        self.assertTrue(result["accepted"])
        self.assertEqual(result["delivery"], "confirmed")
        self.assertEqual(result["effect"], "unverifiable")
        self.assertFalse(result["data"]["systemRoutingObserved"])
        self.assertNotIn("https://example.test/path", json.dumps(result))
        devicectl.assert_called_once_with(
            [
                "device",
                "process",
                "launch",
                "--device",
                "iPhone",
                "--terminate-existing",
                "--payload-url",
                "https://example.test/path",
                "com.example.fixture",
            ]
        )

    @mock.patch("ios_device.devicectl_json", return_value={"result": {}})
    @mock.patch("ios_device.installed_app_records")
    @mock.patch("ios_device.selected_device_name", return_value="iPhone")
    def test_uninstall_confirms_inventory_absence(
        self,
        _selected: mock.Mock,
        records: mock.Mock,
        devicectl: mock.Mock,
    ) -> None:
        records.side_effect = [
            [
                {
                    "bundleIdentifier": "com.example.fixture",
                    "builtByDeveloper": True,
                    "defaultApp": False,
                    "removable": True,
                }
            ],
            [],
        ]
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.uninstall_result(
                self.config(Path(directory)), "com.example.fixture"
            )
        self.assertTrue(result["accepted"])
        self.assertEqual(result["effect"], "confirmed")
        self.assertTrue(result["data"]["absenceConfirmed"])
        devicectl.assert_called_once()

    @mock.patch("ios_device.crash_report_records")
    def test_crash_inventory_projects_bounded_coredevice_fields(
        self, records: mock.Mock
    ) -> None:
        records.return_value = [
            {
                "relativePath": "DiagnosticLogs/Fixture-2026.ips",
                "metadata": {
                    "size": 321,
                    "lastModDate": "2026-09-07T10:00:00Z",
                    "ownerUid": 501,
                },
                "resources": {
                    "isDirectory": False,
                    "isReadable": True,
                    "isWritable": False,
                },
            }
        ]
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.crash_list_result(
                self.config(Path(directory)), "fixture"
            )
        rendered = json.dumps(result)
        self.assertTrue(result["accepted"])
        self.assertEqual(result["data"]["reports"][0]["bytes"], 321)
        self.assertNotIn("ownerUid", rendered)
        self.assertNotIn("isWritable", rendered)

    def test_logs_require_a_transactional_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "ios_device.active_nested_lease", return_value=None
        ), self.assertRaisesRegex(ios_device.TestbedError, "session"):
            ios_device.log_start_result(self.config(Path(directory)))

    def test_system_logs_require_a_transactional_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory, mock.patch(
            "ios_device.active_nested_lease", return_value=None
        ), self.assertRaisesRegex(ios_device.TestbedError, "session"):
            ios_device.system_log_start_result(self.config(Path(directory)))

    @mock.patch("ios_device.run_agent_json")
    @mock.patch("ios_device.active_nested_lease", return_value=mock.Mock())
    def test_log_collection_writes_a_bounded_tail(
        self, _lease: mock.Mock, run_json: mock.Mock
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self.config(root)
            source = config.agent_state_dir / "sessions" / "fixture.log"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"first line\nsecond line\nthird line\n")
            output = root / "collected.log"
            run_json.return_value = (
                {"success": True, "data": {"path": str(source), "stopped": True}},
                2,
                "",
            )
            result = ios_device.log_collect_result(
                config, str(output), len(b"second line\nthird line\n")
            )
            payload = output.read_bytes()
        self.assertTrue(result["accepted"])
        self.assertTrue(result["data"]["truncated"])
        self.assertLessEqual(
            result["data"]["bytes"], len(b"second line\nthird line\n")
        )
        self.assertTrue(payload.endswith(b"third line\n"))

    @mock.patch("ios_device.run_agent_json")
    @mock.patch("ios_device.active_nested_lease", return_value=mock.Mock())
    def test_log_collection_requires_confirmed_stop(
        self, _lease: mock.Mock, run_json: mock.Mock
    ) -> None:
        run_json.return_value = (
            {"success": True, "data": {"stopped": False}},
            2,
            "",
        )
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.log_collect_result(
                self.config(Path(directory)),
                str(Path(directory) / "collected.log"),
                1024,
            )
        self.assertFalse(result["accepted"])
        self.assertEqual(result["effect"], "unknown")

    def test_copy_failure_is_generic(self) -> None:
        result = ios_device.coredevice_copy_failure("application.copy_to", 0)
        self.assertFalse(result["accepted"])
        self.assertNotIn("/private/", json.dumps(result))

    def test_container_paths_refuse_traversal(self) -> None:
        with self.assertRaises(ios_device.TestbedError):
            ios_device.require_remote_container_path(
                {"source": "/Documents/../private"}, "source"
            )

    def test_system_log_worker_keeps_only_bounded_tail(self) -> None:
        chunks: deque[bytes] = deque()
        total = system_log_worker.append_bounded(
            chunks, 0, b"first", 8
        )
        total = system_log_worker.append_bounded(
            chunks, total, b"-second", 8
        )
        self.assertEqual(total, 8)
        self.assertEqual(b"".join(chunks), b"t-second")

    def test_bounded_tail_preserves_raced_existing_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.log"
            destination = root / "destination.log"
            source.write_bytes(b"new diagnostic")
            destination.write_bytes(b"existing artifact")
            with self.assertRaises(ios_device.TestbedError):
                ios_device.write_bounded_tail(source, destination, 1024)
            self.assertEqual(destination.read_bytes(), b"existing artifact")

    @mock.patch("ios_device.stop_daemon")
    @mock.patch("ios_device.provider_control_result")
    @mock.patch("ios_device.refresh_matching_runner_cache", return_value=1)
    @mock.patch(
        "ios_device.runner_cache_observation",
        return_value={"refreshRecommended": True},
    )
    def test_personal_team_prepare_refreshes_before_health_check(
        self,
        _observation: mock.Mock,
        refresh: mock.Mock,
        provider: mock.Mock,
        _stop: mock.Mock,
    ) -> None:
        provider.return_value = {"accepted": True}
        with tempfile.TemporaryDirectory() as directory:
            config = ios_device.Config(
                **{
                    **self.config(Path(directory)).__dict__,
                    "signing_profile": "personal_team",
                }
            )
            result = ios_device.execute_control_request(
                config, {"operation": "runner.prepare", "refresh": False}
            )
        self.assertTrue(result["accepted"])
        refresh.assert_called_once_with(config)
        provider.assert_called_once()

    def test_invalid_signing_profile_is_rejected(self) -> None:
        with self.assertRaisesRegex(ios_device.TestbedError, "SIGNING_PROFILE"):
            ios_device.load_config(
                {"IOS_DEVICE_TESTBED_SIGNING_PROFILE": "free-ish"}
            )

    @mock.patch("ios_device.app_data_container_accessible", return_value=True)
    @mock.patch("ios_device.installed_app_records", return_value=[])
    def test_require_development_app_falls_back_to_container_when_inventory_empty(
        self, records: mock.Mock, container: mock.Mock
    ) -> None:
        record = ios_device.require_development_app("iPhone", "com.example.fixture")
        self.assertEqual(record["bundleIdentifier"], "com.example.fixture")
        self.assertTrue(record["builtByDeveloper"])
        self.assertFalse(record["defaultApp"])
        self.assertTrue(record["_inventoryFallback"])
        self.assertEqual(records.call_count, 2)
        container.assert_called_once_with("iPhone", "com.example.fixture")

    @mock.patch("ios_device.app_data_container_accessible", return_value=True)
    @mock.patch("ios_device.installed_app_records")
    def test_require_development_app_does_not_fallback_when_inventory_nonempty(
        self, records: mock.Mock, container: mock.Mock
    ) -> None:
        records.side_effect = [
            [],
            [{"bundleIdentifier": "com.apple.Preferences", "defaultApp": True}],
        ]
        with self.assertRaisesRegex(
            ios_device.TestbedError, "not installed"
        ):
            ios_device.require_development_app("iPhone", "com.example.missing")
        container.assert_not_called()

    @mock.patch("ios_device.app_data_container_accessible", return_value=False)
    @mock.patch("ios_device.installed_app_records", return_value=[])
    def test_require_development_app_rejects_inaccessible_bundle_when_inventory_empty(
        self, _records: mock.Mock, container: mock.Mock
    ) -> None:
        with self.assertRaisesRegex(
            ios_device.TestbedError, "not installed"
        ):
            ios_device.require_development_app("iPhone", "com.apple.Preferences")
        container.assert_called_once_with("iPhone", "com.apple.Preferences")

    @mock.patch("ios_device.devicectl_json", return_value={"result": {}})
    @mock.patch(
        "ios_device.app_data_container_accessible", side_effect=[True, False]
    )
    @mock.patch("ios_device.installed_app_records", return_value=[])
    @mock.patch("ios_device.selected_device_name", return_value="iPhone")
    def test_uninstall_confirms_container_absence_when_inventory_empty(
        self,
        _selected: mock.Mock,
        _records: mock.Mock,
        container: mock.Mock,
        devicectl: mock.Mock,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.uninstall_result(
                self.config(Path(directory)), "com.example.fixture"
            )
        self.assertTrue(result["accepted"])
        self.assertEqual(result["effect"], "confirmed")
        self.assertTrue(result["data"]["absenceConfirmed"])
        self.assertEqual(container.call_count, 2)
        devicectl.assert_called_once()

    @mock.patch(
        "ios_device.devicectl_json",
        side_effect=ios_device.TestbedError(
            "failed for com.example.fixture https://example.test/secret"
        ),
    )
    @mock.patch("ios_device.require_development_app")
    @mock.patch("ios_device.selected_device_name", return_value="iPhone")
    def test_open_url_failure_redacts_application_and_url(
        self,
        _selected: mock.Mock,
        _application: mock.Mock,
        _devicectl: mock.Mock,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.open_url_result(
                self.config(Path(directory)),
                "com.example.fixture",
                "https://example.test/secret",
                False,
            )
        rendered = json.dumps(result)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["errorCode"], "coredevice_open_url_failed")
        self.assertNotIn("com.example.fixture", rendered)
        self.assertNotIn("https://example.test/secret", rendered)

    @mock.patch("ios_device.devicectl_json")
    @mock.patch("ios_device.require_development_app")
    @mock.patch("ios_device.app_inventory_empty", return_value=True)
    @mock.patch("ios_device.selected_device_name", return_value="iPhone")
    @mock.patch("ios_device.run_agent_json")
    def test_terminate_control_falls_back_to_coredevice_when_inventory_empty(
        self,
        run_json: mock.Mock,
        _selected: mock.Mock,
        _empty: mock.Mock,
        _require: mock.Mock,
        devicectl: mock.Mock,
    ) -> None:
        run_json.return_value = (
            {
                "success": False,
                "error": {
                    "code": "APP_NOT_INSTALLED",
                    "message": "No iOS device app found",
                },
            },
            5,
            "",
        )
        devicectl.side_effect = [
            {"result": {"process": {"processIdentifier": 4321}}},
            {"result": {}},
        ]
        with tempfile.TemporaryDirectory() as directory:
            result = ios_device.terminate_control_result(
                self.config(Path(directory)), "com.example.fixture"
            )
        self.assertTrue(result["accepted"])
        self.assertTrue(result["fallbackUsed"])
        self.assertEqual(result["effect"], "confirmed")
        self.assertEqual(devicectl.call_count, 2)
        self.assertEqual(
            devicectl.call_args_list[0].args[0],
            [
                "device",
                "process",
                "launch",
                "--device",
                "iPhone",
                "--terminate-existing",
                "--no-activate",
                "--start-stopped",
                "com.example.fixture",
            ],
        )
        self.assertEqual(
            devicectl.call_args_list[1].args[0],
            [
                "device",
                "process",
                "terminate",
                "--device",
                "iPhone",
                "--pid",
                "4321",
                "--kill",
            ],
        )

    @mock.patch("ios_device.coredevice_terminate_app")
    @mock.patch("ios_device.require_development_app")
    @mock.patch("ios_device.app_inventory_empty", return_value=True)
    @mock.patch("ios_device.selected_device_name", return_value="iPhone")
    @mock.patch("ios_device.run_capture")
    def test_terminate_forwarded_falls_back_to_coredevice_when_inventory_empty(
        self,
        capture: mock.Mock,
        _selected: mock.Mock,
        _empty: mock.Mock,
        require: mock.Mock,
        terminate: mock.Mock,
    ) -> None:
        capture.return_value = mock.Mock(
            returncode=1,
            stdout="",
            stderr="APP_NOT_INSTALLED: No iOS device app found for com.example.fixture",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self.config(root)
            config.agent_device.touch()
            with redirect_stdout(io.StringIO()) as out:
                code = ios_device.terminate_forwarded(config, "com.example.fixture")
        self.assertEqual(code, 0)
        self.assertIn("Terminated com.example.fixture", out.getvalue())
        require.assert_called_once_with("iPhone", "com.example.fixture")
        terminate.assert_called_once_with("iPhone", "com.example.fixture")


class LeaseTests(unittest.TestCase):
    def config(self, root: Path) -> ios_device.Config:
        return ios_device.Config(
            device_selector="iPhone",
            team_id="TEAM123",
            runner_bundle_id="com.example.runner",
            state_dir=root,
            agent_device=root / "agent-device",
            signing_identity="Apple Development",
        )

    def test_lease_is_private_and_released_by_token_owner(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            lease = ios_device.acquire_lease(config, mode="test")
            mode = stat.S_IMODE(config.lease_path.stat().st_mode)
            if os.name != "nt":
                self.assertEqual(mode, 0o600)
            ios_device.release_lease(config, lease)
            self.assertFalse(config.lease_path.exists())

    def test_live_lease_is_not_stolen(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            lease = ios_device.acquire_lease(config, mode="first")
            self.addCleanup(ios_device.release_lease, config, lease)
            with self.assertRaisesRegex(ios_device.TestbedError, "leased by"):
                ios_device.acquire_lease(config, mode="second", alive=lambda _pid: True)

    def test_stale_same_controller_lease_is_recovered(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            first = ios_device.acquire_lease(config, mode="first")
            cleaned: list[bool] = []
            second = ios_device.acquire_lease(
                config,
                mode="second",
                alive=lambda _pid: False,
                stale_cleanup=lambda: cleaned.append(True),
            )
            self.assertNotEqual(first.token, second.token)
            self.assertEqual(cleaned, [True])
            ios_device.release_lease(config, second)

    def test_nested_token_must_match_journal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = self.config(Path(directory))
            lease = ios_device.acquire_lease(config, mode="test")
            self.addCleanup(ios_device.release_lease, config, lease)
            with mock.patch.dict(
                os.environ, {"IOS_DEVICE_TESTBED_LEASE_TOKEN": "wrong"}
            ), self.assertRaisesRegex(ios_device.TestbedError, "does not match"):
                ios_device.active_nested_lease(config)


if __name__ == "__main__":
    unittest.main()
