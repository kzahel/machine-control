#!/usr/bin/env python3
"""Project-neutral ADB lifecycle and transport for Meta Quest testbeds."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Any, Sequence


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

import quest_metrics  # noqa: E402
from providers.adb import (  # noqa: E402
    AdbClient as SharedAdbClient,
    AdbDevice,
    AdbError,
    CaptureError,
    capture_screen,
    describe_adb_server,
    parse_battery,
    parse_wake_state,
    SHELL_TIMEOUT_EXIT,
    resolve_launcher_component,
    run_bounded_shell,
)


REMOTE_JOURNAL = "/data/local/tmp/quest-testbed-session.json"
JOURNAL_SCHEMA = "quest-testbed.session.v1"
WIRELESS_SCHEMA = "quest-testbed.wireless.v1"
WIRELESS_PORT = 5555
PRIVATE_IPV4_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
DEFAULT_MIN_BATTERY = 15
QUEST_FEATURES = {
    "oculus.hardware.standalone_vr",
    "oculus.software.xrsp",
}
MANAGED_SETTINGS = (
    ("global", "stay_on_while_plugged_in", "3"),
    ("secure", "skip_launch_check_requires_controllers_enabled", "1"),
    ("global", "require_controllers_for_vr_apps", "0"),
)
# Undocumented Horizon OS VR power-manager broadcasts. `prox_close` forces a
# virtual "mounted" state; `automation_disable` releases the virtual override
# and returns control to the physical proximity sensor. Horizon OS 210
# (UP1A.231005.007.A1) registers no receiver for the older `prox_open`; it is
# sent only as a legacy fallback when `automation_disable` has no effect.
PROX_CLOSE_ACTION = "com.oculus.vrpowermanager.prox_close"
PROX_RELEASE_ACTION = "com.oculus.vrpowermanager.automation_disable"
LEGACY_PROX_OPEN_ACTION = "com.oculus.vrpowermanager.prox_open"
FORCED_PROXIMITY_STATES = {"CLOSE", "FAR"}
BLACK_SCREENSHOT_EXIT = 3
VR_MOUNTED_STATE = "HEADSET_MOUNTED"
KNOWN_DIALOG_PATTERNS = (
    "com.oculus.panelapp.settings",
    "OculusLinkAvailableDialogActivity",
    "com.meta.link.ui.dialogs",
    "LaunchCheckControllerRequiredDialogActivity",
)


class TestbedError(RuntimeError):
    """An expected configuration, validation, or device-operation failure."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def controller_name() -> str:
    return socket.gethostname().lower().rstrip(".") or "unknown-controller"


def state_root() -> Path:
    override = os.environ.get("QUEST_TESTBED_STATE_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "quest-testbed"
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg).expanduser() / "quest-testbed"
    return Path.home() / ".local" / "state" / "quest-testbed"


def sanitize_serial(serial: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", serial)


def wireless_state_path(usb_serial: str) -> Path:
    digest = hashlib.sha256(usb_serial.encode("utf-8")).hexdigest()[:24]
    return state_root() / "wireless" / f"{digest}.json"


def parse_wireless_endpoint(value: Any) -> tuple[str, int]:
    if not isinstance(value, str):
        raise TestbedError("recorded Quest wireless endpoint is invalid")
    host, separator, port_text = value.rpartition(":")
    if not separator or not port_text.isdecimal():
        raise TestbedError("recorded Quest wireless endpoint is invalid")
    try:
        address = ipaddress.ip_address(host)
    except ValueError as error:
        raise TestbedError("recorded Quest wireless endpoint is invalid") from error
    port = int(port_text)
    if not isinstance(address, ipaddress.IPv4Address) or not 1 <= port <= 65535:
        raise TestbedError("recorded Quest wireless endpoint is invalid")
    return str(address), port


def read_wireless_state(usb_serial: str) -> dict[str, Any] | None:
    path = wireless_state_path(usb_serial)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as error:
        raise TestbedError(f"cannot read Quest wireless state: {error}") from error
    if (
        not isinstance(value, dict)
        or value.get("schema") != WIRELESS_SCHEMA
        or value.get("usbSerial") != usb_serial
        or not isinstance(value.get("deviceIdentity"), str)
    ):
        raise TestbedError("recorded Quest wireless state is invalid")
    parse_wireless_endpoint(value.get("endpoint"))
    return value


def write_wireless_state(usb_serial: str, value: dict[str, Any]) -> None:
    path = wireless_state_path(usb_serial)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.stem}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def delete_wireless_state(usb_serial: str) -> None:
    wireless_state_path(usb_serial).unlink(missing_ok=True)


def pid_is_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class AdbClient(SharedAdbClient):
    def __init__(self, adb_path: str | None = None, serial: str | None = None) -> None:
        requested = (
            serial
            or os.environ.get("QUEST_TESTBED_SERIAL")
            or os.environ.get("ANDROID_SERIAL")
        )
        try:
            super().__init__(
                adb_path,
                serial=requested,
                adb_environment_variable="QUEST_TESTBED_ADB",
            )
        except AdbError as error:
            raise TestbedError(str(error)) from error
        self.configured_serial = requested

    def quest_like(self, device: AdbDevice) -> bool:
        summary = " ".join(
            [
                device.attributes.get("product", ""),
                device.attributes.get("model", ""),
                device.attributes.get("device", ""),
            ]
        )
        if re.search(r"oculus|meta|quest", summary, re.IGNORECASE):
            return True
        timeout = 2 if self.server_socket else None
        manufacturer = self.shell_text(
            device.serial, ["getprop", "ro.product.manufacturer"], check=False, timeout=timeout
        )
        model = self.shell_text(
            device.serial, ["getprop", "ro.product.model"], check=False, timeout=timeout
        )
        if re.search(r"oculus|meta|quest", f"{manufacturer} {model}", re.IGNORECASE):
            return True
        features = self.shell_text(
            device.serial, ["pm", "list", "features"], check=False, timeout=timeout
        )
        return any(feature in features for feature in QUEST_FEATURES)

    def select_quest(self) -> str:
        devices = self.devices()
        by_serial = {device.serial: device for device in devices}
        if self.requested_serial:
            device = by_serial.get(self.requested_serial)
            if device is None and not self.explicit_server_socket:
                device = self.discover_serial(self.requested_serial)
            if device is None:
                recorded = read_wireless_state(self.requested_serial)
                if recorded:
                    endpoint = str(recorded["endpoint"])
                    result = self.run(["connect", endpoint], check=False)
                    devices = self.devices()
                    device = {item.serial: item for item in devices}.get(endpoint)
                    if result.returncode != 0 or not device:
                        raise TestbedError(
                            "requested Quest USB transport is absent and its recorded "
                            "wireless endpoint is unavailable; reconnect USB and run "
                            "wireless enable after a headset reboot"
                        )
                    if device.state != "device":
                        message = "recorded Quest wireless endpoint is not authorized"
                        if device.state == "unauthorized":
                            message += f"; {self.authorization_hint()}"
                        raise TestbedError(message)
                    identity = self.shell_text(
                        endpoint, ["getprop", "ro.serialno"], check=False
                    )
                    if not identity or identity != recorded["deviceIdentity"]:
                        raise TestbedError(
                            "recorded Quest wireless endpoint identity changed; refusing"
                        )
                    if not self.quest_like(device):
                        raise TestbedError(
                            "recorded wireless endpoint is not recognized as a Quest"
                        )
                    return endpoint
                raise TestbedError(
                    f"requested Quest {self.requested_serial!r} is not connected"
                )
            if device.state != "device":
                if device.state == "unauthorized":
                    raise TestbedError(
                        f"Quest {device.serial} is unauthorized; {self.authorization_hint()}"
                    )
                raise TestbedError(
                    f"requested Quest {device.serial!r} is in ADB state {device.state!r}"
                )
            if not self.quest_like(device):
                raise TestbedError(
                    f"requested Android device {device.serial!r} is not recognized as a Quest"
                )
            return device.serial

        candidates = [
            device
            for device in devices
            if device.state == "device"
            and not device.serial.startswith("emulator-")
            and self.quest_like(device)
        ]
        if len(candidates) == 1:
            return candidates[0].serial
        if len(candidates) > 1:
            serials = ", ".join(device.serial for device in candidates)
            raise TestbedError(
                f"multiple Quest headsets are connected ({serials}); pass --serial"
            )
        unauthorized = [device.serial for device in devices if device.state == "unauthorized"]
        if unauthorized:
            serials = ", ".join(unauthorized)
            raise TestbedError(
                f"attached Android device(s) are unauthorized: {serials}; {self.authorization_hint()}"
            )
        if not self.explicit_server_socket:
            remote_devices = self.discover_remote_devices()
            remote = self.matching_remote_devices(
                lambda client, device: (
                    not device.serial.startswith("emulator-") and client.quest_like(device)
                ),
                remote_devices=remote_devices,
            )
            if len(remote) == 1:
                host, device = remote[0]
                self.bind_remote(host.id, host.socket)
                return device.serial
            if len(remote) > 1:
                serials = ", ".join(device.serial for _, device in remote)
                raise TestbedError(
                    f"multiple remote Quest headsets are connected ({serials}); pass --serial"
                )
            remote_unauthorized = [
                f"{device.serial} on remote host {host.id!r} ({host.socket})"
                for host, device in remote_devices
                if device.state == "unauthorized" and not device.serial.startswith("emulator-")
            ]
            if remote_unauthorized:
                details = ", ".join(remote_unauthorized)
                raise TestbedError(
                    f"remote Android device(s) are unauthorized: {details}; "
                    "put on the headset, accept the USB debugging RSA prompt for that USB host, "
                    "and select Always allow"
                )
        raise TestbedError("no attached, authorized Quest headset was found")

    def authorization_hint(self) -> str:
        return (
            f"put on the headset, accept {self.debugging_prompt}, "
            "and select Always allow"
        )


