from __future__ import annotations

import argparse
import contextlib
import io
import itertools
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import quest
import quest_metrics


def setUpModule() -> None:
    patch = mock.patch.dict(os.environ, {"MC_ADB_NO_FLEET": "1"})
    patch.start()
    unittest.addModuleCleanup(patch.stop)


# Sanitized excerpt of `dumpsys vrpowermanager` on Horizon OS 210.
VR_POWER_TEMPLATE = """Virtual proximity state: {virtual}
isAutosleepDisabled: false
AutoSleepTime: 120000 ms
isHotplugEnabled: true
ActiveDonDetector: prox
Force standby: false
State: {state}
Device idle state: Not idle
MountWakeLock count: {mount}
UnmountedWakeLock count: 0
ForceUnmountedWakeLock count: 0
ProxDonDetector:
  Enabled: {detector}
  LastEvent: null
Event log:
  00:00:00.000 (1.00s ago) - setVirtualProxState({virtual})
"""


def completed(
    argv: list[str], returncode: int = 0, stdout: object = "", stderr: str = ""
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


class HorizonClient:
    """A Quest double whose vrpowermanager follows Horizon OS 210 behavior."""

    adb_server = None

    def __init__(self, *, honor_release: bool = True) -> None:
        self.adb = "adb"
        self.honor_release = honor_release
        self.virtual = "DISABLED"
        self.state = "STANDBY"
        self.awake = False
        self.proximity = "0"
        self.settings: dict[tuple[str, str], str] = {}
        self.remote_files: dict[str, str] = {}
        self.commands: list[tuple[str, ...]] = []
        self.shell_results: dict[tuple[str, ...], subprocess.CompletedProcess] = {}
        self.run_results: dict[tuple[str, ...], subprocess.CompletedProcess] = {}
        self.texts: dict[tuple[str, ...], str] = {}

    def vr_power_text(self) -> str:
        return VR_POWER_TEMPLATE.format(
            virtual=self.virtual,
            state=self.state,
            mount=1 if self.virtual == "CLOSE" else 0,
            detector="false" if self.virtual in {"CLOSE", "FAR"} else "true",
        )

    def shell_text(self, serial: str, argv: list[str], **_kwargs: object) -> str:
        key = tuple(argv)
        if key in self.texts:
            return self.texts[key]
        if argv[:2] == ["settings", "get"]:
            return self.settings.get((argv[2], argv[3]), "null")
        if argv == ["getprop", "sys.boot_completed"]:
            return "1"
        if argv == ["getprop", "debug.oculus.disableProximity"]:
            return self.proximity
        if argv[:2] == ["getprop", "ro.product.manufacturer"]:
            return "Oculus"
        if argv[:2] == ["getprop", "ro.product.model"]:
            return "Quest 3"
        if argv == ["dumpsys", "vrpowermanager"]:
            return self.vr_power_text()
        if argv == ["dumpsys", "power"]:
            return f"mWakefulness={'Awake' if self.awake else 'Asleep'}"
        if argv == ["dumpsys", "battery"]:
            return "USB powered: true\nlevel: 90\n"
        return ""

    def shell(
        self, serial: str, argv: list[str], *, check: bool = True, **_kwargs: object
    ) -> subprocess.CompletedProcess:
        self.commands.append(tuple(argv))
        key = tuple(argv)
        if key in self.shell_results:
            return self.shell_results[key]
        stdout = ""
        returncode = 0
        if argv[:2] == ["am", "broadcast"]:
            action = argv[3]
            if action == quest.PROX_CLOSE_ACTION:
                self.virtual, self.state = "CLOSE", "HEADSET_MOUNTED"
            elif action == quest.PROX_RELEASE_ACTION and self.honor_release:
                self.virtual = "DISABLED"
                self.state = "HEADSET_UNMOUNTED" if self.awake else "STANDBY"
        elif argv == ["input", "keyevent", "KEYCODE_WAKEUP"]:
            self.awake = True
        elif argv == ["input", "keyevent", "KEYCODE_SLEEP"]:
            self.awake, self.state = False, "STANDBY"
        elif argv[:2] == ["setprop", "debug.oculus.disableProximity"]:
            self.proximity = argv[2]
        elif argv[:2] == ["settings", "put"]:
            self.settings[(argv[2], argv[3])] = argv[4]
        elif argv[:2] == ["settings", "delete"]:
            self.settings.pop((argv[2], argv[3]), None)
        elif argv[0] == "cat":
            if argv[1] in self.remote_files:
                stdout = self.remote_files[argv[1]]
            else:
                returncode = 1
        elif argv[0] == "mv":
            self.remote_files[argv[2]] = self.remote_files.pop(argv[1])
        elif argv[:2] == ["rm", "-f"]:
            self.remote_files.pop(argv[2], None)
        if check and returncode:
            raise subprocess.CalledProcessError(returncode, argv)
        return completed(argv, returncode, stdout)

    def run(
        self, argv: list[str], *, serial: str | None = None, check: bool = True,
        **_kwargs: object,
    ) -> subprocess.CompletedProcess:
        self.commands.append(tuple(argv))
        key = tuple(argv)
        if key in self.run_results:
            return self.run_results[key]
        if argv[0] == "push":
            self.remote_files[argv[2]] = Path(argv[1]).read_text(encoding="utf-8")
        if argv[:1] == ["get-devpath"]:
            return completed(argv, stdout="usb:1-1\n")
        return completed(argv)


def lease(client: HorizonClient) -> dict:
    return quest.begin_lease(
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
class ProximityTests(unittest.TestCase):
    def test_parses_horizon_vr_power_dump(self, _controller: mock.Mock) -> None:
        client = HorizonClient()
        client.virtual, client.state = "CLOSE", "STANDBY"
        result = quest.parse_vr_power(client.vr_power_text())
        self.assertTrue(result["available"])
        self.assertEqual(result["virtual_proximity"], "CLOSE")
        self.assertEqual(result["state"], "STANDBY")
        self.assertEqual(result["mount_wake_locks"], 1)
        self.assertFalse(result["physical_detector_enabled"])
        self.assertFalse(
            quest.parse_vr_power("Can't find service: vrpowermanager")["available"]
        )

    def test_lease_end_releases_virtual_proximity(self, _controller: mock.Mock) -> None:
        client = HorizonClient()
        journal = lease(client)
        self.assertEqual(client.virtual, "CLOSE")
        self.assertEqual(client.state, "HEADSET_MOUNTED")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(quest.restore_journal(client, "QUEST123", journal))  # type: ignore[arg-type]
        self.assertEqual(client.virtual, "DISABLED")
        self.assertEqual(client.state, "STANDBY")
        self.assertEqual(client.proximity, "0")
        self.assertIn(
            ("am", "broadcast", "-a", quest.PROX_RELEASE_ACTION), client.commands
        )
        self.assertNotIn(
            ("am", "broadcast", "-a", quest.LEGACY_PROX_OPEN_ACTION), client.commands
        )
        release = client.commands.index(
            ("am", "broadcast", "-a", quest.PROX_RELEASE_ACTION)
        )
        sleep = client.commands.index(("input", "keyevent", "KEYCODE_SLEEP"))
        self.assertLess(release, sleep)
        self.assertNotIn(quest.REMOTE_JOURNAL, client.remote_files)

    @mock.patch("quest.time.sleep")
    @mock.patch("quest.time.monotonic", side_effect=itertools.count(0.0, 10.0))
    def test_unreleased_virtual_proximity_retains_journal(
        self, _monotonic: mock.Mock, _sleep: mock.Mock, _controller: mock.Mock
    ) -> None:
        client = HorizonClient(honor_release=False)
        journal = lease(client)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            ok = quest.restore_journal(client, "QUEST123", journal)  # type: ignore[arg-type]
        self.assertFalse(ok)
        self.assertIn(quest.REMOTE_JOURNAL, client.remote_files)
        self.assertIn(
            ("am", "broadcast", "-a", quest.LEGACY_PROX_OPEN_ACTION), client.commands
        )
        self.assertIn("vrpowermanager reports CLOSE", stderr.getvalue())

    def test_doctor_reports_forced_virtual_proximity(self, _controller: mock.Mock) -> None:
        client = HorizonClient()
        client.virtual = "CLOSE"
        payload, ok = quest.doctor_payload(client, "QUEST123")  # type: ignore[arg-type]
        check = next(item for item in payload["checks"] if item["name"] == "proximity")
        self.assertTrue(ok)
        self.assertEqual(check["status"], "warn")
        self.assertIn("virtual proximity=CLOSE", check["detail"])
        document = quest.common_doctor_document(payload, ok)
        self.assertTrue(document["extensions"]["proximityOverride"])
        self.assertEqual(document["extensions"]["virtualProximity"], "CLOSE")

    @mock.patch("quest.pid_is_alive", return_value=False)
    def test_stale_journal_does_not_excuse_forced_proximity(
        self, _alive: mock.Mock, _controller: mock.Mock
    ) -> None:
        client = HorizonClient()
        lease(client)
        payload, _ok = quest.doctor_payload(client, "QUEST123")  # type: ignore[arg-type]
        check = next(item for item in payload["checks"] if item["name"] == "proximity")
        self.assertEqual(check["status"], "warn")

    def test_doctor_passes_released_proximity(self, _controller: mock.Mock) -> None:
        client = HorizonClient()
        payload, _ok = quest.doctor_payload(client, "QUEST123")  # type: ignore[arg-type]
        check = next(item for item in payload["checks"] if item["name"] == "proximity")
        self.assertEqual(check["status"], "ok")
        self.assertIn("virtual proximity=DISABLED", check["detail"])

    def test_sleep_command_releases_then_sleeps(self, _controller: mock.Mock) -> None:
        client = HorizonClient()
        client.virtual, client.state, client.awake = "CLOSE", "HEADSET_MOUNTED", True
        with mock.patch("quest.AdbClient", return_value=client), mock.patch(
            "quest.resolve_serial", return_value="QUEST123"
        ):
            self.assertEqual(quest.main(["sleep"]), 0)
        self.assertEqual(client.virtual, "DISABLED")
        self.assertFalse(client.awake)


def launch_args(**overrides: object) -> argparse.Namespace:
    values = {
        "package": "com.example.game",
        "component": None,
        "action": None,
        "data": None,
        "category": [],
        "string_extra": [],
        "wait": False,
        "timeout": 60,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


class LaunchTests(unittest.TestCase):
    def test_wait_resolves_launcher_and_quotes_extras(self) -> None:
        client = HorizonClient()
        resolve = (
            "cmd", "package", "resolve-activity", "--brief",
            "-a", "android.intent.action.MAIN",
            "-c", "android.intent.category.LAUNCHER", "com.example.game",
        )
        client.shell_results[resolve] = completed(
            list(resolve),
            stdout="priority=0 preferredOrder=0\ncom.example.game/android.app.NativeActivity\n",
        )
        expected = (
            "am", "start", "-W", "-n", "com.example.game/android.app.NativeActivity",
            "--es", "scene", "'two words; rm -rf x'",
        )
        client.shell_results[expected] = completed(
            list(expected), stdout="Status: ok\nLaunchState: COLD\nComplete\n"
        )
        with contextlib.redirect_stdout(io.StringIO()):
            code = quest.launch_app(
                client,  # type: ignore[arg-type]
                "QUEST123",
                launch_args(wait=True, string_extra=["scene=two words; rm -rf x"]),
            )
        self.assertEqual(code, 0)
        self.assertIn(expected, client.commands)
        self.assertFalse(any(command[0] == "monkey" for command in client.commands))

    def test_unresolved_wait_refuses_instead_of_monkey(self) -> None:
        client = HorizonClient()
        with self.assertRaisesRegex(quest.TestbedError, "--component"):
            quest.launch_app(client, "QUEST123", launch_args(wait=True))  # type: ignore[arg-type]
        self.assertFalse(any(command[0] == "monkey" for command in client.commands))

    def test_unresolved_plain_launch_falls_back_to_monkey(self) -> None:
        client = HorizonClient()
        with contextlib.redirect_stderr(io.StringIO()):
            quest.launch_app(client, "QUEST123", launch_args())  # type: ignore[arg-type]
        self.assertEqual(client.commands[-1][0], "monkey")

    def test_am_start_error_output_fails(self) -> None:
        self.assertTrue(quest.am_start_failed("Error: Activity class does not exist"))
        self.assertTrue(quest.am_start_failed("Status: timeout\n"))
        self.assertFalse(
            quest.am_start_failed("Warning: Activity not started\nStatus: ok\n")
        )


class ShellTimeoutTests(unittest.TestCase):
    def test_timeout_wraps_command_and_reports_expiry(self) -> None:
        client = HorizonClient()
        argv = quest.build_parser().parse_args(
            ["shell", "--timeout", "2", "--", "sleep", "30;", "echo", "done"]
        )
        bounded = (
            "timeout", "-k", "2", "2", "sh", "-c", "'sleep 30; echo done'",
        )
        client.shell_results[bounded] = completed(list(bounded), returncode=124)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.assertEqual(quest.run_shell(client, "QUEST123", argv), 124)  # type: ignore[arg-type]
        self.assertIn(bounded, client.commands)
        self.assertIn("exceeded 2s", stderr.getvalue())

    def test_controller_deadline_returns_124(self) -> None:
        client = mock.Mock()
        client.shell.side_effect = subprocess.TimeoutExpired(["adb"], 9)
        argv = quest.build_parser().parse_args(["shell", "--timeout", "1", "true"])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(quest.run_shell(client, "QUEST123", argv), 124)
        self.assertEqual(client.shell.call_args.kwargs["timeout"], 8)

    def test_timeout_requires_command(self) -> None:
        argv = quest.build_parser().parse_args(["shell", "--timeout", "1"])
        with self.assertRaisesRegex(quest.TestbedError, "explicit command"):
            quest.run_shell(HorizonClient(), "QUEST123", argv)  # type: ignore[arg-type]


class LogcatTests(unittest.TestCase):
    def args(self, output: str | None, *extra: str) -> argparse.Namespace:
        argv = ["logcat"] + ([output] if output else []) + list(extra)
        return quest.build_parser().parse_args(argv)

    def test_package_filters_by_uid_without_pid(self) -> None:
        client = HorizonClient()
        client.texts[("cmd", "package", "list", "packages", "-U", "com.example.game")] = (
            "package:com.example.game.helper uid:10300\n"
            "package:com.example.game uid:10205\n"
        )
        lines = "".join(f"line {index}\n" for index in range(10)).encode()
        client.run_results[("logcat", "-d", "--uid=10205")] = completed(
            [], stdout=lines
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "log.txt"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
                io.StringIO()
            ):
                code = quest.save_logcat(
                    client,  # type: ignore[arg-type]
                    "QUEST123",
                    self.args(str(output), "--package", "com.example.game", "--lines", "3"),
                )
            self.assertEqual(code, 0)
            self.assertEqual(output.read_text(), "line 7\nline 8\nline 9\n")

    def test_uninstalled_package_refuses_unfiltered_log(self) -> None:
        client = HorizonClient()
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "log.txt"
            with self.assertRaisesRegex(quest.TestbedError, "not installed"):
                quest.save_logcat(
                    client,  # type: ignore[arg-type]
                    "QUEST123",
                    self.args(str(output), "--package", "com.example.missing"),
                )
            self.assertFalse(output.exists())

    def test_relative_since_uses_device_clock_and_clear(self) -> None:
        client = HorizonClient()
        client.texts[("date", "+%s.%N")] = "1000.500000000"
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "log.txt"
            with contextlib.redirect_stdout(io.StringIO()):
                quest.save_logcat(
                    client,  # type: ignore[arg-type]
                    "QUEST123",
                    self.args(str(output), "--since", "90s", "--tag", "VrApi", "--clear"),
                )
        self.assertIn(
            ("logcat", "-d", "-t", "910.500", "VrApi:V", "*:S"), client.commands
        )
        self.assertEqual(client.commands[-1], ("logcat", "-c"))

    def test_clear_alone_and_absolute_since(self) -> None:
        client = HorizonClient()
        self.assertEqual(
            quest.save_logcat(client, "QUEST123", self.args(None, "--clear")), 0  # type: ignore[arg-type]
        )
        self.assertEqual(client.commands, [("logcat", "-c")])
        self.assertEqual(
            quest.parse_since("12-01 04:00:00.000", None), "12-01 04:00:00.000"
        )
        with self.assertRaises(quest.TestbedError):
            quest.save_logcat(client, "QUEST123", self.args(None))  # type: ignore[arg-type]


def raw_frame(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    pixel = bytes([*rgb, 255])
    return struct.pack("<IIII", width, height, 1, 0) + pixel * (width * height)


class ScreenshotTests(unittest.TestCase):
    def capture(
        self, client: HorizonClient, *extra: str
    ) -> tuple[int, str, Path]:
        temporary = tempfile.mkdtemp()
        output = Path(temporary) / "shot.png"
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            code = quest.take_screenshot(
                client,  # type: ignore[arg-type]
                "QUEST123",
                str(output),
                display_id=None,
                allow_black="--allow-black" in extra,
            )
        return code, stderr.getvalue(), output

    def test_unmounted_black_frame_fails_with_horizon_diagnosis(self) -> None:
        client = HorizonClient()
        client.awake, client.virtual, client.state = True, "FAR", "HEADSET_UNMOUNTED"
        client.run_results[("exec-out", "screencap")] = completed(
            [], stdout=raw_frame(4, 2, (0, 0, 0))
        )
        code, stderr, output = self.capture(client)
        self.assertEqual(code, quest.BLACK_SCREENSHOT_EXIT)
        self.assertIn("HEADSET_UNMOUNTED", stderr)
        self.assertIn("prox_close", stderr)
        self.assertTrue(output.read_bytes().startswith(b"\x89PNG"))
        code, stderr, _output = self.capture(client, "--allow-black")
        self.assertEqual(code, 0)
        self.assertIn("warning", stderr)

    def test_mounted_content_passes(self) -> None:
        client = HorizonClient()
        client.awake, client.virtual, client.state = True, "CLOSE", "HEADSET_MOUNTED"
        client.run_results[("exec-out", "screencap")] = completed(
            [], stdout=raw_frame(4, 2, (10, 20, 30))
        )
        code, stderr, _output = self.capture(client)
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")

    def test_asleep_empty_capture_explains_wake(self) -> None:
        client = HorizonClient()
        client.run_results[("exec-out", "screencap")] = completed([], stdout=b"")
        client.run_results[("exec-out", "screencap", "-p")] = completed([], stdout=b"")
        with self.assertRaisesRegex(quest.TestbedError, "asleep"):
            self.capture(client)


THERMAL_SAMPLE = """Thermal Status: 0
Cached temperatures:
\tTemperature{mValue=43.61, mType=0, mName=cpuss-0, mStatus=0}
\tTemperature{mValue=44.25, mType=0, mName=cpu-1-1-0, mStatus=0}
\tTemperature{mValue=40.448, mType=1, mName=gpuss-5, mStatus=0}
\tTemperature{mValue=0.0, mType=6, mName=bcl-lvl0, mStatus=0}
\tTemperature{mValue=38.08, mType=3, mName=soc-usr, mStatus=0}
Current temperatures from HAL:
\tTemperature{mValue=31.9, mType=2, mName=batt-virt-usr, mStatus=0}
"""
VRAPI_SAMPLE = (
    "--------- beginning of main\n"
    "12-01 04:00:54.000 19297 19568 I VrApi   : FPS=72/72,Prd=40ms,Tear=0,"
    "Stale=0,CPU4/GPU=2/4,1382/640MHz,App=11.36ms,CPU&GPU=17.18ms,GPU%=0.89,"
    "CPU%=0.19(W0.24),Temp=27.0C/0.0C,Free=3794MB,LCnt=1(DR72,LM0)\n"
    "12-01 04:00:55.000 19297 19568 I VrApi   : FPS=71/72,Prd=39ms,Tear=0,"
    "Stale=1,App=11.42ms,GPU%=0.90\n"
)


class MetricsTests(unittest.TestCase):
    def test_parsers_extract_thermal_gpu_cpu_and_vrapi(self) -> None:
        thermal = quest_metrics.parse_thermal(THERMAL_SAMPLE)
        self.assertEqual(thermal["status"], 0)
        self.assertEqual(thermal["max_celsius_by_type"]["cpu"], 44.25)
        self.assertEqual(thermal["max_celsius_by_type"]["battery"], 31.9)
        self.assertNotIn("bcl", json.dumps(thermal["max_celsius_by_type"]))
        gpu = quest_metrics.parse_gpu(
            quest_metrics.parse_marked_values(
                "gpuclk=640000000\nmax_gpuclk=640000000\n"
                "gpu_busy_percentage=88 %\ntemp=57736\nthermal_pwrlevel=\n"
            )
        )
        self.assertEqual(
            (gpu["clock_mhz"], gpu["busy_percent"], gpu["temp_celsius"]),
            (640, 88, 57.7),
        )
        self.assertEqual(gpu["missing"], ["thermal_pwrlevel"])
        cpu = quest_metrics.parse_cpu(
            quest_metrics.parse_marked_values("cpu0=1382400 1382400\ncpu10=\ncpu2=1920000 2361600\n")
        )
        self.assertEqual([core["cpu"] for core in cpu["cores"]], [0, 2, 10])
        self.assertEqual(cpu["cores"][1]["max_mhz"], 2362)
        vrapi = quest_metrics.parse_vrapi(VRAPI_SAMPLE, limit=1)
        self.assertEqual(vrapi["latest"]["FPS"], "71/72")
        self.assertEqual(vrapi["latest"]["Stale"], "1")
        self.assertEqual(
            quest_metrics.parse_vrapi(VRAPI_SAMPLE, limit=2)["recent"][0][:18],
            "12-01 04:00:54.000",
        )
        first = quest_metrics.parse_vrapi(VRAPI_SAMPLE.rsplit("12-01 04:00:55", 1)[0])
        self.assertEqual(first["latest"]["LCnt"], "1(DR72,LM0)")
        self.assertEqual(first["latest"]["CPU%"], "0.19(W0.24)")
        self.assertEqual(len(vrapi["recent"]), 1)

    def test_collect_never_fails_on_missing_or_hung_probes(self) -> None:
        client = mock.Mock()

        def shell_text(_serial: str, argv: list[str], **_kwargs: object) -> str:
            if argv[:2] == ["dumpsys", "thermalservice"]:
                raise subprocess.TimeoutExpired(argv, 15)
            if argv[:1] == ["logcat"]:
                raise OSError("adb vanished")
            return ""

        client.shell_text.side_effect = shell_text
        metrics = quest_metrics.collect_metrics(
            client,
            "QUEST123",
            vr_power=lambda: {"available": False},
            parse_battery=quest.parse_battery,
            parse_wake_state=quest.parse_wake_state,
        )
        for name in ("thermal", "gpu", "cpu", "vrapi", "battery"):
            self.assertFalse(metrics[name]["available"], name)
        self.assertEqual(metrics["thermal"]["reason"], "probe timed out")
        self.assertIn("unavailable", quest_metrics.metrics_text(metrics))
        self.assertNotIn("QUEST123", json.dumps(metrics))


if __name__ == "__main__":
    unittest.main()
