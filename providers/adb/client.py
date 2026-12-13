"""Dependency-free ADB discovery and transport shared by Android-family targets."""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from functools import cached_property
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from typing import Any, Callable, Sequence, TYPE_CHECKING

if TYPE_CHECKING:
    from .fleet import RemoteHost


class AdbError(RuntimeError):
    """ADB is unavailable or cannot satisfy a transport operation."""


@dataclass(frozen=True)
class AdbDevice:
    serial: str
    state: str
    attributes: dict[str, str]


def parse_devices(output: str) -> list[AdbDevice]:
    """Parse the device rows shared by adb devices -l and host:devices-l."""
    devices: list[AdbDevice] = []
    for raw_line in output.replace("\r", "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("*") or line == "List of devices attached":
            continue
        fields = line.split()
        if len(fields) < 2:
            continue
        attributes: dict[str, str] = {}
        for field in fields[2:]:
            if ":" in field:
                key, value = field.split(":", 1)
                attributes[key] = value
        devices.append(AdbDevice(fields[0], fields[1], attributes))
    return devices


def describe_adb_server(server: dict[str, str | None]) -> str:
    if server["host_id"]:
        return f"remote host {server['host_id']!r} ({server['socket']})"
    return f"configured socket ({server['socket']})"


def find_adb(
    explicit: str | None = None,
    *,
    environment_variable: str | None = None,
) -> str:
    candidates: list[Path] = []
    configured = explicit
    if not configured and environment_variable:
        configured = os.environ.get(environment_variable)
    if configured:
        candidates.append(Path(configured).expanduser())
    path_adb = shutil.which("adb")
    if path_adb:
        candidates.append(Path(path_adb))
    for variable in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        value = os.environ.get(variable)
        if value:
            candidates.append(Path(value).expanduser() / "platform-tools" / "adb")
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(
            Path(local_app_data) / "Android" / "Sdk" / "platform-tools" / "adb.exe"
        )
    candidates.extend(
        [
            Path.home() / "Android" / "Sdk" / "platform-tools" / "adb",
            Path.home() / "Library" / "Android" / "sdk" / "platform-tools" / "adb",
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    setting = f" or set {environment_variable}" if environment_variable else ""
    raise AdbError(
        f"adb was not found; install Android SDK Platform Tools{setting}"
    )


class AdbClient:
    def __init__(
        self,
        adb_path: str | None = None,
        *,
        serial: str | None = None,
        adb_environment_variable: str | None = None,
        server_socket: str | None = None,
        remote_host_id: str | None = None,
    ) -> None:
        self.adb = find_adb(
            adb_path, environment_variable=adb_environment_variable
        )
        self.requested_serial = serial
        server_address = os.environ.get("ANDROID_ADB_SERVER_ADDRESS")
        server_port = os.environ.get("ANDROID_ADB_SERVER_PORT")
        self.server_socket = (
            server_socket
            or os.environ.get("ADB_SERVER_SOCKET")
            or os.environ.get("MC_ADB_SERVER_SOCKET")
            or None
        )
        if not self.server_socket and server_address:
            self.server_socket = f"tcp:{server_address}:{server_port or '5037'}"
        self.explicit_server_socket = bool(self.server_socket or server_port)
        self.remote_host_id = remote_host_id or None
        labeled_socket = os.environ.get("MC_ADB_REMOTE_HOST_SOCKET")
        if self.server_socket and self.server_socket == labeled_socket:
            self.remote_host_id = self.remote_host_id or os.environ.get("MC_ADB_REMOTE_HOST") or None

    @cached_property
    def local_protocol_version(self) -> int | None:
        try:
            result = self.run(["version"], timeout=2)
        except (OSError, subprocess.SubprocessError):
            return None
        match = re.search(
            r"^Android Debug Bridge version 1\.0\.([0-9]{1,5})[ \t]*$",
            result.stdout,
            re.MULTILINE,
        )
        return int(match[1]) if match else None

    @property
    def adb_server(self) -> dict[str, str | None] | None:
        if self.server_socket:
            return {"host_id": self.remote_host_id, "socket": self.server_socket}
        return None

    def adb_environment(self) -> dict[str, str]:
        environment = os.environ.copy()
        environment.pop("MC_ADB_REMOTE_HOST", None)
        environment.pop("MC_ADB_REMOTE_HOST_SOCKET", None)
        if self.server_socket:
            environment["ADB_SERVER_SOCKET"] = self.server_socket
            if self.remote_host_id:
                environment["MC_ADB_REMOTE_HOST"] = self.remote_host_id
                environment["MC_ADB_REMOTE_HOST_SOCKET"] = self.server_socket
        return environment

    @property
    def debugging_prompt(self) -> str:
        if not self.server_socket:
            return "this controller's USB debugging RSA prompt"
        if self.remote_host_id:
            return f"the USB debugging RSA prompt for USB host {self.remote_host_id!r}"
        return "the USB host's debugging RSA prompt"

    def bind_remote(self, host_id: str, socket_spec: str) -> None:
        if self.explicit_server_socket:
            raise AdbError("cannot replace an explicitly configured ADB server socket")
        self.server_socket = socket_spec
        self.remote_host_id = host_id

    def discover_serial(self, serial: str) -> AdbDevice | None:
        from .fleet import find_remote_serial, load_remote_hosts

        if self.explicit_server_socket:
            return None
        hosts = load_remote_hosts()
        if not hosts or self.local_protocol_version is None:
            return None
        match = find_remote_serial(serial, hosts, expected_version=self.local_protocol_version)
        if match is None:
            return None
        host, device = match
        self.bind_remote(host.id, host.socket)
        return device

    def discover_remote_devices(self) -> list[tuple[RemoteHost, AdbDevice]]:
        from .fleet import list_remote_devices, load_remote_hosts

        if self.explicit_server_socket:
            return []
        hosts = load_remote_hosts()
        if not hosts or self.local_protocol_version is None:
            return []
        return list_remote_devices(hosts, expected_version=self.local_protocol_version)

    def matching_remote_devices(
        self,
        matches: Callable[[AdbClient, AdbDevice], bool],
        *,
        remote_devices: Sequence[tuple[RemoteHost, AdbDevice]] | None = None,
    ) -> list[tuple[RemoteHost, AdbDevice]]:
        discovered = (
            self.discover_remote_devices()
            if remote_devices is None
            else list(remote_devices)
        )
        candidates = []
        for host, device in discovered:
            if device.state != "device":
                continue
            # Profile checks can run shell commands without changing the caller's route.
            probe = copy(self)
            probe.bind_remote(host.id, host.socket)
            try:
                if matches(probe, device):
                    candidates.append((host, device))
            except (OSError, subprocess.SubprocessError):
                continue
        return candidates

    def run(
        self,
        argv: Sequence[str],
        *,
        serial: str | None = None,
        check: bool = True,
        capture: bool = True,
        text: bool = True,
        input_data: str | bytes | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[Any]:
        command = [self.adb]
        if serial:
            command.extend(["-s", serial])
        command.extend(argv)
        return subprocess.run(
            command,
            check=check,
            capture_output=capture,
            text=text,
            stdin=subprocess.DEVNULL if input_data is None else None,
            input=input_data,
            timeout=timeout,
            env=self.adb_environment() if self.server_socket else None,
        )

    def shell(
        self,
        serial: str,
        argv: Sequence[str],
        *,
        check: bool = True,
        capture: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return self.run(
            ["shell", *argv],
            serial=serial,
            check=check,
            capture=capture,
            text=True,
            timeout=timeout,
        )

    def shell_text(
        self,
        serial: str,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout: float | None = None,
    ) -> str:
        return self.shell(
            serial, argv, check=check, timeout=timeout
        ).stdout.replace("\r", "").strip()

    def devices(self) -> list[AdbDevice]:
        result = self.run(["devices", "-l"])
        return parse_devices(result.stdout)


def parse_battery(text: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "level": None,
        "status": None,
        "ac_powered": False,
        "usb_powered": False,
        "wireless_powered": False,
        "dock_powered": False,
    }
    keys = {
        "AC powered": "ac_powered",
        "USB powered": "usb_powered",
        "Wireless powered": "wireless_powered",
        "Dock powered": "dock_powered",
    }
    for raw_line in text.replace("\r", "").splitlines():
        line = raw_line.strip()
        if line.startswith("level:"):
            value = line.split(":", 1)[1].strip()
            result["level"] = int(value) if value.isdecimal() else None
        elif line.startswith("status:"):
            value = line.split(":", 1)[1].strip()
            result["status"] = int(value) if value.isdecimal() else None
        else:
            for label, key in keys.items():
                if line.startswith(label + ":"):
                    result[key] = line.split(":", 1)[1].strip().lower() == "true"
    result["powered"] = any(
        result[key]
        for key in ("ac_powered", "usb_powered", "wireless_powered", "dock_powered")
    )
    return result


def parse_wake_state(text: str) -> str:
    patterns = (
        r"mWakefulness=([A-Za-z]+)",
        r"Wakefulness:\s*([A-Za-z]+)",
        r"Display Power:\s*state=([A-Za-z]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        value = match.group(1).lower()
        if value in {"awake", "on"}:
            return "awake"
        if value in {"asleep", "off"}:
            return "asleep"
        if value in {"dozing", "doze"}:
            return "dozing"
        return value
    return "unknown"


def parse_resolved_component(text: str) -> str | None:
    """Return the component from `cmd package resolve-activity --brief`."""

    for line in reversed(text.replace("\r", "").splitlines()):
        candidate = line.strip()
        if re.fullmatch(r"[A-Za-z0-9_.]+/[A-Za-z0-9_.$]+", candidate):
            return candidate
    return None


def resolve_launcher_component(
    client: AdbClient, serial: str, package: str, *, timeout: float | None = 30
) -> str | None:
    """Resolve the MAIN/LAUNCHER activity of one exact package, if any."""

    for argv in (
        [
            "cmd", "package", "resolve-activity", "--brief",
            "-a", "android.intent.action.MAIN",
            "-c", "android.intent.category.LAUNCHER",
            package,
        ],
        ["cmd", "package", "resolve-activity", "--brief", package],
    ):
        result = client.shell(serial, argv, check=False, timeout=timeout)
        if result.returncode == 0:
            component = parse_resolved_component(result.stdout or "")
            if component and component.split("/", 1)[0] == package:
                return component
    return None


SHELL_TIMEOUT_EXIT = 124
SHELL_TIMEOUT_GRACE_SECONDS = 2


def bounded_shell_argv(command: Sequence[str], seconds: float) -> list[str]:
    """Wrap one `adb shell` command line in a device-side `timeout`.

    `adb shell` joins its arguments with spaces and the device shell parses
    the result, so the joined command line runs under `sh -c` as one quoted
    script. Shell operators in it stay under the same deadline. The device
    sends TERM at the deadline and KILL after a short grace period; toybox
    `timeout` then exits 124. Callers should also bound the local adb client
    slightly longer so a wedged transport cannot hang them.
    """

    if seconds <= 0:
        raise ValueError("shell timeout must be positive")
    script = " ".join(command)
    if not script.strip():
        raise ValueError("a bounded shell requires a command")
    return [
        "timeout",
        "-k",
        str(SHELL_TIMEOUT_GRACE_SECONDS),
        f"{seconds:g}",
        "sh",
        "-c",
        shlex.quote(script),
    ]


def run_bounded_shell(
    client: AdbClient,
    serial: str,
    command: Sequence[str],
    seconds: float,
    *,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a shell command with device-side and controller-side deadlines.

    Returns exit status 124 when either deadline expires.
    """

    argv = bounded_shell_argv(command, seconds)
    local_deadline = seconds + SHELL_TIMEOUT_GRACE_SECONDS + 5
    try:
        return client.shell(
            serial, argv, check=False, capture=capture, timeout=local_deadline
        )
    except subprocess.TimeoutExpired as error:
        stdout = error.stdout if isinstance(error.stdout, str) else ""
        return subprocess.CompletedProcess(
            argv, SHELL_TIMEOUT_EXIT, stdout, "controller-side timeout expired"
        )