def read_setting(client: AdbClient, serial: str, namespace: str, name: str) -> dict[str, Any]:
    value = client.shell_text(
        serial, ["settings", "get", namespace, name], check=False
    )
    if not value or value == "null":
        return {"present": False, "value": None}
    return {"present": True, "value": value}


def restore_setting(
    client: AdbClient, serial: str, namespace: str, name: str, saved: dict[str, Any]
) -> bool:
    if saved.get("present"):
        argv = ["settings", "put", namespace, name, str(saved.get("value", ""))]
    else:
        argv = ["settings", "delete", namespace, name]
    return client.shell(serial, argv, check=False).returncode == 0


def read_remote_journal(client: AdbClient, serial: str) -> dict[str, Any] | None:
    result = client.shell(serial, ["cat", REMOTE_JOURNAL], check=False)
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise TestbedError(
            f"Quest recovery journal is invalid; inspect {REMOTE_JOURNAL}: {error}"
        ) from error
    if not isinstance(value, dict) or value.get("schema") != JOURNAL_SCHEMA:
        raise TestbedError(
            f"Quest recovery journal has an unsupported schema at {REMOTE_JOURNAL}"
        )
    return value


def write_remote_journal(client: AdbClient, serial: str, journal: dict[str, Any]) -> None:
    token = journal["token"]
    temporary_remote = f"{REMOTE_JOURNAL}.{token}.tmp"
    with tempfile.TemporaryDirectory(prefix="quest-testbed-") as temporary:
        path = Path(temporary) / "session.json"
        path.write_text(json.dumps(journal, indent=2) + "\n", encoding="utf-8")
        client.run(["push", str(path), temporary_remote], serial=serial)
    try:
        client.shell(serial, ["mv", temporary_remote, REMOTE_JOURNAL])
    except BaseException:
        client.shell(serial, ["rm", "-f", temporary_remote], check=False)
        raise


def delete_remote_journal(client: AdbClient, serial: str) -> bool:
    return (
        client.shell(serial, ["rm", "-f", REMOTE_JOURNAL], check=False).returncode
        == 0
    )


def journal_owner_active(journal: dict[str, Any]) -> bool:
    return (
        journal.get("controller") == controller_name()
        and journal.get("mode") in {"session", "external"}
        and pid_is_alive(journal.get("owner_pid"))
    )


class LocalLock:
    def __init__(self, serial: str, token: str) -> None:
        self.path = state_root() / "locks" / f"{sanitize_serial(serial)}.lock"
        self.owner_path = self.path / "owner.json"
        self.token = token
        self.acquired = False

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.path.mkdir()
        except FileExistsError:
            owner: dict[str, Any] = {}
            try:
                owner = json.loads(self.owner_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
            if owner.get("controller") == controller_name() and pid_is_alive(
                owner.get("pid")
            ):
                raise TestbedError(
                    f"Quest is already leased by local pid {owner.get('pid')}"
                )
            try:
                self.owner_path.unlink(missing_ok=True)
                self.path.rmdir()
                self.path.mkdir()
            except OSError as error:
                raise TestbedError(
                    f"cannot recover stale local Quest lock {self.path}: {error}"
                ) from error
        self.owner_path.write_text(
            json.dumps(
                {
                    "schema": "quest-testbed.local-lock.v1",
                    "controller": controller_name(),
                    "pid": os.getpid(),
                    "token": self.token,
                    "created_at": utc_now(),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        self.acquired = True

    def release(self) -> None:
        if not self.acquired:
            return
        try:
            owner = json.loads(self.owner_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            owner = {}
        if owner.get("token") == self.token:
            self.owner_path.unlink(missing_ok=True)
            try:
                self.path.rmdir()
            except OSError:
                pass
        self.acquired = False


def parse_vr_power(text: str) -> dict[str, Any]:
    """Parse the capability-probed fields of `dumpsys vrpowermanager`."""

    def field(pattern: str) -> str | None:
        match = re.search(pattern, text, re.MULTILINE)
        return match.group(1) if match else None

    def count(name: str) -> int | None:
        value = field(rf"^\s*{name} count:\s*(\d+)")
        return int(value) if value is not None else None

    detector = field(r"^\s*ProxDonDetector:\s*\n\s+Enabled:\s*(true|false)")
    result: dict[str, Any] = {
        "virtual_proximity": field(r"^\s*Virtual proximity state:\s*([A-Z_]+)"),
        "state": field(r"^\s*State:\s*([A-Z_]+)"),
        "mount_wake_locks": count("MountWakeLock"),
        "force_unmounted_wake_locks": count("ForceUnmountedWakeLock"),
        "physical_detector_enabled": (
            None if detector is None else detector == "true"
        ),
    }
    result["available"] = (
        result["virtual_proximity"] is not None or result["state"] is not None
    )
    return result


def read_vr_power(client: AdbClient, serial: str) -> dict[str, Any]:
    try:
        text = client.shell_text(
            serial, ["dumpsys", "vrpowermanager"], check=False
        )
    except (OSError, subprocess.SubprocessError):
        text = ""
    return parse_vr_power(text)


def proximity_forced(vr_power: dict[str, Any]) -> bool:
    return bool(vr_power.get("available")) and (
        vr_power.get("virtual_proximity") in FORCED_PROXIMITY_STATES
    )


def describe_vr_power(vr_power: dict[str, Any]) -> str:
    if not vr_power.get("available"):
        return "unavailable"
    return (
        f"{vr_power.get('virtual_proximity') or 'unknown'} "
        f"({vr_power.get('state') or 'unknown state'})"
    )


def broadcast(client: AdbClient, serial: str, action: str) -> bool:
    return (
        client.shell(
            serial, ["am", "broadcast", "-a", action], check=False
        ).returncode
        == 0
    )


def wait_for_vr_power(
    client: AdbClient,
    serial: str,
    predicate: Any,
    *,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Poll vrpowermanager until `predicate` holds, it is absent, or timeout."""

    deadline = time.monotonic() + timeout
    while True:
        vr_power = read_vr_power(client, serial)
        if not vr_power["available"] or predicate(vr_power):
            return vr_power
        if time.monotonic() >= deadline:
            return vr_power
        time.sleep(0.25)


def release_proximity(client: AdbClient, serial: str) -> tuple[bool, dict[str, Any]]:
    """Clear every proximity override and verify where Horizon OS reports it.

    Returns whether the override is verifiably released (or the vendor
    service is absent, in which case the property reset is the best effort),
    and the final observed vrpowermanager state.
    """

    property_ok = (
        client.shell(
            serial, ["setprop", "debug.oculus.disableProximity", "0"], check=False
        ).returncode
        == 0
    )
    broadcast(client, serial, PROX_RELEASE_ACTION)
    released = lambda value: not proximity_forced(value)
    vr_power = wait_for_vr_power(client, serial, released)
    if proximity_forced(vr_power):
        broadcast(client, serial, LEGACY_PROX_OPEN_ACTION)
        vr_power = wait_for_vr_power(client, serial, released)
    return property_ok and not proximity_forced(vr_power), vr_power


def device_status(client: AdbClient, serial: str) -> dict[str, Any]:
    getprop = lambda name: client.shell_text(serial, ["getprop", name], check=False)
    boot_completed = getprop("sys.boot_completed") == "1"
    power_text = client.shell_text(serial, ["dumpsys", "power"], check=False)
    wake_state = parse_wake_state(power_text)
    state = wake_state if boot_completed else "booting"
    battery = parse_battery(
        client.shell_text(serial, ["dumpsys", "battery"], check=False)
    )
    journal = read_remote_journal(client, serial)
    status = {
        "serial": serial,
        "state": state,
        "boot_completed": boot_completed,
        "manufacturer": getprop("ro.product.manufacturer") or "unknown",
        "model": getprop("ro.product.model") or "unknown",
        "product": getprop("ro.product.name") or "unknown",
        "api": getprop("ro.build.version.sdk") or "unknown",
        "abi": getprop("ro.product.cpu.abi") or "unknown",
        "transport": adb_transport_kind(client, serial),
        "battery": battery,
        "proximity_override": getprop("debug.oculus.disableProximity") or "0",
        "vr_power": read_vr_power(client, serial),
        "settings": {
            f"{namespace}/{name}": read_setting(client, serial, namespace, name)
            for namespace, name, _value in MANAGED_SETTINGS
        },
        "journal": journal,
    }

    server = client.adb_server
    if server:
        status["adb_server"] = server
    return status


def battery_guard(status: dict[str, Any], minimum: int) -> None:
    battery = status["battery"]
    level = battery.get("level")
    if isinstance(level, int) and level < minimum and not battery.get("powered"):
        raise TestbedError(
            f"Quest battery is {level}% and not charging; refusing to keep it awake "
            f"below the {minimum}% safety threshold"
        )


def dismiss_dialogs(client: AdbClient, serial: str) -> None:
    dump = client.shell_text(
        serial, ["dumpsys", "activity", "activities"], check=False
    )
    task_ids: set[str] = set()
    for line in dump.splitlines():
        if not any(pattern in line for pattern in KNOWN_DIALOG_PATTERNS):
            continue
        for pattern in (r"Task\{[^#]*#(\d+)", r"\st(\d+)\}"):
            match = re.search(pattern, line)
            if match:
                task_ids.add(match.group(1))
    for task_id in sorted(task_ids):
        client.shell(serial, ["am", "stack", "remove", task_id], check=False)
    client.shell(serial, ["input", "keyevent", "KEYCODE_BACK"], check=False)
    client.shell(serial, ["input", "keyevent", "KEYCODE_ESCAPE"], check=False)


def normalize_reverse(value: str) -> tuple[str, str]:
    if "=" not in value:
        raise TestbedError(
            f"reverse mapping {value!r} must use LOCAL=REMOTE, for example "
            "tcp:9757=tcp:9757"
        )
    local, remote = value.split("=", 1)
    if not local or not remote:
        raise TestbedError(f"invalid reverse mapping: {value!r}")
    return local, remote


def new_journal(
    client: AdbClient,
    serial: str,
    *,
    mode: str,
    owner_pid: int,
    stop_packages: list[str],
    reverses: list[tuple[str, str]],
    sleep_on_end: bool,
) -> dict[str, Any]:
    return {
        "schema": JOURNAL_SCHEMA,
        "token": uuid.uuid4().hex,
        "controller": controller_name(),
        "owner_pid": owner_pid,
        "mode": mode,
        "started_at": utc_now(),
        "serial": serial,
        "sleep_on_end": sleep_on_end,
        "stop_packages": stop_packages,
        "reverses": [{"local": local, "remote": remote} for local, remote in reverses],
        "settings": {
            f"{namespace}/{name}": read_setting(client, serial, namespace, name)
            for namespace, name, _value in MANAGED_SETTINGS
        },
        "observed_proximity_override": client.shell_text(
            serial, ["getprop", "debug.oculus.disableProximity"], check=False
        )
        or "0",
        "observed_vr_power": {
            key: value
            for key, value in read_vr_power(client, serial).items()
            if key in {"available", "virtual_proximity", "state"}
        },
    }


def restore_journal(
    client: AdbClient,
    serial: str,
    journal: dict[str, Any],
    *,
    keep_awake: bool = False,
) -> bool:
    warnings: list[str] = []
    for package in journal.get("stop_packages", []):
        result = client.shell(serial, ["am", "force-stop", str(package)], check=False)
        if result.returncode != 0:
            warnings.append(f"could not stop package {package}")
    for mapping in journal.get("reverses", []):
        local = mapping.get("local") if isinstance(mapping, dict) else None
        if local:
            result = client.run(
                ["reverse", "--remove", str(local)], serial=serial, check=False
            )
            if result.returncode != 0:
                warnings.append(f"could not remove adb reverse {local}")

    critical_ok = True
    saved_settings = journal.get("settings", {})
    for namespace, name, _value in MANAGED_SETTINGS:
        key = f"{namespace}/{name}"
        saved = saved_settings.get(key)
        if not isinstance(saved, dict):
            warnings.append(f"journal omitted saved setting {key}")
            critical_ok = False
            continue
        if not restore_setting(client, serial, namespace, name, saved):
            warnings.append(f"could not restore Android setting {key}")
            critical_ok = False

    # These are debug overrides, not user preferences. Always normalize them
    # to the safe behavior so an old script or interrupted run cannot preserve
    # a forced-near state indefinitely.
    released, vr_power = release_proximity(client, serial)
    if not released:
        warnings.append(
            "could not release the Quest proximity override; vrpowermanager "
            f"reports {describe_vr_power(vr_power)}"
        )
        critical_ok = False
    if journal.get("sleep_on_end", True) and not keep_awake:
        if (
            client.shell(
                serial, ["input", "keyevent", "KEYCODE_SLEEP"], check=False
            ).returncode
            != 0
        ):
            warnings.append("could not send KEYCODE_SLEEP")
            critical_ok = False
    client.shell(
        serial,
        ["setprop", "debug.oculus.disableProximity", "0"],
        check=False,
    )

    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if critical_ok:
        if not delete_remote_journal(client, serial):
            print(
                f"warning: restored the Quest but could not clear {REMOTE_JOURNAL}",
                file=sys.stderr,
            )
            return False
        return True
    print(
        f"warning: Quest cleanup is incomplete; recovery journal retained at {REMOTE_JOURNAL}",
        file=sys.stderr,
    )
    return False


def begin_lease(
    client: AdbClient,
    serial: str,
    *,
    mode: str,
    owner_pid: int,
    stop_packages: list[str],
    reverses: list[tuple[str, str]],
    min_battery: int,
    sleep_on_end: bool,
    wake: bool,
    disable_proximity: bool,
    should_dismiss_dialogs: bool,
) -> dict[str, Any]:
    existing = read_remote_journal(client, serial)
    if existing:
        if existing.get("controller") == controller_name() and not journal_owner_active(
            existing
        ):
            print("Recovering an interrupted Quest lease from this controller.")
            if not restore_journal(client, serial, existing):
                raise TestbedError("interrupted Quest lease could not be recovered")
        else:
            owner = existing.get("controller", "unknown controller")
            pid = existing.get("owner_pid", "unknown")
            raise TestbedError(
                f"Quest already has a recovery journal owned by {owner} pid {pid}; "
                "end that session or use recover --force after confirming it is stale"
            )

    status = device_status(client, serial)
    if not status["boot_completed"]:
        raise TestbedError("Quest is connected but has not finished booting")
    battery_guard(status, min_battery)
    journal = new_journal(
        client,
        serial,
        mode=mode,
        owner_pid=owner_pid,
        stop_packages=stop_packages,
        reverses=reverses,
        sleep_on_end=sleep_on_end,
    )
    write_remote_journal(client, serial, journal)
    try:
        if disable_proximity:
            result = client.shell(
                serial,
                ["setprop", "debug.oculus.disableProximity", "1"],
                check=False,
            )
            if result.returncode != 0:
                print(
                    "warning: Horizon OS did not accept the Meta proximity override",
                    file=sys.stderr,
                )
        for namespace, name, value in MANAGED_SETTINGS:
            result = client.shell(
                serial,
                ["settings", "put", namespace, name, value],
                check=False,
            )
            if result.returncode != 0:
                print(
                    f"warning: Horizon OS did not accept Android setting {namespace}/{name}",
                    file=sys.stderr,
                )
        if wake:
            client.shell(serial, ["input", "keyevent", "KEYCODE_WAKEUP"])
            client.shell(
                serial,
                ["am", "broadcast", "-a", PROX_CLOSE_ACTION, "--ei", "timeout", "0"],
                check=False,
            )
            vr_power = wait_for_vr_power(
                client,
                serial,
                lambda value: value.get("state") == VR_MOUNTED_STATE,
            )
            if vr_power["available"] and vr_power.get("state") != VR_MOUNTED_STATE:
                print(
                    "warning: Horizon OS did not enter "
                    f"{VR_MOUNTED_STATE} after prox_close (vrpowermanager reports "
                    f"{describe_vr_power(vr_power)}); immersive rendering and "
                    "screenshots may be blank",
                    file=sys.stderr,
                )
        if should_dismiss_dialogs:
            dismiss_dialogs(client, serial)
        for local, remote in reverses:
            client.run(["reverse", local, remote], serial=serial)
    except BaseException:
        restore_journal(client, serial, journal)
        raise
    return journal


def parse_min_battery(value: str | int | None) -> int:
    if value is None:
        value = os.environ.get("QUEST_TESTBED_MIN_BATTERY", str(DEFAULT_MIN_BATTERY))
    try:
        result = int(value)
    except (TypeError, ValueError) as error:
        raise TestbedError("minimum battery threshold must be an integer") from error
    if result < 0 or result > 100:
        raise TestbedError("minimum battery threshold must be between 0 and 100")
    return result


def adb_transport_kind(client: AdbClient, serial: str) -> str:
    result = client.run(["get-devpath"], serial=serial, check=False)
    devpath = str(result.stdout).replace("\r", "").strip()
    if result.returncode == 0 and devpath.startswith("usb:"):
        return "usb"
    try:
        parse_wireless_endpoint(serial)
    except TestbedError:
        return "unknown"
    return "wireless"


def quest_wifi_ipv4(client: AdbClient, serial: str) -> str:
    text = client.shell_text(
        serial, ["ip", "-o", "-4", "addr", "show", "wlan0"], check=False
    )
    match = re.search(r"\binet\s+([0-9.]+)/", text)
    if not match:
        raise TestbedError("Quest wlan0 has no IPv4 address")
    try:
        address = ipaddress.ip_address(match.group(1))
    except ValueError as error:
        raise TestbedError("Quest wlan0 reported an invalid IPv4 address") from error
    if (
        not isinstance(address, ipaddress.IPv4Address)
        or address.is_unspecified
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or not any(address in network for network in PRIVATE_IPV4_NETWORKS)
    ):
        raise TestbedError(
            "Quest wireless ADB requires a private, non-link-local wlan0 address"
        )
    return str(address)


def wireless_capabilities(client: AdbClient, serial: str) -> dict[str, Any]:
    return {
        "supported": client.shell_text(
            serial, ["cmd", "adb", "is-wifi-supported"], check=False
        ).lower()
        == "true",
        "qrPairingSupported": client.shell_text(
            serial, ["cmd", "adb", "is-wifi-qr-supported"], check=False
        ).lower()
        == "true",
        "secureAdb": client.shell_text(
            serial, ["getprop", "ro.adb.secure"], check=False
        )
        == "1",
        "servicePort": client.shell_text(
            serial, ["getprop", "service.adb.tcp.port"], check=False
        ),
        "persistentPort": client.shell_text(
            serial, ["getprop", "persist.adb.tcp.port"], check=False
        ),
        "pairingEnabled": client.shell_text(
            serial,
            ["settings", "get", "global", "adb_wifi_enabled"],
            check=False,
        )
        == "1",
    }


def wait_for_adb_device(
    client: AdbClient, endpoint: str, *, timeout: float = 8.0
) -> AdbDevice | None:
    deadline = time.monotonic() + timeout
    while True:
        devices = {device.serial: device for device in client.devices()}
        device = devices.get(endpoint)
        if device and device.state == "device":
            return device
        if time.monotonic() >= deadline:
            return device
        time.sleep(0.25)


def wireless_record_owner(client: AdbClient, serial: str) -> str | None:
    configured = client.configured_serial
    if configured:
        try:
            parse_wireless_endpoint(configured)
        except TestbedError:
            return configured
    if adb_transport_kind(client, serial) == "usb":
        return serial
    return None


def require_no_quest_lease(client: AdbClient, serial: str, operation: str) -> None:
    journal = read_remote_journal(client, serial)
    if journal:
        raise TestbedError(
            f"cannot {operation} wireless ADB while a Quest lease is active; "
            "end or recover the lease first"
        )


def wireless_enable(client: AdbClient, serial: str) -> dict[str, Any]:
    if adb_transport_kind(client, serial) != "usb":
        raise TestbedError("wireless enable requires the pinned Quest USB transport")
    capabilities = wireless_capabilities(client, serial)
    if not capabilities["supported"]:
        raise TestbedError("this Horizon OS build does not support ADB over Wi-Fi")
    if not capabilities["secureAdb"]:
        raise TestbedError("refusing to expose an unauthenticated ADB network listener")
    require_no_quest_lease(client, serial, "enable")
    identity = client.shell_text(serial, ["getprop", "ro.serialno"], check=False)
    if not identity:
        raise TestbedError("Quest did not report a stable device identity")
    address = quest_wifi_ipv4(client, serial)
    endpoint = f"{address}:{WIRELESS_PORT}"
    result = client.run(
        ["tcpip", str(WIRELESS_PORT)], serial=serial, check=False
    )
    if result.returncode != 0:
        raise TestbedError("Quest refused the ADB TCP/IP transition")
    connected = client.run(["connect", endpoint], check=False)
    device = wait_for_adb_device(client, endpoint)
    if connected.returncode != 0 or not device:
        raise TestbedError(
            "Quest enabled ADB TCP/IP but the controller could not connect; "
            "confirm both devices are on a peer-reachable trusted network"
        )
    wireless_identity = client.shell_text(
        endpoint, ["getprop", "ro.serialno"], check=False
    )
    if wireless_identity != identity:
        client.run(["disconnect", endpoint], check=False)
        raise TestbedError("wireless ADB endpoint identity mismatch; refusing")
    if not client.quest_like(device):
        client.run(["disconnect", endpoint], check=False)
        raise TestbedError("wireless ADB endpoint is not recognized as a Quest")
    write_wireless_state(
        serial,
        {
            "schema": WIRELESS_SCHEMA,
            "usbSerial": serial,
            "deviceIdentity": identity,
            "endpoint": endpoint,
            "enabledAt": utc_now(),
        },
    )
    return {
        "schema": WIRELESS_SCHEMA,
        "operation": "enable",
        "supported": True,
        "qrPairingSupported": capabilities["qrPairingSupported"],
        "secureAdb": True,
        "enabled": True,
        "verified": True,
        "endpoint": endpoint,
        "port": WIRELESS_PORT,
        "persistence": "until_adbd_or_headset_restart",
    }


def wireless_status(client: AdbClient, serial: str) -> dict[str, Any]:
    capabilities = wireless_capabilities(client, serial)
    owner = wireless_record_owner(client, serial)
    record = read_wireless_state(owner) if owner else None
    endpoint = str(record["endpoint"]) if record else None
    verified = False
    if endpoint:
        device = {item.serial: item for item in client.devices()}.get(endpoint)
        if device and device.state == "device":
            identity = client.shell_text(
                endpoint, ["getprop", "ro.serialno"], check=False
            )
            verified = (
                identity == record["deviceIdentity"] and client.quest_like(device)
            )
    enabled = capabilities["servicePort"] == str(WIRELESS_PORT) or bool(
        capabilities["pairingEnabled"]
    )
    return {
        "schema": WIRELESS_SCHEMA,
        "operation": "status",
        "supported": capabilities["supported"],
        "qrPairingSupported": capabilities["qrPairingSupported"],
        "secureAdb": capabilities["secureAdb"],
        "enabled": enabled,
        "verified": verified,
        "endpoint": endpoint,
        "port": WIRELESS_PORT if enabled else None,
        "transport": adb_transport_kind(client, serial),
        "pairingEnabled": capabilities["pairingEnabled"],
        "persistence": (
            (
                "persistent_property"
                if capabilities["persistentPort"]
                else "until_adbd_or_headset_restart"
            )
            if enabled
            else "disabled"
        ),
    }


def wireless_disable(client: AdbClient, serial: str) -> dict[str, Any]:
    owner = wireless_record_owner(client, serial)
    record = read_wireless_state(owner) if owner else None
    endpoint = str(record["endpoint"]) if record else None
    require_no_quest_lease(client, serial, "disable")
    result = client.run(["usb"], serial=serial, check=False)
    if result.returncode != 0:
        raise TestbedError("Quest refused the return to USB-only ADB")
    disconnected = True
    if endpoint:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            device = {item.serial: item for item in client.devices()}.get(endpoint)
            if not device:
                break
            time.sleep(0.25)
        else:
            disconnected = False
    if not disconnected:
        raise TestbedError("Quest wireless ADB endpoint remained connected after adb usb")
    if owner:
        delete_wireless_state(owner)
    return {
        "schema": WIRELESS_SCHEMA,
        "operation": "disable",
        "supported": True,
        "enabled": False,
        "verified": True,
        "endpoint": None,
        "port": None,
        "persistence": "disabled",
    }


def print_wireless(result: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2))
        return
    print(f"wireless ADB: {'enabled' if result['enabled'] else 'disabled'}")
    print(f"supported: {'yes' if result.get('supported') else 'no'}")
    print(f"secure ADB: {'yes' if result.get('secureAdb') else 'no'}")
    print(f"verified: {'yes' if result.get('verified') else 'no'}")
    if result.get("endpoint"):
        print(f"endpoint: {result['endpoint']}")
    if result.get("transport"):
        print(f"selected transport: {result['transport']}")
    print(f"persistence: {result['persistence']}")


def status_text(status: dict[str, Any]) -> str:
    battery = status["battery"]
    level = battery.get("level")
    power = "charging" if battery.get("powered") else "battery"
    lines = [
        f"serial: {status['serial']}",
        f"device: {status['manufacturer']} {status['model']}",
        f"android: API {status['api']} {status['abi']}",
        f"transport: {status['transport']}",
        f"state: {status['state']}",
        f"battery: {level if level is not None else 'unknown'}% ({power})",
        f"proximity override: {status['proximity_override']}",
        f"virtual proximity: {describe_vr_power(status['vr_power'])}",
        f"recovery journal: {'present' if status['journal'] else 'none'}",
    ]
    if status.get("adb_server"):
        lines.append(f"ADB server: {describe_adb_server(status['adb_server'])}")
    if status["journal"]:
        journal = status["journal"]
        lines.append(
            "lease: "
            f"{journal.get('controller', 'unknown')} pid {journal.get('owner_pid', 'unknown')} "
            f"since {journal.get('started_at', 'unknown')}"
        )
    return "\n".join(lines)


def doctor_payload(client: AdbClient, serial: str) -> tuple[dict[str, Any], bool]:
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, *, warning: bool = False) -> None:
        checks.append(
            {
                "name": name,
                "status": "warn" if warning and not ok else ("ok" if ok else "fail"),
                "detail": detail,
            }
        )

    version = client.run(["version"], check=False)
    add("adb", version.returncode == 0, client.adb)
    status = device_status(client, serial)
    if status.get("adb_server"):
        add("ADB server", True, describe_adb_server(status["adb_server"]))
    add("authorization", True, f"{serial} is authorized")
    add(
        "quest identity",
        status["manufacturer"] != "unknown" and status["model"] != "unknown",
        f"{status['manufacturer']} {status['model']}",
    )
    add("boot", status["boot_completed"], status["state"])
    battery = status["battery"]
    level = battery.get("level")
    battery_ok = not isinstance(level, int) or level >= DEFAULT_MIN_BATTERY or battery.get(
        "powered"
    )
    add(
        "battery",
        battery_ok,
        f"{level if level is not None else 'unknown'}%; "
        + ("powered" if battery.get("powered") else "not charging"),
        warning=True,
    )
    vr_power = status["vr_power"]
    forced = proximity_forced(vr_power)
    lease_active = bool(status["journal"]) and journal_owner_active(status["journal"])
    proximity_ok = (
        status["proximity_override"] in {"", "0"} and not forced
    ) or lease_active
    detail = (
        f"debug.oculus.disableProximity={status['proximity_override']}; "
        f"vrpowermanager virtual proximity={describe_vr_power(vr_power)}"
    )
    if not proximity_ok:
        detail += "; run quest sleep to release it"
    add("proximity", proximity_ok, detail, warning=True)
    journal = status["journal"]
    if journal:
        active = journal_owner_active(journal)
        add(
            "recovery journal",
            active,
            (
                f"active lease owned by {journal.get('controller')} pid "
                f"{journal.get('owner_pid')}"
                if active
                else "stale or foreign lease; run quest recover after confirming no test is active"
            ),
            warning=active,
        )
    else:
        add("recovery journal", True, "none")
    failed = any(check["status"] == "fail" for check in checks)
    return {"serial": serial, "status": status, "checks": checks}, not failed


def print_doctor(payload: dict[str, Any]) -> None:
    for check in payload["checks"]:
        print(f"[{check['status']}] {check['name']}: {check['detail']}")


def common_doctor_document(
    payload: dict[str, Any] | None,
    ok: bool,
) -> dict[str, Any]:
    if payload is None:
        return {
            "schema": "machine-control-doctor/v0",
            "ready": False,
            "target": {
                "platform": "quest",
                "platformFamily": "android",
                "kind": "device",
                "deviceClass": "xr_headset",
                "profile": "quest-adb-device",
            },
            "states": {
                "power": "unknown",
                "connection": "unavailable",
                "boot": "unavailable",
                "administration": "unavailable",
                "interaction": "unknown",
                "runner": "unavailable",
                "semantic": "unavailable",
                "capture": "unavailable",
                "input": "unavailable",
                "outer": "unavailable",
            },
            "checks": [
                {
                    "id": "adb_target",
                    "status": "fail",
                    "summary": "the configured Quest ADB target is unavailable",
                }
            ],
            "lifecycleOperations": ["status", "doctor", "capabilities"],
            "extensions": {
                "routeClass": "host.device",
                "provider": "quest.adb",
            },
        }
    status = payload["status"]
    boot_ready = bool(status["boot_completed"])
    wake_state = status["state"]
    checks = []
    for item in payload["checks"]:
        state = {"ok": "pass", "warn": "warn", "fail": "fail"}[item["status"]]
        identifier = re.sub(r"[^a-z0-9]+", "_", item["name"].casefold()).strip("_")
        checks.append(
            {
                "id": identifier,
                "status": state,
                "summary": f"Quest {item['name']} check is {state}",
            }
        )
    return {
        "schema": "machine-control-doctor/v0",
        "ready": ok and boot_ready,
        "target": {
            "platform": "quest",
            "platformFamily": "android",
            "kind": "device",
            "deviceClass": "xr_headset",
            "profile": "quest-adb-device",
        },
        "states": {
            "power": "running",
            "connection": "ready",
            "boot": "ready" if boot_ready else "degraded",
            "administration": "ready" if boot_ready else "degraded",
            "interaction": "unknown",
            "runner": "unavailable",
            "semantic": "unavailable",
            "capture": "ready" if boot_ready else "unavailable",
            "input": "ready" if boot_ready else "unavailable",
            "outer": "ready",
        },
        "checks": checks,
        "lifecycleOperations": ["status", "doctor", "capabilities"],
        "extensions": {
            "routeClass": "host.device",
            "provider": "quest.adb",
            "transport": status["transport"],
            **({"adb_server": status["adb_server"]} if "adb_server" in status else {}),
            "wakeState": wake_state,
            "leaseState": "active" if status["journal"] else "none",
            "battery": {
                "level": status["battery"].get("level"),
                "powered": status["battery"].get("powered"),
            },
            "proximityOverride": status["proximity_override"] not in {"", "0"}
            or proximity_forced(status["vr_power"]),
            "virtualProximity": status["vr_power"].get("virtual_proximity"),
        },
    }


def resolve_serial(client: AdbClient) -> str:
    serial = client.select_quest()
    client.requested_serial = serial
    return serial


def command_session(client: AdbClient, serial: str, args: argparse.Namespace) -> int:
    command = list(args.command_argv)
    if command and command[0] == "--":
        command.pop(0)
    if not command:
        raise TestbedError("session requires a command after --")
    reverses = [normalize_reverse(value) for value in args.reverse]
    token = uuid.uuid4().hex
    lock = LocalLock(serial, token)
    lock.acquire()
    journal: dict[str, Any] | None = None
    cleanup_ok = True
    child_returncode = 1
    previous_handlers: dict[int, Any] = {}

    def interrupt_session(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    for signal_name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, signal_name, None)
        if signum is not None:
            previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, interrupt_session)
    try:
        journal = begin_lease(
            client,
            serial,
            mode="session",
            owner_pid=os.getpid(),
            stop_packages=args.stop_package,
            reverses=reverses,
            min_battery=parse_min_battery(args.min_battery),
            sleep_on_end=not args.keep_awake,
            wake=not args.no_wake,
            disable_proximity=not args.no_proximity_disable,
            should_dismiss_dialogs=not args.no_dismiss_dialogs,
        )
        environment = client.adb_environment()
        environment["QUEST_TESTBED_SESSION_ACTIVE"] = "1"
        environment["QUEST_TESTBED_SERIAL"] = serial
        environment["ANDROID_SERIAL"] = serial
        environment["QUEST_TESTBED_ADB"] = client.adb
        print(f"Quest session started on {serial}: {' '.join(command)}")
        process = subprocess.Popen(command, env=environment)
        try:
            child_returncode = process.wait()
        except KeyboardInterrupt:
            try:
                child_returncode = process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                child_returncode = 130
    finally:
        if journal is not None:
            cleanup_ok = restore_journal(
                client, serial, journal, keep_awake=args.keep_awake
            )
            if cleanup_ok:
                print(f"Quest session restored on {serial}.")
        lock.release()
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
    if not cleanup_ok and child_returncode == 0:
        return 1
    return child_returncode


def parse_string_extras(values: Sequence[str]) -> list[tuple[str, str]]:
    extras = []
    for value in values:
        key, separator, extra = value.partition("=")
        if not separator or not key:
            raise TestbedError(f"string extra {value!r} must use KEY=VALUE")
        extras.append((key, extra))
    return extras


def am_start_argv(
    *,
    component: str | None,
    package: str | None,
    action: str | None,
    data: str | None,
    categories: Sequence[str],
    extras: Sequence[tuple[str, str]],
    wait: bool,
) -> list[str]:
    """Build an `am start` command line quoted for the device shell.

    `adb shell` joins arguments with spaces before the device shell parses
    them, so each argument is quoted to keep extras containing spaces or
    shell metacharacters intact.
    """

    command = ["am", "start"]
    if wait:
        command.append("-W")
    if component:
        command.extend(["-n", component])
    if action:
        command.extend(["-a", action])
    if data:
        command.extend(["-d", data])
    for category in categories:
        command.extend(["-c", category])
    for key, extra in extras:
        command.extend(["--es", key, extra])
    if package and not component:
        command.append(package)
    return [shlex.quote(argument) for argument in command]


def am_start_failed(output: str) -> bool:
    for line in output.replace("\r", "").splitlines():
        stripped = line.strip()
        if stripped.startswith("Error"):
            return True
        if stripped.startswith("Status:") and stripped != "Status: ok":
            return True
    return False


def launch_app(client: AdbClient, serial: str, args: argparse.Namespace) -> int:
    extras = parse_string_extras(args.string_extra)
    component = args.component
    if not component and not args.action and not args.data:
        component = resolve_launcher_component(client, serial, args.package)
        if not component:
            if args.wait or extras or args.category:
                raise TestbedError(
                    f"could not resolve a launcher activity for {args.package}; "
                    "pass --component so --wait, --category, and --string-extra "
                    "can be honored"
                )
            print(
                f"warning: could not resolve a launcher activity for {args.package}; "
                "falling back to monkey",
                file=sys.stderr,
            )
            return client.shell(
                serial,
                [
                    "monkey", "-p", args.package,
                    "-c", "android.intent.category.LAUNCHER", "1",
                ],
                check=False,
                capture=False,
            ).returncode
    command = am_start_argv(
        component=component,
        package=args.package,
        action=args.action,
        data=args.data,
        categories=args.category,
        extras=extras,
        wait=args.wait,
    )
    timeout = args.timeout if args.timeout and args.timeout > 0 else None
    try:
        result = client.shell(serial, command, check=False, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise TestbedError(
            f"am start did not return within {args.timeout:g}s"
        ) from error
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.stderr:
        sys.stderr.write(result.stderr)
    if result.returncode != 0:
        return result.returncode
    return 1 if am_start_failed(f"{result.stdout}\n{result.stderr}") else 0


def blank_capture_diagnosis(
    vr_power: dict[str, Any], wakefulness: str
) -> str:
    if wakefulness != "awake":
        return (
            f"Android reports the headset {wakefulness}; wake it inside a quest "
            "session or begin/end lease before capturing"
        )
    if vr_power.get("available") and vr_power.get("state") != VR_MOUNTED_STATE:
        return (
            f"Horizon OS vrpowermanager reports {vr_power.get('state')} "
            f"(virtual proximity {vr_power.get('virtual_proximity')}); the "
            "compositor blanks the display while the headset is not mounted even "
            "though Android reports Awake. Capture inside a quest session or "
            "begin/end lease, which forces prox_close, or while the headset is worn"
        )
    return (
        "the headset is awake and mounted; the foreground content may be "
        "protected, still loading, or deliberately black"
    )


def take_screenshot(
    client: AdbClient,
    serial: str,
    output_path: str,
    *,
    display_id: str | None,
    allow_black: bool,
) -> int:
    output = Path(output_path).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    def context() -> tuple[dict[str, Any], str]:
        power = client.shell_text(serial, ["dumpsys", "power"], check=False)
        return read_vr_power(client, serial), parse_wake_state(power)

    try:
        capture = capture_screen(client, serial, display_id=display_id)
    except CaptureError as error:
        vr_power, wakefulness = context()
        raise TestbedError(
            f"Quest screenshot failed: {error}; "
            + blank_capture_diagnosis(vr_power, wakefulness)
        ) from error
    output.write_bytes(capture.png)
    print(output)
    if capture.all_black is None:
        print(
            "warning: the device encoded this capture, so blank-frame detection "
            "was skipped",
            file=sys.stderr,
        )
        return 0
    if not capture.all_black:
        return 0
    vr_power, wakefulness = context()
    message = (
        f"Quest screenshot is blank (near-black, {capture.width}x{capture.height}): "
        + blank_capture_diagnosis(vr_power, wakefulness)
    )
    if allow_black:
        print(f"warning: {message}", file=sys.stderr)
        return 0
    print(f"error: {message}", file=sys.stderr)
    return BLACK_SCREENSHOT_EXIT


def parse_since(value: str, device_epoch: float | None) -> str:
    """Translate --since into a logcat `-t TIME` value.

    Relative durations such as 90s, 5m, or 1h use the device clock. Absolute
    logcat time formats pass through unchanged.
    """

    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smh])", value.strip())
    if not match:
        return value
    if device_epoch is None:
        raise TestbedError("cannot read the Quest clock for a relative --since")
    seconds = float(match.group(1)) * {"s": 1, "m": 60, "h": 3600}[match.group(2)]
    return f"{device_epoch - seconds:.3f}"


def package_uid(client: AdbClient, serial: str, package: str) -> str | None:
    text = client.shell_text(
        serial, ["cmd", "package", "list", "packages", "-U", package], check=False
    )
    for line in text.splitlines():
        match = re.fullmatch(r"package:(\S+)\s+uid:(\d+)(?:,\d+)*", line.strip())
        if match and match.group(1) == package:
            return match.group(2)
    return None


def logcat_argv(
    client: AdbClient, serial: str, args: argparse.Namespace
) -> tuple[list[str], str | None]:
    """Return the logcat command and a description of its package filter."""

    command = ["logcat", "-d"]
    description = None
    filtered = bool(args.package or args.tag)
    if args.since:
        epoch_text = client.shell_text(serial, ["date", "+%s.%N"], check=False)
        epoch = leading_float(epoch_text)
        command.extend(["-t", parse_since(args.since, epoch)])
    elif args.lines and not filtered:
        command.extend(["-t", str(args.lines)])
    if args.package:
        uid = package_uid(client, serial, args.package)
        if uid:
            command.append(f"--uid={uid}")
            description = f"uid {uid} ({args.package})"
        else:
            raise TestbedError(
                f"package {args.package} is not installed on the Quest; refusing "
                "to save an unfiltered log under its name"
            )
    if args.tag:
        command.extend([f"{tag}:V" for tag in args.tag] + ["*:S"])
    return command, description


def leading_float(value: str) -> float | None:
    match = re.match(r"\s*(\d+(?:\.\d+)?)", value or "")
    return float(match.group(1)) if match else None


def save_logcat(client: AdbClient, serial: str, args: argparse.Namespace) -> int:
    if args.lines < 0:
        raise TestbedError("--lines must be zero (all buffered lines) or positive")
    if not args.output and not args.clear:
        raise TestbedError("logcat requires OUTPUT, --clear, or both")
    returncode = 0
    if args.output:
        command, description = logcat_argv(client, serial, args)
        result = client.run(
            command, serial=serial, check=False, text=False, timeout=120
        )
        text = bytes(result.stdout or b"").decode("utf-8", errors="replace")
        lines = text.replace("\r", "").splitlines(keepends=True)
        if args.lines and len(lines) > args.lines:
            lines = lines[-args.lines :]
        output = Path(args.output).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text("".join(lines), encoding="utf-8")
        print(output)
        if description:
            print(f"filtered by {description}: {len(lines)} lines", file=sys.stderr)
        returncode = result.returncode
    if args.clear:
        cleared = client.run(["logcat", "-c"], serial=serial, check=False, timeout=30)
        if cleared.returncode != 0:
            print("warning: Quest refused to clear its log buffers", file=sys.stderr)
            returncode = returncode or cleared.returncode
    return returncode


def run_shell(client: AdbClient, serial: str, args: argparse.Namespace) -> int:
    command = list(args.shell_argv)
    if command and command[0] == "--":
        command.pop(0)
    if args.timeout is not None:
        if args.timeout <= 0:
            raise TestbedError("--timeout must be positive")
        if not command:
            raise TestbedError("shell --timeout requires an explicit command")
        result = run_bounded_shell(client, serial, command, args.timeout)
        if result.returncode == SHELL_TIMEOUT_EXIT:
            print(
                f"error: Quest shell command exceeded {args.timeout:g}s and was "
                "terminated",
                file=sys.stderr,
            )
        return result.returncode
    if command:
        return client.shell(serial, command, check=False, capture=False).returncode
    return subprocess.run(
        [client.adb, "-s", serial, "shell"], check=False, env=client.adb_environment()
    ).returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Diagnose and safely drive a physical Meta Quest over ADB."
    )
    parser.add_argument("--adb", metavar="PATH", help="explicit adb executable")
    parser.add_argument("--serial", help="explicit Quest ADB serial")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("serial", help="print the selected Quest serial")
    subparsers.add_parser("probe", help="print one stable headset state")
    status_parser = subparsers.add_parser("status", help="show read-only headset status")
    status_parser.add_argument("--json", action="store_true")
    doctor_parser = subparsers.add_parser("doctor", help="run read-only setup diagnostics")
    doctor_parser.add_argument("--json", action="store_true")
    wireless_parser = subparsers.add_parser(
        "wireless", help="inspect or change authenticated ADB-over-Wi-Fi"
    )
    wireless_subparsers = wireless_parser.add_subparsers(
        dest="wireless_command", required=True
    )
    for operation, help_text in (
        ("status", "show wireless ADB support and verified state"),
        ("enable", "enable and verify temporary wireless ADB over USB"),
        ("disable", "return the Quest to USB-only ADB"),
    ):
        command_parser = wireless_subparsers.add_parser(operation, help=help_text)
        command_parser.add_argument("--json", action="store_true")
    subparsers.add_parser("wake", help="send the standard Android wake key")
    subparsers.add_parser("sleep", help="normalize proximity and put the headset to sleep")
    subparsers.add_parser(
        "dismiss-dialogs", help="dismiss known Meta system panels before a test"
    )

    def lifecycle_options(target: argparse.ArgumentParser) -> None:
        target.add_argument("--owner-pid", type=int)
        target.add_argument("--stop-package", action="append", default=[])
        target.add_argument("--reverse", action="append", default=[], metavar="LOCAL=REMOTE")
        target.add_argument("--min-battery", type=int)
        target.add_argument("--keep-awake", action="store_true")
        target.add_argument("--no-wake", action="store_true")
        target.add_argument("--no-proximity-disable", action="store_true")
        target.add_argument("--no-dismiss-dialogs", action="store_true")

    begin_parser = subparsers.add_parser(
        "begin", help="begin a recoverable lease for an external project script"
    )
    lifecycle_options(begin_parser)
    end_parser = subparsers.add_parser("end", help="restore and end this controller's lease")
    end_parser.add_argument("--keep-awake", action="store_true")
    recover_parser = subparsers.add_parser(
        "recover", help="restore an interrupted Quest lease"
    )
    recover_parser.add_argument("--force", action="store_true")
    recover_parser.add_argument("--keep-awake", action="store_true")

    session_parser = subparsers.add_parser(
        "session", help="run a command inside a transactional Quest lease"
    )
    lifecycle_options(session_parser)
    session_parser.add_argument("command_argv", nargs=argparse.REMAINDER)

    install_parser = subparsers.add_parser("install", help="install an already-built APK")
    install_parser.add_argument("apk")
    install_parser.add_argument("--no-replace", action="store_true")
    stop_parser = subparsers.add_parser("stop", help="force-stop an explicit package")
    stop_parser.add_argument("package")
    launch_parser = subparsers.add_parser("launch", help="launch an installed package")
    launch_parser.add_argument("package")
    launch_parser.add_argument("--component")
    launch_parser.add_argument("--action")
    launch_parser.add_argument("--data")
    launch_parser.add_argument("--category", action="append", default=[])
    launch_parser.add_argument("--string-extra", action="append", default=[])
    launch_parser.add_argument(
        "--wait", action="store_true", help="wait for launch with am start -W"
    )
    launch_parser.add_argument(
        "--timeout", type=float, default=60, metavar="SECONDS",
        help="bound am start (default 60; 0 disables)",
    )
    screenshot_parser = subparsers.add_parser(
        "screenshot", help="capture a PNG display image and reject blank frames"
    )
    screenshot_parser.add_argument("output")
    screenshot_parser.add_argument(
        "--display", metavar="ID", help="SurfaceFlinger physical display id"
    )
    screenshot_parser.add_argument(
        "--allow-black", action="store_true",
        help="exit 0 with a warning when the frame is blank (near-black)",
    )
    logcat_parser = subparsers.add_parser("logcat", help="save a bounded logcat snapshot")
    logcat_parser.add_argument("output", nargs="?")
    logcat_parser.add_argument(
        "--package", help="only lines logged by this installed package's UID"
    )
    logcat_parser.add_argument(
        "--tag", action="append", default=[], help="only this log tag (repeatable)"
    )
    logcat_parser.add_argument(
        "--lines", type=int, default=400,
        help="keep the newest N lines (default 400; 0 keeps all buffered lines)",
    )
    logcat_parser.add_argument(
        "--since", metavar="TIME",
        help="only lines since TIME: a duration (90s, 5m, 1h) or a logcat time",
    )
    logcat_parser.add_argument(
        "--clear", action="store_true",
        help="clear the log buffers (after saving OUTPUT, when given)",
    )
    metrics_parser = subparsers.add_parser(
        "metrics", help="read-only thermal, clock, and VrApi performance snapshot"
    )
    metrics_parser.add_argument("--json", action="store_true")
    metrics_parser.add_argument(
        "--vrapi-lines", type=int, default=5, metavar="N",
        help="recent VrApi summary lines to include (default 5)",
    )
    push_parser = subparsers.add_parser("push", help="push a file or directory")
    push_parser.add_argument("local")
    push_parser.add_argument("remote")
    pull_parser = subparsers.add_parser("pull", help="pull a file or directory")
    pull_parser.add_argument("remote")
    pull_parser.add_argument("local", nargs="?")
    reverse_parser = subparsers.add_parser("reverse", help="install an ADB reverse mapping")
    reverse_parser.add_argument("local")
    reverse_parser.add_argument("remote")
    reverse_remove_parser = subparsers.add_parser(
        "reverse-remove", help="remove an ADB reverse mapping"
    )
    reverse_remove_parser.add_argument("local")
    shell_parser = subparsers.add_parser("shell", help="run a Quest shell command")
    shell_parser.add_argument(
        "--timeout", type=float, metavar="SECONDS",
        help="terminate the device command after SECONDS (exit 124)",
    )
    shell_parser.add_argument("shell_argv", nargs=argparse.REMAINDER)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        client = AdbClient(args.adb, args.serial)
        if args.command == "doctor" and args.json:
            try:
                serial = resolve_serial(client)
                payload, ok = doctor_payload(client, serial)
                document = common_doctor_document(payload, ok)
            except (OSError, subprocess.SubprocessError, TestbedError):
                document = common_doctor_document(None, False)
            print(json.dumps(document, indent=2))
            return 0 if document["ready"] else 1
        serial = resolve_serial(client)
        if args.command == "serial":
            print(serial)
            return 0
        if args.command == "probe":
            print(device_status(client, serial)["state"])
            return 0
        if args.command == "status":
            status = device_status(client, serial)
            print(json.dumps(status, indent=2) if args.json else status_text(status))
            return 0
        if args.command == "doctor":
            payload, ok = doctor_payload(client, serial)
            print_doctor(payload)
            return 0 if ok else 1
        if args.command == "wireless":
            if args.wireless_command == "enable":
                result = wireless_enable(client, serial)
            elif args.wireless_command == "disable":
                result = wireless_disable(client, serial)
            else:
                result = wireless_status(client, serial)
            print_wireless(result, as_json=args.json)
            return 0
        if args.command == "wake":
            client.shell(serial, ["input", "keyevent", "KEYCODE_WAKEUP"])
            return 0
        if args.command == "sleep":
            released, vr_power = release_proximity(client, serial)
            client.shell(serial, ["input", "keyevent", "KEYCODE_SLEEP"])
            if not released:
                print(
                    "warning: the Quest proximity override is still active; "
                    f"vrpowermanager reports {describe_vr_power(vr_power)}",
                    file=sys.stderr,
                )
                return 1
            return 0
        if args.command == "dismiss-dialogs":
            dismiss_dialogs(client, serial)
            return 0
        if args.command == "begin":
            owner_pid = args.owner_pid or os.getpid()
            mode = "external" if args.owner_pid else "detached"
            reverses = [normalize_reverse(value) for value in args.reverse]
            journal = begin_lease(
                client,
                serial,
                mode=mode,
                owner_pid=owner_pid,
                stop_packages=args.stop_package,
                reverses=reverses,
                min_battery=parse_min_battery(args.min_battery),
                sleep_on_end=not args.keep_awake,
                wake=not args.no_wake,
                disable_proximity=not args.no_proximity_disable,
                should_dismiss_dialogs=not args.no_dismiss_dialogs,
            )
            print(f"Quest lease started on {serial} ({journal['token']}).")
            return 0
        if args.command in {"end", "recover"}:
            journal = read_remote_journal(client, serial)
            if not journal:
                if args.command == "end":
                    print(f"No Quest lease is active on {serial}.")
                    return 0
                raise TestbedError("no Quest recovery journal is present")
            same_controller = journal.get("controller") == controller_name()
            if args.command == "end" and not same_controller:
                raise TestbedError(
                    f"lease belongs to {journal.get('controller')}; use recover --force "
                    "after confirming its test is no longer active"
                )
            if args.command == "recover" and journal_owner_active(journal) and not args.force:
                raise TestbedError(
                    f"lease owner pid {journal.get('owner_pid')} is still active; "
                    "use --force only after confirming it is safe"
                )
            if args.command == "recover" and not same_controller and not args.force:
                raise TestbedError(
                    f"lease belongs to {journal.get('controller')}; pass --force after "
                    "confirming it is stale"
                )
            if not restore_journal(client, serial, journal, keep_awake=args.keep_awake):
                raise TestbedError("Quest lease cleanup was incomplete")
            print(f"Quest lease restored on {serial}.")
            return 0
        if args.command == "session":
            return command_session(client, serial, args)
        if args.command == "install":
            apk = Path(args.apk).expanduser().resolve()
            if not apk.is_file():
                raise TestbedError(f"APK not found: {apk}")
            command = ["install"]
            if not args.no_replace:
                command.append("-r")
            command.append(str(apk))
            return client.run(command, serial=serial, check=False, capture=False).returncode
        if args.command == "stop":
            return client.shell(
                serial,
                ["am", "force-stop", args.package],
                check=False,
                capture=False,
            ).returncode
        if args.command == "launch":
            return launch_app(client, serial, args)
        if args.command == "screenshot":
            return take_screenshot(
                client,
                serial,
                args.output,
                display_id=args.display,
                allow_black=args.allow_black,
            )
        if args.command == "logcat":
            return save_logcat(client, serial, args)
        if args.command == "metrics":
            metrics = quest_metrics.collect_metrics(
                client,
                serial,
                vr_power=lambda: read_vr_power(client, serial),
                parse_battery=parse_battery,
                parse_wake_state=parse_wake_state,
                vrapi_lines=max(1, args.vrapi_lines),
            )
            print(
                json.dumps(metrics, indent=2)
                if args.json
                else quest_metrics.metrics_text(metrics)
            )
            return 0
        if args.command == "push":
            return client.run(
                ["push", args.local, args.remote],
                serial=serial,
                check=False,
                capture=False,
            ).returncode
        if args.command == "pull":
            command = ["pull", args.remote]
            if args.local:
                command.append(args.local)
            return client.run(
                command, serial=serial, check=False, capture=False
            ).returncode
        if args.command == "reverse":
            return client.run(
                ["reverse", args.local, args.remote],
                serial=serial,
                check=False,
                capture=False,
            ).returncode
        if args.command == "reverse-remove":
            return client.run(
                ["reverse", "--remove", args.local],
                serial=serial,
                check=False,
                capture=False,
            ).returncode
        if args.command == "shell":
            return run_shell(client, serial, args)
    except TestbedError as error:
        if args.command == "doctor" and args.json:
            print(json.dumps(common_doctor_document(None, False), indent=2))
            return 1
        print(f"error: {error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        if args.command == "doctor" and args.json:
            print(json.dumps(common_doctor_document(None, False), indent=2))
            return 1
        detail = ""
        if error.stderr:
            detail = str(error.stderr).strip()
        print(
            f"error: adb command failed with exit {error.returncode}"
            + (f": {detail}" if detail else ""),
            file=sys.stderr,
        )
        return error.returncode or 1
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        raise SystemExit(130)
