#!/usr/bin/env python3
"""Target-selecting client for testbed and resident machine control."""

from __future__ import annotations

import argparse
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import platform as host_platform
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, NoReturn

import audit_history
import provision_journal
import usage_journal


ROOT = Path(__file__).resolve().parents[1]
_AUDIT_COMMAND = ContextVar("machine_control_audit_command", default=None)
_PROVISION_COMMAND = ContextVar("machine_control_provision_command", default=None)
TARGET_SCHEMA = "machine-control-targets/v0"
CONTROLLER_CONFIG_SCHEMA = "machine-control-controller/v0"
HOST_ATTENDANCE = {"attended", "unattended"}
DOCTOR_SCHEMA = "machine-control-doctor/v0"
RESULT_SCHEMA = "machine-control/v0"
TARGET_RESULT_SCHEMA = "machine-control-target/v0"
CANDIDATE_ASSERTION_SCHEMA = "machine-control-candidate-assertion/v0"
WORKSPACE_CAPABILITIES_SCHEMA = "machine-control-workspace-capabilities/v0"
WORKSPACE_RESULT_SCHEMA = "machine-control-workspace/v0"
CLAIM_CAPABILITIES_SCHEMA = "machine-control-claim-capabilities/v0"
CLAIM_RESULT_SCHEMA = "machine-control-claim/v0"
MAINTENANCE_CAPABILITIES_SCHEMA = "machine-control-maintenance-capabilities/v0"
MAINTENANCE_RESULT_SCHEMA = "machine-control-maintenance/v0"
CLIENT_VERSION = "0.3.0"
CLIENT_PROTOCOL = 1
CONTROLLER_PLATFORMS = {"darwin", "linux", "windows"}
LAUNCHERS = {"auto", "direct", "python", "powershell", "bash"}
WORKSPACE_INTENTS = {"persistent", "isolated", "candidate"}
WORKSPACE_MECHANISMS = {
    "existing_instance",
    "provider_disposable_overlay",
    "filesystem_cow_clone",
    "qcow_backing_overlay",
    "full_copy",
    "fresh_provision",
}
CLAIM_POLICIES = {"required", "optional", "unsupported"}
CLAIM_PATTERN = re.compile(r"c-[a-f0-9]{24}")
CLAIM_USE_CLASSES = {"ordinary", "disruptive"}
DISRUPTIVE_TESTBED_COMMANDS = {
    "windows": {"screenshot", "type", "click", "key", "scan"},
    "linux": {"screenshot", "click", "drag", "type", "key", "scan"},
    "macos": {"screenshot", "click", "drag", "type", "key"},
}


def run_local_presentation(arguments: list[str], target: str | None) -> int:
    """Local operator configuration; never a target-resident agent operation."""
    system = host_platform.system()
    if system not in {"Darwin", "Windows", "Linux"} or target not in (None, "host"):
        raise ClientError("presentation_local_app_required",
                          "Presentation configuration requires the local desktop app")
    if system == "Linux":
        install = os.environ.get("MACHINE_CONTROL_DESKTOP_INSTALL_DIR")
        candidates = [Path(install) / "machine-control"] if install else [
            ROOT.parents[2] / "bin/machine-control", Path("/usr/bin/machine-control")]
        executable = next((path for path in candidates if path.is_file() and os.access(path, os.X_OK)), None)
        if executable is None:
            raise ClientError("desktop_app_unavailable", "The local Linux app is not installed")
        return subprocess.run([str(executable), "presentation", *arguments], check=False).returncode
    if system == "Windows":
        install = os.environ.get("MACHINE_CONTROL_DESKTOP_INSTALL_DIR")
        packaged = ROOT.parent / "machine-control.exe"
        candidates = [Path(install) / "machine-control.exe"] if install else [packaged, Path(os.environ.get("LOCALAPPDATA", "")) / "Machine Control/machine-control.exe"]
        executable = next((path for path in candidates if path.is_file()), None)
        if executable is None:
            raise ClientError("desktop_app_unavailable", "The local Windows app is not installed")
        return subprocess.run([str(executable), "presentation", *arguments], check=False).returncode
    packaged = ROOT.parent.parent / "MacOS" / "macui"
    candidates = [packaged, Path.home() / "Applications/Machine Control.app/Contents/MacOS/macui",
                  Path("/Applications/Machine Control.app/Contents/MacOS/macui")]
    executable = next((path for path in candidates if path.is_file() and os.access(path, os.X_OK)), None)
    if executable is None:
        raise ClientError("desktop_app_unavailable", "The local Mac app is not installed")
    return subprocess.run([str(executable), "presentation", *arguments], check=False).returncode


def default_host_target(system: str) -> dict[str, Any]:
    if system == "Linux":
        return {
            "platform": "linux", "profile": "linux-host-desktop",
            "controllerPlatforms": ["linux"], "launcher": "python",
            "claimPolicy": "required",
            "command": [str(ROOT / "platforms/linux/host/linuxhost.py")],
        }
    if system == "Windows":
        return {
            "platform": "windows", "profile": "windows-host-desktop",
            "controllerPlatforms": ["windows"], "launcher": "python",
            "claimPolicy": "required",
            "command": [str(ROOT / "platforms/windows/host/winhost.py")],
        }
    return {
        "platform": "macos", "profile": "macos-host-resident",
        "controllerPlatforms": ["darwin"], "launcher": "direct",
        "claimPolicy": "required",
        "command": [str(ROOT / "platforms/macos/bin/machost")],
    }


DEFAULT_TARGETS: dict[str, dict[str, Any]] = {
    "windows": {
        "platform": "windows",
        "profile": "windows-11-desktop",
        "controllerPlatforms": ["darwin"],
        "launcher": "direct",
        "claimPolicy": "required",
        "workspaceDefaultIntent": "persistent",
        "command": [str(ROOT / "platforms" / "windows" / "bin" / "winvm")],
    },
    "macos": {
        "platform": "macos",
        "profile": "macos-aqua-tart",
        "controllerPlatforms": ["darwin"],
        "launcher": "direct",
        "claimPolicy": "required",
        "workspaceDefaultIntent": "persistent",
        "command": [str(ROOT / "platforms" / "macos" / "bin" / "macvm")],
    },
    "host": default_host_target(host_platform.system()),
    "linux": {
        "platform": "linux",
        "profile": "ubuntu-gnome-wayland",
        "controllerPlatforms": ["darwin"],
        "launcher": "direct",
        "claimPolicy": "required",
        "workspaceDefaultIntent": "persistent",
        "command": [str(ROOT / "platforms" / "linux" / "bin" / "linuxvm")],
    },
    "chromeos": {
        "platform": "chromeos",
        "profile": "chromeos-developer-device",
        "interface": "native",
        "controllerPlatforms": ["darwin", "linux"],
        "launcher": "direct",
        "claimPolicy": "unsupported",
        "command": [str(ROOT / "platforms" / "chromeos" / "bin" / "chromeos")],
    },
    "ios": {
        "platform": "ios",
        "profile": "ios-coredevice-xctest",
        "interface": "native",
        "controllerPlatforms": ["darwin"],
        "launcher": "direct",
        "claimPolicy": "unsupported",
        "command": [str(ROOT / "platforms" / "ios" / "bin" / "ios-device")],
    },
    "quest": {
        "platform": "quest",
        "profile": "quest-adb-device",
        "interface": "native",
        "controllerPlatforms": ["darwin", "linux", "windows"],
        "launcher": "python",
        "claimPolicy": "unsupported",
        "command": [str(ROOT / "platforms" / "quest" / "quest.py")],
    },
    "android": {
        "platform": "android",
        "profile": "android-handheld-adb",
        "interface": "native",
        "controllerPlatforms": ["darwin", "linux", "windows"],
        "launcher": "python",
        "claimPolicy": "unsupported",
        "command": [str(ROOT / "platforms" / "android" / "android_device.py")],
    },
    "steamdeck": {
        "platform": "steamdeck",
        "profile": "steamos-devkit-device",
        "interface": "native",
        "controllerPlatforms": ["darwin", "linux"],
        "launcher": "direct",
        "claimPolicy": "unsupported",
        "command": [str(ROOT / "platforms" / "steamdeck" / "bin" / "steamdeck")],
    },
}

SUPPORTED_PLATFORMS = {
    "windows", "macos", "linux", "chromeos", "ios", "android", "quest",
    "steamdeck"
}
DEVICE_DOCTOR_PLATFORMS = {"android", "chromeos", "ios", "quest"}

DEFAULT_MAINTENANCE_OPERATIONS: dict[str, dict[str, Any]] = {
    "audit": {
        "availability": "available",
        "mutatesTarget": False,
        "requiresExactCandidate": False,
        "reboot": "prohibited",
    },
    "repair": {
        "availability": "available",
        "mutatesTarget": True,
        "requiresExactCandidate": True,
        "reboot": "optional_explicit",
    },
    "certify": {
        "availability": "available",
        "mutatesTarget": True,
        "requiresExactCandidate": True,
        "reboot": "required",
        "requiresCleanCommittedSource": True,
    },
}

MAINTENANCE_ADAPTERS: dict[str, dict[str, Any]] = {
    "windows": {
        "interface": "machine-control-v0",
        "profiles": ["runtime", "development"],
        "defaultProfile": "development",
        "operations": DEFAULT_MAINTENANCE_OPERATIONS,
        "commandStyle": "appliance",
        "requiresDoctorReady": True,
        "orchestrationSchema":
            "machine-control-windows-post-update-orchestration/v0",
        "postUpdateSchema": "machine-control-windows-post-update/v0",
        "certificationSchema":
            "machine-control-windows-appliance-certification/v0",
    },
    "macos": {
        "interface": "machine-control-v0",
        "profiles": ["runtime", "development"],
        "defaultProfile": "development",
        "operations": DEFAULT_MAINTENANCE_OPERATIONS,
        "commandStyle": "appliance",
        "requiresDoctorReady": True,
        "orchestrationSchema":
            "machine-control-macos-post-update-orchestration/v0",
        "postUpdateSchema": "machine-control-macos-post-update/v0",
        "certificationSchema":
            "machine-control-macos-appliance-certification/v0",
    },
    "linux": {
        "interface": "machine-control-v0",
        "profiles": ["runtime", "development"],
        "defaultProfile": "development",
        "operations": DEFAULT_MAINTENANCE_OPERATIONS,
        "commandStyle": "appliance",
        "requiresDoctorReady": True,
        "orchestrationSchema":
            "machine-control-linux-post-update-orchestration/v0",
        "postUpdateSchema": "machine-control-linux-post-update/v0",
        "certificationSchema":
            "machine-control-linux-appliance-certification/v0",
    },
    "chromeos": {
        "interface": "native",
        "profiles": ["runtime"],
        "defaultProfile": "runtime",
        "operations": {
            "audit": {
                "availability": "available",
                "mutatesTarget": False,
                "requiresExactCandidate": False,
                "reboot": "prohibited",
            },
            "repair": {
                "availability": "available",
                "mutatesTarget": True,
                "requiresExactCandidate": False,
                "reboot": "optional_explicit",
            },
            "certify": {
                "availability": "unavailable",
                "mutatesTarget": True,
                "requiresExactCandidate": False,
                "reboot": "required",
                "requiresCleanCommittedSource": False,
            },
        },
        "commandStyle": "chromeos",
        "requiresDoctorReady": False,
        "doctorArguments": ["common-doctor"],
        "orchestrationSchema":
            "machine-control-chromeos-post-update-orchestration/v0",
        "postUpdateSchema": "machine-control-chromeos-post-update/v0",
    },
}

POWER_STATES = {"off", "starting", "running", "suspended", "unknown"}
READINESS_STATES = {"ready", "degraded", "unavailable", "unknown"}
DESKTOP_STATES = {"unlocked", "locked", "protected", "no_session", "unknown"}
INTERACTION_STATES = {
    "unlocked", "locked", "protected", "no_session", "unknown"
}
OUTER_STATES = {
    "ready", "observation_only", "prohibited", "unavailable", "unknown"
}


class ClientError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        exit_code: int = 2,
        *,
        data: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.data = data


def controller_platform(system: str | None = None) -> str:
    value = (system or host_platform.system()).strip().lower()
    aliases = {
        "darwin": "darwin",
        "linux": "linux",
        "windows": "windows",
    }
    if value not in aliases:
        raise ClientError(
            "controller_platform_unsupported",
            f"Unsupported controller platform '{value or 'unknown'}'",
        )
    return aliases[value]


def path_command_available(value: str) -> bool:
    path = Path(value).expanduser()
    path_like = path.is_absolute() or path.parent != Path(".")
    if not path_like:
        return shutil.which(value) is not None
    if not path.is_file():
        return False
    return os.name == "nt" or os.access(path, os.X_OK)


def launcher_command(command: list[str], launcher: str) -> list[str] | None:
    if not command:
        return None
    selected = launcher
    suffix = Path(command[0]).suffix.lower()
    if selected == "auto":
        if suffix == ".py":
            selected = "python"
        elif suffix == ".ps1":
            selected = "powershell"
        else:
            selected = "direct"
    if selected == "python":
        return [sys.executable, *command]
    if selected == "powershell":
        executable = shutil.which("pwsh") or shutil.which("powershell.exe")
        if executable is None:
            return None
        return [executable, "-NoLogo", "-NoProfile", "-File", *command]
    if selected == "bash":
        executable = shutil.which("bash")
        return [executable, *command] if executable is not None else None
    if selected == "direct" and path_command_available(command[0]):
        return list(command)
    return None


def controller_supported(target: dict[str, Any]) -> bool:
    return controller_platform() in target["controllerPlatforms"]


def resolved_adapter_command(target: dict[str, Any]) -> list[str] | None:
    return launcher_command(target["command"], target.get("launcher", "auto"))


def emit(value: Any) -> None:
    command = _AUDIT_COMMAND.get()
    if command is not None:
        command.observe(value)
    provision = _PROVISION_COMMAND.get()
    if provision is not None:
        provision.observe(value)
    print(json.dumps(value, separators=(",", ":"), sort_keys=True))


def refusal(
    operation: str,
    code: str,
    message: str,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    value = {
        "schema": "machine-control-client-error/v0",
        "operation": operation,
        "accepted": False,
        "errorCode": code,
        "message": message,
    }
    if data is not None:
        value["data"] = data
    return value


def controller_config_directory() -> Path:
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        return (
            Path(base) if base else Path.home() / "AppData" / "Roaming"
        ) / "machine-control"
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "machine-control"


def controller_config() -> tuple[Path, dict[str, Any]] | None:
    """Read the per-user controller configuration, if this controller has one.

    Its presence is an explicit controller choice: it replaces the checkout's
    sibling-inventory discovery even when it names no inventory provider.
    """
    path = controller_config_directory() / "config.json"
    if not path.exists():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ClientError(
            "invalid_controller_config",
            f"Controller configuration could not be read: {error}",
        ) from error
    if (
        not isinstance(document, dict)
        or document.get("schema") != CONTROLLER_CONFIG_SCHEMA
    ):
        raise ClientError(
            "invalid_controller_config",
            f"Controller configuration must use {CONTROLLER_CONFIG_SCHEMA}",
        )
    unknown = set(document) - {
        "schema", "targets", "inventoryProvider", "hostAttendance"
    }
    if unknown:
        raise ClientError(
            "invalid_controller_config",
            "Controller configuration has unsupported fields: "
            + ", ".join(sorted(unknown)),
        )
    for field in ("targets", "inventoryProvider"):
        value = document.get(field)
        if value is not None and (not isinstance(value, str) or not value):
            raise ClientError(
                "invalid_controller_config",
                f"Controller configuration {field} must be a nonempty path or null",
            )
    if document.get("hostAttendance") not in {None, *HOST_ATTENDANCE}:
        raise ClientError(
            "invalid_controller_config",
            "Controller configuration hostAttendance must be "
            + " or ".join(sorted(HOST_ATTENDANCE)),
        )
    return path, document


def controller_host_attendance() -> str | None:
    """Return whether someone may be using this controller, if declared."""
    config = controller_config()
    return config[1].get("hostAttendance") if config is not None else None


def controller_config_path(config: tuple[Path, dict[str, Any]], field: str) -> Path:
    path, document = config
    return (path.parent / Path(document[field]).expanduser()).resolve()


def provider_path(path_text: str | None = None) -> Path | None:
    value = path_text or os.environ.get("MACHINE_CONTROL_INVENTORY_PROVIDER")
    if value:
        return Path(value).expanduser().resolve()
    config = controller_config()
    if config is not None:
        if config[1].get("inventoryProvider") is None:
            return None
        return controller_config_path(config, "inventoryProvider")
    if (ROOT / "client-runtime.json").is_file():
        return None
    candidate = ROOT.parent / "dotfiles" / "testbeds" / "testbeds.py"
    return candidate if candidate.is_file() else None


def provider_command(path: Path) -> list[str]:
    command = launcher_command([str(path)], "auto")
    if command is None:
        raise ClientError(
            "inventory_provider_unavailable",
            "Private inventory provider launcher is unavailable",
        )
    return command


def provider_registry(path: Path) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            [*provider_command(path), "machine-control-registry"],
            encoding="utf-8",
            errors="backslashreplace",
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ClientError(
            "inventory_provider_failed",
            "Private inventory provider could not be executed",
        ) from error
    if completed.returncode != 0:
        raise ClientError(
            "inventory_provider_failed",
            "Private inventory provider rejected the registry request",
        )
    try:
        value = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise ClientError(
            "inventory_provider_failed",
            "Private inventory provider returned invalid JSON",
        ) from error
    if not isinstance(value, dict):
        raise ClientError(
            "inventory_provider_failed",
            "Private inventory provider returned an invalid registry",
        )
    return value


def load_registry(
    path_text: str | None, provider_text: str | None = None
) -> tuple[dict[str, dict[str, Any]], str]:
    """Resolve logical targets and name the kind of source that supplied them."""
    path: Path | None = None
    document: dict[str, Any] | None = None
    source = "defaults"
    if path_text:
        path = Path(path_text).expanduser().resolve()
        source = "argument"
    elif os.environ.get("MACHINE_CONTROL_TARGETS_FILE"):
        path = Path(
            os.environ["MACHINE_CONTROL_TARGETS_FILE"]
        ).expanduser().resolve()
        source = "environment"
    else:
        config = controller_config()
        if config is not None and config[1].get("targets") is not None:
            path = controller_config_path(config, "targets")
            source = "controller-config"
        elif (ROOT / "targets.local.json").exists():
            path = ROOT / "targets.local.json"
            source = "checkout"
        else:
            inventory_provider = provider_path(provider_text)
            if inventory_provider is not None:
                document = provider_registry(inventory_provider)
                source = "inventory-provider"

    defaults = DEFAULT_TARGETS
    if (ROOT / "client-runtime.json").is_file():
        defaults = {"host": DEFAULT_TARGETS["host"]}
    targets = {key: dict(value) for key, value in defaults.items()}
    if path is None and document is None:
        return targets, source
    if path is not None:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ClientError(
                "invalid_registry", f"Target registry could not be read: {error}"
            ) from error
    assert document is not None
    if not isinstance(document, dict) or document.get("schema") != TARGET_SCHEMA:
        raise ClientError(
            "invalid_registry", f"Target registry must use {TARGET_SCHEMA}"
        )
    if document.get("includeDefaults", False) is not True:
        # Private inventory describes remote machines; the local host needs no
        # inventory entry and must not disappear when one is configured.
        targets = (
            {"host": targets["host"]}
            if source == "inventory-provider" and "host" in targets
            else {}
        )
    configured = document.get("targets")
    if not isinstance(configured, dict):
        raise ClientError(
            "invalid_registry", "Target registry targets must be an object"
        )
    for alias, value in configured.items():
        if not isinstance(alias, str) or not alias or not isinstance(value, dict):
            raise ClientError(
                "invalid_registry",
                "Every target must have a nonempty alias and object value",
            )
        platform = value.get("platform")
        if source == "inventory-provider" and platform == "usb-hid":
            # The inventory also lists dongles consumed by the dedicated hid route.
            continue
        profile = value.get("profile")
        command = value.get("command")
        interface = value.get("interface", "machine-control-v0")
        environment = value.get("environment", {})
        controller_platforms = value.get("controllerPlatforms")
        launcher = value.get("launcher", "auto")
        claim_policy = value.get(
            "claimPolicy",
            (
                "required"
                if interface == "machine-control-v0"
                and platform in {"windows", "macos", "linux"}
                else "unsupported"
            ),
        )
        workspace_default_intent = value.get("workspaceDefaultIntent")
        if platform not in SUPPORTED_PLATFORMS:
            raise ClientError(
                "invalid_registry", f"Target '{alias}' has an unsupported platform"
            )
        if interface not in {"machine-control-v0", "native"}:
            raise ClientError(
                "invalid_registry", f"Target '{alias}' has an invalid interface"
            )
        if (
            not isinstance(controller_platforms, list)
            or not controller_platforms
            or not all(
                isinstance(item, str) and item in CONTROLLER_PLATFORMS
                for item in controller_platforms
            )
            or len(set(controller_platforms)) != len(controller_platforms)
        ):
            raise ClientError(
                "invalid_registry",
                f"Target '{alias}' has invalid controllerPlatforms",
            )
        if launcher not in LAUNCHERS:
            raise ClientError(
                "invalid_registry", f"Target '{alias}' has an invalid launcher"
            )
        if claim_policy not in CLAIM_POLICIES or (
            interface != "machine-control-v0" and claim_policy != "unsupported"
        ):
            raise ClientError(
                "invalid_registry", f"Target '{alias}' has an invalid claimPolicy"
            )
        if (
            workspace_default_intent is not None
            and workspace_default_intent not in WORKSPACE_INTENTS
        ):
            raise ClientError(
                "invalid_registry",
                f"Target '{alias}' has an invalid workspaceDefaultIntent",
            )
        if not isinstance(profile, str) or not profile:
            raise ClientError(
                "invalid_registry", f"Target '{alias}' requires a profile"
            )
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(item, str) and item for item in command)
        ):
            raise ClientError(
                "invalid_registry", f"Target '{alias}' requires a command array"
            )
        if not isinstance(environment, dict) or not all(
            isinstance(key, str)
            and key
            and isinstance(item, str)
            for key, item in environment.items()
        ):
            raise ClientError(
                "invalid_registry", f"Target '{alias}' has an invalid environment"
            )
        resolved = list(command)
        command_path = Path(resolved[0]).expanduser()
        if command_path.parent != Path(".") and not command_path.is_absolute():
            if path is None:
                raise ClientError(
                    "invalid_registry",
                    f"Target '{alias}' provider command must be absolute",
                )
            resolved[0] = str((path.parent / command_path).resolve())
        targets[alias] = {
            "platform": platform,
            "profile": profile,
            "interface": interface,
            "controllerPlatforms": list(controller_platforms),
            "launcher": launcher,
            "claimPolicy": claim_policy,
            "command": resolved,
            "environment": dict(environment),
        }
        if workspace_default_intent is not None:
            targets[alias]["workspaceDefaultIntent"] = workspace_default_intent
    return targets, source


def target_view(alias: str, target: dict[str, Any]) -> dict[str, Any]:
    current = controller_platform()
    view = {
        "logicalTarget": alias,
        "platform": target["platform"],
        "profile": target["profile"],
        "interface": target.get("interface", "machine-control-v0"),
        "controllerPlatform": current,
        "controllerPlatforms": list(target["controllerPlatforms"]),
        "controllerSupported": current in target["controllerPlatforms"],
        "claimPolicy": target.get("claimPolicy", "unsupported"),
    }
    if "workspaceDefaultIntent" in target:
        view["workspaceDefaultIntent"] = target["workspaceDefaultIntent"]
    if "_workspaceHandle" in target:
        view["workspaceHandle"] = target["_workspaceHandle"]
    return view


def command_available(target: dict[str, Any]) -> bool:
    return controller_supported(target) and resolved_adapter_command(target) is not None


def select_target(
    targets: dict[str, dict[str, Any]], alias: str | None
) -> tuple[str, dict[str, Any]]:
    if not alias:
        raise ClientError("target_required", "--target is required")
    if alias not in targets:
        raise ClientError(
            "target_not_found", f"Logical target '{alias}' is not configured"
        )
    target = targets[alias]
    if not controller_supported(target):
        raise ClientError(
            "controller_platform_unsupported",
            f"Testbed adapter for '{alias}' does not support this controller platform",
        )
    if resolved_adapter_command(target) is None:
        raise ClientError(
            "adapter_unavailable", f"Testbed adapter for '{alias}' is unavailable"
        )
    return alias, target


def run_adapter(
    target: dict[str, Any],
    arguments: list[str],
    *,
    accept_json_failure: bool = False,
    input_text: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], Any | None, int]:
    command = resolved_adapter_command(target)
    if command is None:
        raise ClientError("adapter_unavailable", "Testbed adapter is unavailable")
    started = time.monotonic()
    try:
        runner = subprocess.run
        scoped_options = {}
        if "_adapterTimeout" in target:
            from scoped_process import bounded_capture

            runner = bounded_capture
            scoped_options = {"timeout": target["_adapterTimeout"]}
        completed = runner(
            [*command, *arguments],
            # Adapters speak UTF-8 whatever this controller's locale is. An
            # escaped invalid byte stays readable in stderr and is not JSON.
            encoding="utf-8",
            errors="backslashreplace",
            **(scoped_options or {
                "capture_output": True, "check": False, "input": input_text,
            }),
            env={**os.environ, **target.get("environment", {})},
        )
    except subprocess.TimeoutExpired as error:
        raise ClientError(
            "adapter_timeout", "The scoped adapter operation timed out", 1
        ) from error
    except OSError as error:
        raise ClientError(
            "adapter_failed", f"Testbed adapter could not execute: {error}"
        ) from error
    elapsed_ms = int((time.monotonic() - started) * 1000)
    parsed = None
    if completed.stdout.strip():
        try:
            parsed = json.loads(completed.stdout)
        except json.JSONDecodeError:
            pass
    if completed.returncode != 0 and not (
        accept_json_failure and parsed is not None
    ):
        # Keep the adapter's operator diagnosis visible without copying its
        # possibly private detail into the minimized JSON refusal.
        if "_adapterTimeout" not in target:
            sys.stderr.write(completed.stderr)
        raise ClientError(
            "adapter_failed",
            f"Testbed adapter command failed with exit code {completed.returncode}",
            1,
        )
    return completed, parsed, elapsed_ms


def validate_doctor(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or value.get("schema") != DOCTOR_SCHEMA:
        raise ClientError(
            "invalid_doctor_result", f"Doctor must return {DOCTOR_SCHEMA}", 1
        )
    if not isinstance(value.get("ready"), bool):
        raise ClientError(
            "invalid_doctor_result", "Doctor ready must be boolean", 1
        )
    target = value.get("target")
    states = value.get("states")
    checks = value.get("checks")
    operations = value.get("lifecycleOperations")
    if not isinstance(target, dict) or not all(
        isinstance(target.get(key), str) and target[key]
        for key in ("platform", "profile")
    ):
        raise ClientError(
            "invalid_doctor_result", "Doctor target is incomplete", 1
        )
    if not isinstance(states, dict):
        raise ClientError("invalid_doctor_result", "Doctor states are missing", 1)
    common = {
        "power": POWER_STATES,
        "administration": READINESS_STATES,
        "semantic": READINESS_STATES,
        "capture": READINESS_STATES,
        "input": READINESS_STATES,
        "outer": OUTER_STATES,
    }
    for name, values in common.items():
        if states.get(name) not in values:
            raise ClientError(
                "invalid_doctor_result", f"Doctor state '{name}' is invalid", 1
            )
    kind = target.get("kind", "desktop")
    if kind == "desktop":
        specialized = {
            "desktop": DESKTOP_STATES,
            "resident": READINESS_STATES,
        }
    elif kind == "device":
        specialized = {
            "connection": READINESS_STATES,
            "boot": READINESS_STATES,
            "interaction": INTERACTION_STATES,
            "runner": READINESS_STATES,
        }
    else:
        raise ClientError(
            "invalid_doctor_result", "Doctor target kind is invalid", 1
        )
    for name, values in specialized.items():
        if states.get(name) not in values:
            raise ClientError(
                "invalid_doctor_result", f"Doctor state '{name}' is invalid", 1
            )
    if not isinstance(checks, list) or any(
        not isinstance(check, dict)
        or not isinstance(check.get("id"), str)
        or check.get("status") not in {"pass", "warn", "fail", "skip"}
        for check in checks
    ):
        raise ClientError("invalid_doctor_result", "Doctor checks are invalid", 1)
    if not isinstance(operations, list) or not all(
        isinstance(item, str) for item in operations
    ):
        raise ClientError(
            "invalid_doctor_result", "Doctor lifecycle operations are invalid", 1
        )
    if not isinstance(value.get("extensions"), dict):
        raise ClientError(
            "invalid_doctor_result", "Doctor extensions must be an object", 1
        )
    unlock = value["extensions"].get("unlock")
    if unlock is not None:
        validate_unlock_status(unlock)
    if "lockScreen" in value["extensions"]:
        validate_lock_screen_status(value["extensions"]["lockScreen"])
    lifecycle = value["extensions"].get("lifecycle")
    if lifecycle is not None:
        suspend = lifecycle.get("suspend") if isinstance(lifecycle, dict) else None
        availability = (
            suspend.get("availability") if isinstance(suspend, dict) else None
        )
        reasons = suspend.get("reasons") if isinstance(suspend, dict) else None
        if (
            not isinstance(lifecycle, dict)
            or not isinstance(suspend, dict)
            or availability not in {"available", "unavailable", "unknown"}
            or not isinstance(suspend.get("source"), str)
            or not suspend["source"]
            or not isinstance(reasons, list)
            or not all(isinstance(reason, str) for reason in reasons)
            or lifecycle.get("defaultDownAction")
            not in {"suspend", "guest-shutdown"}
            or (availability == "available") != ("suspend" in operations)
            or (
                lifecycle.get("defaultDownAction") == "suspend"
                and availability != "available"
            )
        ):
            raise ClientError(
                "invalid_doctor_result",
                "Doctor lifecycle capabilities are invalid",
                1,
            )
    return value


def validate_resident(value: Any, platform: str) -> dict[str, Any]:
    required = {
        "schema",
        "requestId",
        "operation",
        "accepted",
        "actualRoute",
        "generation",
        "hostInterference",
        "uncertainty",
        "elapsedMs",
    }
    if not isinstance(value, dict) or value.get("schema") != RESULT_SCHEMA:
        raise ClientError(
            "invalid_resident_result", f"Resident must return {RESULT_SCHEMA}", 1
        )
    compatibility_fields = []
    if platform == "windows" and "hostInterference" not in value:
        value["hostInterference"] = "none"
        compatibility_fields.append("hostInterference")
    missing = sorted(required - value.keys())
    if missing:
        raise ClientError(
            "invalid_resident_result",
            f"Resident result is missing: {', '.join(missing)}",
            1,
        )
    if not isinstance(value.get("accepted"), bool):
        raise ClientError(
            "invalid_resident_result", "Resident accepted must be boolean", 1
        )
    if compatibility_fields:
        value["_clientCompatibilityFields"] = compatibility_fields
    return value


def _nonnegative_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def validate_workspace_capabilities(value: Any) -> dict[str, Any]:
    top_keys = {"schema", "intents", "limits", "storage", "extensions"}
    if (
        not isinstance(value, dict)
        or value.get("schema") != WORKSPACE_CAPABILITIES_SCHEMA
        or set(value) != top_keys
    ):
        raise ClientError(
            "invalid_workspace_capabilities",
            f"Workspace capabilities must use {WORKSPACE_CAPABILITIES_SCHEMA}",
            1,
        )
    intents = value.get("intents")
    if not isinstance(intents, dict) or set(intents) != WORKSPACE_INTENTS:
        raise ClientError(
            "invalid_workspace_capabilities",
            "Workspace capabilities must describe every portable intent",
            1,
        )
    mechanism_keys = {
        "kind",
        "costClass",
        "sourceMustBeStopped",
        "concurrentWithSource",
    }
    for intent_name, intent in intents.items():
        if not isinstance(intent, dict) or set(intent) != {
            "availability", "retention", "mechanisms", "reasons"
        }:
            raise ClientError(
                "invalid_workspace_capabilities",
                f"Workspace intent '{intent_name}' is invalid",
                1,
            )
        availability = intent.get("availability")
        retention = intent.get("retention")
        mechanisms = intent.get("mechanisms")
        reasons = intent.get("reasons")
        if availability not in {"available", "unavailable"}:
            raise ClientError(
                "invalid_workspace_capabilities",
                f"Workspace intent '{intent_name}' availability is invalid",
                1,
            )
        expected_retention = (
            "discardOnRelease" if intent_name == "isolated" else "retained"
        )
        if retention != expected_retention:
            raise ClientError(
                "invalid_workspace_capabilities",
                f"Workspace intent '{intent_name}' retention is invalid",
                1,
            )
        if (
            not isinstance(mechanisms, list)
            or (availability == "available") != bool(mechanisms)
            or not isinstance(reasons, list)
            or not all(isinstance(reason, str) and reason for reason in reasons)
        ):
            raise ClientError(
                "invalid_workspace_capabilities",
                f"Workspace intent '{intent_name}' support detail is invalid",
                1,
            )
        seen: set[str] = set()
        for mechanism in mechanisms:
            if not isinstance(mechanism, dict) or set(mechanism) != mechanism_keys:
                raise ClientError(
                    "invalid_workspace_capabilities",
                    f"Workspace intent '{intent_name}' mechanism is invalid",
                    1,
                )
            kind = mechanism.get("kind")
            if kind not in WORKSPACE_MECHANISMS or kind in seen:
                raise ClientError(
                    "invalid_workspace_capabilities",
                    f"Workspace intent '{intent_name}' mechanism kind is invalid",
                    1,
                )
            seen.add(kind)
            if mechanism.get("costClass") not in {
                "overlay", "copy_on_write", "full_copy", "unknown"
            } or not all(
                isinstance(mechanism.get(field), bool)
                for field in ("sourceMustBeStopped", "concurrentWithSource")
            ):
                raise ClientError(
                    "invalid_workspace_capabilities",
                    f"Workspace intent '{intent_name}' mechanism detail is invalid",
                    1,
                )
    limits = value.get("limits")
    if not isinstance(limits, dict) or set(limits) != {
        "maxTemporaryWorkspaces",
        "maxRetainedWorkspaces",
        "fullCopyFallback",
    }:
        raise ClientError(
            "invalid_workspace_capabilities", "Workspace limits are invalid", 1
        )
    if (
        not _nonnegative_integer(limits.get("maxTemporaryWorkspaces"))
        or not _nonnegative_integer(limits.get("maxRetainedWorkspaces"))
        or limits["maxRetainedWorkspaces"] < 1
        or limits.get("fullCopyFallback")
        not in {"prohibited", "explicit", "allowed"}
    ):
        raise ClientError(
            "invalid_workspace_capabilities", "Workspace limits are invalid", 1
        )
    storage = value.get("storage")
    if not isinstance(storage, dict) or not set(storage).issubset(
        {"measurement", "freeBytes"}
    ) or "measurement" not in storage:
        raise ClientError(
            "invalid_workspace_capabilities", "Workspace storage is invalid", 1
        )
    free_bytes = storage.get("freeBytes")
    if storage.get("measurement") not in {
        "exact", "estimate", "unavailable"
    } or (free_bytes is not None and not _nonnegative_integer(free_bytes)):
        raise ClientError(
            "invalid_workspace_capabilities", "Workspace storage is invalid", 1
        )
    if not isinstance(value.get("extensions"), dict):
        raise ClientError(
            "invalid_workspace_capabilities",
            "Workspace extensions must be an object",
            1,
        )
    return value


def _valid_workspace_handle(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(
        r"w-[A-Za-z0-9][A-Za-z0-9._-]{7,127}", value
    ) is not None


def _valid_claim_id(value: Any) -> bool:
    return isinstance(value, str) and CLAIM_PATTERN.fullmatch(value) is not None


def _claim_id_shape(value: Any) -> str:
    """Explain a malformed claim ID; agents commonly truncate when copying."""
    body = value[2:] if isinstance(value, str) and value.startswith("c-") else None
    found = (
        "it does not start with c-" if body is None
        else f"it has {len(body)} characters after c-"
        if len(body) != 24
        else "it contains characters other than 0-9 and a-f"
    )
    return (
        "Claim IDs are c- followed by 24 lowercase hexadecimal characters; "
        f"{found}. Copy data.claim.claimId from claim acquire exactly"
    )


def _valid_claim_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not value.endswith("Z"):
        return False
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return False
    return True


def _validate_claim_descriptor(value: Any) -> None:
    if not isinstance(value, dict) or set(value) != {
        "claimId", "mode", "useClass", "generation", "claimant", "reason",
        "acquiredAt", "renewedAt", "expiresAt", "maxExpiresAt",
        "remainingSeconds",
    }:
        raise ClientError(
            "invalid_claim_result", "Target-use claim descriptor is invalid", 1
        )
    claimant = value.get("claimant")
    if (
        not isinstance(claimant, dict)
        or not {"authority", "id", "assurance", "metadata"}.issubset(claimant)
        or not set(claimant).issubset({
            "authority", "id", "assurance", "metadata", "sessionId", "label"
        })
        or claimant.get("assurance") != "self_asserted"
        or not isinstance(claimant.get("authority"), str)
        or not claimant["authority"]
        or not isinstance(claimant.get("id"), str)
        or not claimant["id"]
        or not isinstance(claimant.get("metadata"), dict)
        or not all(
            isinstance(key, str)
            and key
            and isinstance(item, str)
            for key, item in claimant["metadata"].items()
        )
        or any(
            key in claimant
            and (not isinstance(claimant[key], str) or not claimant[key])
            for key in ("sessionId", "label")
        )
    ):
        raise ClientError(
            "invalid_claim_result", "Target-use claimant projection is invalid", 1
        )
    if (
        not _valid_claim_id(value.get("claimId"))
        or value.get("mode") != "exclusive"
        or value.get("useClass") not in CLAIM_USE_CLASSES
        or not isinstance(value.get("generation"), int)
        or isinstance(value.get("generation"), bool)
        or value["generation"] < 1
        or not isinstance(value.get("reason"), str)
        or not value["reason"]
        or not all(
            _valid_claim_timestamp(value.get(key))
            for key in ("acquiredAt", "renewedAt", "expiresAt", "maxExpiresAt")
        )
        or not _nonnegative_integer(value.get("remainingSeconds"))
    ):
        raise ClientError(
            "invalid_claim_result", "Target-use claim value is invalid", 1
        )


def validate_claim_capabilities(value: Any) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or set(value) != {
            "schema", "mode", "useClasses", "durations", "claimant",
            "resourceBinding", "queueing",
        }
        or value.get("schema") != CLAIM_CAPABILITIES_SCHEMA
        or value.get("mode") != "exclusive"
        or value.get("resourceBinding") != "exact_private_identity"
        or value.get("queueing") is not False
    ):
        raise ClientError(
            "invalid_claim_capabilities",
            f"Claim capabilities must use {CLAIM_CAPABILITIES_SCHEMA}",
            1,
        )
    use_classes = value.get("useClasses")
    if (
        not isinstance(use_classes, dict)
        or set(use_classes) != {"supported", "default"}
        or use_classes.get("supported") != ["ordinary", "disruptive"]
        or use_classes.get("default") != "ordinary"
    ):
        raise ClientError(
            "invalid_claim_capabilities", "Claim use-class policy is invalid", 1
        )
    durations = value.get("durations")
    if not isinstance(durations, dict) or set(durations) != {
        "defaultSeconds", "minimumSeconds", "maximumSeconds",
        "maximumLifetimeSeconds",
    }:
        raise ClientError(
            "invalid_claim_capabilities", "Claim duration policy is invalid", 1
        )
    minimum = durations.get("minimumSeconds")
    default = durations.get("defaultSeconds")
    maximum = durations.get("maximumSeconds")
    lifetime = durations.get("maximumLifetimeSeconds")
    if (
        not all(
            isinstance(item, int) and not isinstance(item, bool) and item >= 1
            for item in (minimum, default, maximum, lifetime)
        )
        or not minimum <= default <= maximum <= lifetime
    ):
        raise ClientError(
            "invalid_claim_capabilities", "Claim duration policy is invalid", 1
        )
    claimant = value.get("claimant")
    if (
        not isinstance(claimant, dict)
        or set(claimant) != {
            "assurance", "maximumMetadataEntries", "maximumMetadataBytes"
        }
        or claimant.get("assurance") != ["self_asserted"]
        or not _nonnegative_integer(claimant.get("maximumMetadataEntries"))
        or not _nonnegative_integer(claimant.get("maximumMetadataBytes"))
    ):
        raise ClientError(
            "invalid_claim_capabilities", "Claimant limits are invalid", 1
        )
    return value


def _validate_claim_status_data(value: Any) -> None:
    if not isinstance(value, dict) or value.get("state") not in {
        "available", "held"
    }:
        raise ClientError(
            "invalid_claim_result", "Target-use claim state is invalid", 1
        )
    if value["state"] == "available":
        if set(value) != {"state", "generation"} or not _nonnegative_integer(
            value.get("generation")
        ):
            raise ClientError(
                "invalid_claim_result", "Available claim state is invalid", 1
            )
        return
    if set(value) != {"state", "claim"}:
        raise ClientError(
            "invalid_claim_result", "Held claim state is invalid", 1
        )
    _validate_claim_descriptor(value["claim"])


def validate_claim_result(value: Any, operation: str) -> dict[str, Any]:
    allowed = {
        "schema", "operation", "accepted", "uncertainty", "data",
        "errorCode", "message",
    }
    if (
        not isinstance(value, dict)
        or value.get("schema") != CLAIM_RESULT_SCHEMA
        or value.get("operation") != operation
        or not set(value).issubset(allowed)
        or not isinstance(value.get("accepted"), bool)
        or value.get("uncertainty") != "none"
        or not isinstance(value.get("data"), dict)
    ):
        raise ClientError(
            "invalid_claim_result",
            f"Claim result must use {CLAIM_RESULT_SCHEMA}",
            1,
        )
    data = value["data"]
    if not value["accepted"]:
        if (
            not isinstance(value.get("errorCode"), str)
            or not value["errorCode"]
            or not isinstance(value.get("message"), str)
            or not value["message"]
        ):
            raise ClientError(
                "invalid_claim_result", "Target-use claim refusal is invalid", 1
            )
        if data:
            _validate_claim_status_data(data)
        return value
    if "errorCode" in value or "message" in value:
        raise ClientError(
            "invalid_claim_result", "Accepted claim result has an error", 1
        )
    if operation in {"acquire", "status", "renew"}:
        _validate_claim_status_data(data)
        if operation != "status" and data["state"] != "held":
            raise ClientError(
                "invalid_claim_result", "Claim operation did not return a holder", 1
            )
    elif operation == "check":
        if (
            set(data) != {"state", "claimId", "generation", "expiresAt"}
            or data.get("state") != "held"
            or not _valid_claim_id(data.get("claimId"))
            or not isinstance(data.get("generation"), int)
            or isinstance(data.get("generation"), bool)
            or data["generation"] < 1
            or not _valid_claim_timestamp(data.get("expiresAt"))
        ):
            raise ClientError(
                "invalid_claim_result", "Claim validation result is invalid", 1
            )
    elif operation == "release":
        if (
            set(data) != {"claimId", "generation", "disposition"}
            or not _valid_claim_id(data.get("claimId"))
            or not _nonnegative_integer(data.get("generation"))
            or data.get("disposition") not in {"released", "alreadyReleased"}
        ):
            raise ClientError(
                "invalid_claim_result", "Claim release result is invalid", 1
            )
    return value


def _validate_workspace_item(value: Any) -> None:
    if not isinstance(value, dict) or set(value) != {
        "handle", "intent", "actualMechanism", "retention", "state", "cleanup"
    }:
        raise ClientError(
            "invalid_workspace_result", "Workspace inventory item is invalid", 1
        )
    if (
        not _valid_workspace_handle(value.get("handle"))
        or value.get("intent") not in WORKSPACE_INTENTS
        or value.get("actualMechanism") not in WORKSPACE_MECHANISMS
        or value.get("retention") not in {"retained", "discardOnRelease"}
        or value.get("state") not in {"off", "running", "unknown"}
        or value.get("cleanup") not in {"none", "release", "pending"}
    ):
        raise ClientError(
            "invalid_workspace_result", "Workspace inventory item is invalid", 1
        )


def validate_workspace_result(value: Any, operation: str) -> dict[str, Any]:
    allowed_keys = {
        "schema", "operation", "accepted", "uncertainty", "data",
        "errorCode", "message",
    }
    if (
        not isinstance(value, dict)
        or value.get("schema") != WORKSPACE_RESULT_SCHEMA
        or value.get("operation") != operation
        or not set(value).issubset(allowed_keys)
        or not isinstance(value.get("accepted"), bool)
        or value.get("uncertainty") not in {"none", "bounded", "unknown"}
        or not isinstance(value.get("data"), dict)
    ):
        raise ClientError(
            "invalid_workspace_result",
            f"Workspace result must use {WORKSPACE_RESULT_SCHEMA}",
            1,
        )
    data = value["data"]
    if not value["accepted"]:
        if (
            not isinstance(value.get("errorCode"), str)
            or not value["errorCode"]
            or not isinstance(value.get("message"), str)
            or not value["message"]
        ):
            raise ClientError(
                "invalid_workspace_result", "Workspace refusal is invalid", 1
            )
        if data:
            _validate_claim_status_data(data)
            if data["state"] != "held":
                raise ClientError(
                    "invalid_workspace_result",
                    "Workspace conflict holder is invalid",
                    1,
                )
        return value
    if "errorCode" in value or "message" in value:
        raise ClientError(
            "invalid_workspace_result", "Accepted workspace result has an error", 1
        )
    if operation == "acquire":
        base_fields = {
            "handle", "requestedIntent", "actualMechanism", "retention",
            "cleanup", "storage",
        }
        data_fields = set(data)
        if (
            data_fields != base_fields
            and data_fields != base_fields | {"claim"}
        ) or not _valid_workspace_handle(data.get("handle")):
            raise ClientError(
                "invalid_workspace_result", "Workspace acquisition is invalid", 1
            )
        storage = data.get("storage")
        if (
            data.get("requestedIntent") not in WORKSPACE_INTENTS
            or data.get("actualMechanism") not in WORKSPACE_MECHANISMS
            or data.get("retention") not in {"retained", "discardOnRelease"}
            or data.get("cleanup")
            not in {"none", "explicitRelease", "providerDiscardOnStop"}
            or not isinstance(storage, dict)
            or set(storage) != {"costClass", "measurement", "preflight"}
            or storage.get("costClass")
            not in {"overlay", "copy_on_write", "full_copy", "unknown"}
            or storage.get("measurement")
            not in {"exact", "estimate", "unavailable"}
            or storage.get("preflight") not in {"pass", "warn", "unavailable"}
        ):
            raise ClientError(
                "invalid_workspace_result", "Workspace acquisition is invalid", 1
            )
        if "claim" in data:
            _validate_claim_descriptor(data["claim"])
    elif operation == "inventory":
        if set(data) != {"workspaces", "counts"}:
            raise ClientError(
                "invalid_workspace_result", "Workspace inventory is invalid", 1
            )
        workspaces = data.get("workspaces")
        counts = data.get("counts")
        if (
            not isinstance(workspaces, list)
            or not isinstance(counts, dict)
            or set(counts) != {"temporary", "retained"}
            or not all(_nonnegative_integer(counts.get(key)) for key in counts)
        ):
            raise ClientError(
                "invalid_workspace_result", "Workspace inventory is invalid", 1
            )
        for item in workspaces:
            _validate_workspace_item(item)
    elif operation == "release":
        if (
            set(data) != {"handle", "disposition"}
            or not _valid_workspace_handle(data.get("handle"))
            or data.get("disposition")
            not in {"retained", "discarded", "alreadyAbsent"}
        ):
            raise ClientError(
                "invalid_workspace_result", "Workspace release is invalid", 1
            )
    elif operation == "gc":
        if set(data) != {"dryRun", "candidates", "count"}:
            raise ClientError(
                "invalid_workspace_result", "Workspace GC result is invalid", 1
            )
        candidates = data.get("candidates")
        if (
            data.get("dryRun") is not True
            or not isinstance(candidates, list)
            or not _nonnegative_integer(data.get("count"))
            or data["count"] != len(candidates)
        ):
            raise ClientError(
                "invalid_workspace_result", "Workspace GC result is invalid", 1
            )
        for item in candidates:
            _validate_workspace_item(item)
    return value


def normalize_power(raw: str) -> str:
    lowered = raw.strip().lower()
    if lowered in {"started", "running"}:
        return "running"
    if lowered in {"stopped", "off"}:
        return "off"
    if lowered in {"suspended", "paused", "saved"}:
        return "suspended"
    if lowered == "starting":
        return "starting"
    return "unknown"


def target_result(
    alias: str,
    target: dict[str, Any],
    operation: str,
    data: dict[str, Any],
    elapsed_ms: int,
) -> dict[str, Any]:
    return {
        "schema": TARGET_RESULT_SCHEMA,
        "operation": f"target.{operation}",
        "accepted": True,
        "target": target_view(alias, target),
        "adapter": {
            "kind": "authoritative_testbed",
            "elapsedMs": elapsed_ms,
        },
        "data": data,
    }


def readiness_observation(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "ready": value["ready"],
        "states": value["states"],
        "resident": value.get("resident"),
    }


def ensure_ready(alias: str, target: dict[str, Any]) -> int:
    initial, _ = doctor(alias, target)
    elapsed_ms = initial["adapter"]["elapsedMs"]
    actions: list[dict[str, str]] = []
    final = initial
    completion = "ready" if initial["ready"] else "repair_required"

    if not initial["ready"] and initial["states"]["power"] in {
        "off", "suspended", "starting"
    }:
        if "up" not in initial["lifecycleOperations"]:
            raise ClientError(
                "readiness_start_unsupported",
                "The target does not declare an ordinary start operation",
            )
        try:
            _, _, start_ms = run_adapter(target, ["up"])
            elapsed_ms += start_ms
            actions.append({
                "id": "start",
                "adapterOperation": "up",
                "status": "completed",
            })
        except ClientError as error:
            if error.code != "adapter_failed":
                raise
            actions.append({
                "id": "start",
                "adapterOperation": "up",
                "status": "reportedFailed",
            })
            final, _ = doctor(alias, target)
            elapsed_ms += final["adapter"]["elapsedMs"]
            data = {
                "ready": final["ready"],
                "completion": (
                    "ready_with_adapter_error"
                    if final["ready"]
                    else "action_failed"
                ),
                "initial": readiness_observation(initial),
                "actions": actions,
                "final": readiness_observation(final),
                "uncertainty": "bounded",
                "errorCode": "readiness_action_reported_failure",
            }
            emit(target_result(
                alias, target, "ensure-ready", data, elapsed_ms
            ))
            return 0 if final["ready"] else 1
        final, _ = doctor(alias, target)
        elapsed_ms += final["adapter"]["elapsedMs"]
        completion = "ready" if final["ready"] else "repair_required"

    data: dict[str, Any] = {
        "ready": final["ready"],
        "completion": completion,
        "initial": readiness_observation(initial),
        "actions": actions,
        "final": readiness_observation(final),
        "uncertainty": "none",
    }
    if not final["ready"]:
        data["errorCode"] = "readiness_repair_required"
        if (
            target.get("interface", "machine-control-v0") == "machine-control-v0"
            and target["platform"] in MAINTENANCE_ADAPTERS
        ):
            data["recommendedActions"] = [{
                "operation": "maintenance.audit",
                "profile": "development",
                "mutatesTarget": False,
            }]
    emit(target_result(alias, target, "ensure-ready", data, elapsed_ms))
    return 0 if final["ready"] else 1


def candidate_assertion(target: dict[str, Any]) -> tuple[dict[str, Any], int]:
    _, parsed, elapsed_ms = run_adapter(target, ["candidate-status", "--json"])
    if not isinstance(parsed, dict) or parsed.get("schema") != CANDIDATE_ASSERTION_SCHEMA:
        raise ClientError(
            "invalid_candidate_assertion",
            "Candidate assertion has an invalid schema",
            1,
        )
    expected = {
        "identityPin": "verified",
        "role": "candidate",
        "workspaceOwnership": "clear",
    }
    if any(parsed.get(key) != value for key, value in expected.items()):
        raise ClientError(
            "candidate_not_qualified",
            "The adapter did not verify an unowned exact candidate target",
            1,
        )
    power = parsed.get("powerState")
    if power not in POWER_STATES:
        raise ClientError(
            "invalid_candidate_assertion",
            "Candidate assertion has an invalid power state",
            1,
        )
    if set(parsed) != {
        "schema", "identityPin", "role", "powerState", "workspaceOwnership"
    }:
        raise ClientError(
            "invalid_candidate_assertion",
            "Candidate assertion contains unexpected fields",
            1,
        )
    return parsed, elapsed_ms


def candidate_result(
    alias: str,
    target: dict[str, Any],
    operation: str,
    assertion: dict[str, Any],
    readiness: dict[str, Any],
    actions: list[dict[str, str]],
    elapsed_ms: int,
    eligible: bool,
) -> dict[str, Any]:
    return target_result(
        alias,
        target,
        operation,
        {
            "identityPin": assertion["identityPin"],
            "role": assertion["role"],
            "workspaceOwnership": assertion["workspaceOwnership"],
            "readiness": readiness_observation(readiness),
            "actions": actions,
            "finalPowerState": assertion["powerState"],
            "eligibleForPrivatePromotion": eligible,
            "uncertainty": "none",
        },
        elapsed_ms,
    )


def handle_candidate(
    alias: str, target: dict[str, Any], operation: str
) -> int:
    if "_workspaceHandle" in target:
        raise ClientError(
            "candidate_inventory_target_required",
            "Candidate promotion requires the private inventory target, "
            "not a workspace handle",
        )
    assertion, elapsed_ms = candidate_assertion(target)
    if assertion["powerState"] != "running":
        raise ClientError(
            "candidate_must_be_running",
            "Candidate validation requires a running exact target",
            1,
        )
    readiness, _ = doctor(alias, target)
    elapsed_ms += readiness["adapter"]["elapsedMs"]
    if not readiness["ready"]:
        emit(candidate_result(
            alias, target, operation, assertion, readiness, [], elapsed_ms, False
        ))
        return 1
    if operation == "validate-candidate":
        emit(candidate_result(
            alias, target, operation, assertion, readiness, [], elapsed_ms, False
        ))
        return 0

    if target["platform"] == "linux":
        elapsed_ms += require_linux_credential_handoff(target, "verify")
    _, _, shutdown_ms = run_adapter(target, ["shutdown"])
    stopped, stopped_ms = candidate_assertion(target)
    elapsed_ms += shutdown_ms + stopped_ms
    if stopped["powerState"] != "off":
        raise ClientError(
            "candidate_not_stopped",
            "Candidate did not reach the required stopped handoff state",
            1,
        )
    if target["platform"] == "linux":
        elapsed_ms += require_linux_credential_handoff(target, "status")
    actions = [{
        "id": "clean-shutdown",
        "adapterOperation": "shutdown",
        "status": "completed",
    }]
    emit(candidate_result(
        alias, target, operation, stopped, readiness, actions, elapsed_ms, True
    ))
    return 0


def require_linux_credential_handoff(target: dict[str, Any], operation: str) -> int:
    completed, observation, elapsed_ms = run_adapter(
        target, ["credential", operation, "--json"], accept_json_failure=True
    )
    if (completed.returncode != 0 or not isinstance(observation, dict)
            or set(observation) != {"schema", "ready", "profile", "evidence"}
            or observation.get("schema") != "linuxvm-credential-handoff/v0"
            or observation.get("ready") is not True
            or (observation.get("profile"), observation.get("evidence")) not in (
                ("password", "guest_password_hash_verified"),
                ("password-free", "explicit_locked_password_profile_verified"))):
        raise ClientError(
            "credential_handoff_required",
            "Linux promotion requires a verified canonical stored password "
            "or an explicitly verified password-free appliance profile", 1,
        )
    return elapsed_ms


def doctor(alias: str, target: dict[str, Any]) -> tuple[dict[str, Any], int]:
    maintenance = MAINTENANCE_ADAPTERS.get(target["platform"], {})
    arguments = maintenance.get("doctorArguments", ["doctor", "--json"])
    completed, parsed, elapsed_ms = run_adapter(
        target, arguments, accept_json_failure=True
    )
    del completed
    value = validate_doctor(parsed)
    if value["target"]["platform"] != target["platform"]:
        raise ClientError(
            "doctor_target_mismatch",
            "Doctor platform does not match selected target",
            1,
        )
    value["target"] = {**value["target"], "logicalTarget": alias}
    value["adapter"] = {
        "kind": "authoritative_testbed",
        "elapsedMs": elapsed_ms,
    }
    annotate_locked_console(value)
    return value, 0 if value["ready"] else 1


LOCKED_STATE_CHECKS = frozenset({"desktop", "semantic", "input"})


def annotate_locked_console(value: dict[str, Any]) -> None:
    """Tell an agent what works on a locked console before it asks a person.

    `ready` keeps meaning ordinary unlocked readiness. The guidance only
    restates the resident's normalized routes; it grants nothing.
    """
    routes = value.get("extensions", {}).get("lockedConsole")
    if value["states"].get("desktop") != "locked" or not isinstance(routes, dict):
        return
    browser = routes.get("browser") == "available"
    desktop = routes.get("desktop") == "prepared_console"
    parts = ["The console is locked."]
    if browser:
        parts.append("Browser commands work now without unlocking.")
    if desktop:
        parts.append("For Desktop work, or anything that needs the session unlocked, hold "
                     "`control stream --surface desktop --prepared-console`: it unlocks behind "
                     "covers and relocks when the owner ends.")
    if browser or desktop:
        parts.append("Do not ask the person to unlock.")
    elif routes.get("access") == "off":
        parts.append("Desktop and Browser access are Off, as after Machine Control restarts. "
                     "Only the person can turn access on, from an unlocked console.")
    else:
        parts.append("No locked route is ready. The person must unlock, or enable Browser "
                     "while locked or prepared locked use in Machine Control Settings.")
    value["checks"].append({"id": "locked_console", "status": "pass" if browser or desktop else "warn",
                            "summary": " ".join(parts)})
    if desktop:
        for check in value["checks"]:
            if check.get("id") in LOCKED_STATE_CHECKS and check.get("status") == "fail":
                check["status"] = "warn"
                check["summary"] = str(check.get("summary", "")) + " (locked; see locked_console)"


def maintenance_spec(target: dict[str, Any]) -> dict[str, Any]:
    spec = MAINTENANCE_ADAPTERS.get(target["platform"])
    if spec is None:
        raise ClientError(
            "unsupported_maintenance_platform",
            "This platform does not declare appliance maintenance operations",
        )
    if target.get("interface", "machine-control-v0") != spec["interface"]:
        raise ClientError(
            "unsupported_maintenance_interface",
            "This target interface does not expose the declared maintenance surface",
        )
    return spec


def maintenance_capabilities(
    alias: str, target: dict[str, Any]
) -> dict[str, Any]:
    spec = maintenance_spec(target)
    return {
        "schema": MAINTENANCE_CAPABILITIES_SCHEMA,
        "target": target_view(alias, target),
        "profiles": list(spec["profiles"]),
        "operations": {
            name: dict(capability)
            for name, capability in spec["operations"].items()
        },
    }


def _maintenance_checks(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ClientError(
            "invalid_maintenance_result",
            "Platform maintenance checks must be an array",
            1,
        )
    allowed = {
        "id", "required", "status", "healthy", "observed", "state", "repair"
    }
    projected: list[dict[str, Any]] = []
    for check in value:
        if not isinstance(check, dict) or not isinstance(check.get("id"), str):
            raise ClientError(
                "invalid_maintenance_result",
                "Platform maintenance checks are invalid",
                1,
            )
        item = {key: check[key] for key in allowed if key in check}
        if not all(
            isinstance(item.get(key), bool)
            for key in ("required", "healthy")
            if key in item
        ) or not all(
            isinstance(item.get(key), str)
            for key in ("status", "observed", "state", "repair")
            if key in item
        ):
            raise ClientError(
                "invalid_maintenance_result",
                "Platform maintenance check fields are invalid",
                1,
            )
        projected.append(item)
    return projected


def validate_maintenance_result(
    value: Any,
    target: dict[str, Any],
    operation: str,
    profile: str,
    reboot_requested: bool = False,
) -> dict[str, Any]:
    spec = maintenance_spec(target)
    schema_key = (
        "certificationSchema" if operation == "certify" else "orchestrationSchema"
    )
    if not isinstance(value, dict) or value.get("schema") != spec[schema_key]:
        raise ClientError(
            "invalid_maintenance_result",
            f"Platform maintenance must return {spec[schema_key]}",
            1,
        )
    if not isinstance(value.get("healthy"), bool):
        raise ClientError(
            "invalid_maintenance_result",
            "Platform maintenance healthy must be boolean",
            1,
        )

    if operation == "certify":
        if value["healthy"] and (
            value.get("profile") != profile or value.get("final_power") != "off"
        ):
            raise ClientError(
                "invalid_maintenance_result",
                "Healthy certification did not prove its profile and stopped state",
                1,
            )
        if value["healthy"]:
            source = value.get("source")
            guest = value.get("guest_checks")
            reboot = value.get("reboot")
            reboot_observed = isinstance(reboot, dict) and any(
                reboot.get(key) is True
                for key in (
                    "observed", "changedBootIdObserved",
                    "changedBootEpochObserved",
                )
            )
            if (
                not isinstance(source, dict)
                or not all(
                    isinstance(source.get(key), str) and source[key]
                    for key in ("revision", "archive_sha256")
                )
                or not isinstance(guest, dict)
                or guest.get("healthy") is not True
                or guest.get("source_digest_match") is not True
                or guest.get("portable_checks") != "passed"
                or guest.get("native_checks") != "passed"
                or guest.get("staging_removed") is not True
                or not reboot_observed
            ):
                raise ClientError(
                    "invalid_maintenance_result",
                    "Healthy certification evidence is incomplete",
                    1,
                )
        return value

    if value.get("operation") != operation:
        raise ClientError(
            "invalid_maintenance_result",
            "Platform maintenance operation does not match the request",
            1,
        )
    reboot = value.get("reboot")
    if not isinstance(reboot, dict) or not all(
        isinstance(reboot.get(key), bool) for key in ("requested", "observed")
    ) or reboot.get("requested") is not reboot_requested:
        raise ClientError(
            "invalid_maintenance_result",
            "Platform maintenance reboot evidence is invalid",
            1,
        )
    post_update = value.get("post_update")
    if post_update is not None:
        if (
            not isinstance(post_update, dict)
            or post_update.get("schema") != spec["postUpdateSchema"]
            or post_update.get("profile") != profile
            or not isinstance(post_update.get("healthy"), bool)
        ):
            raise ClientError(
                "invalid_maintenance_result",
                "Platform post-update evidence is invalid",
                1,
            )
        _maintenance_checks(post_update.get("checks"))
    doctor_result = value.get("doctor")
    if doctor_result is not None and (
        not isinstance(doctor_result, dict)
        or doctor_result.get("schema") != DOCTOR_SCHEMA
        or not isinstance(doctor_result.get("ready"), bool)
    ):
        raise ClientError(
            "invalid_maintenance_result",
            "Platform maintenance doctor evidence is invalid",
            1,
        )
    if value["healthy"] and (
        not isinstance(post_update, dict)
        or post_update.get("healthy") is not True
        or not isinstance(doctor_result, dict)
        or (
            spec["requiresDoctorReady"]
            and doctor_result.get("ready") is not True
        )
        or (reboot_requested and reboot.get("observed") is not True)
    ):
        raise ClientError(
            "invalid_maintenance_result",
            "Healthy maintenance evidence is incomplete",
            1,
        )
    return value


def _maintenance_projection(
    value: dict[str, Any], operation: str, profile: str
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "profile": profile,
        "healthy": value["healthy"],
        "platformResultSchema": value["schema"],
    }
    if operation != "certify":
        data["route"] = value.get("route", "unknown")
        data["reboot"] = value["reboot"]
        post_update = value.get("post_update")
        if isinstance(post_update, dict):
            data["checks"] = _maintenance_checks(post_update["checks"])
            repairs = post_update.get("repairs")
            if isinstance(repairs, list):
                data["repairs"] = [
                    {
                        key: item[key]
                        for key in ("id", "status")
                        if key in item
                    }
                    for item in repairs
                    if isinstance(item, dict)
                ]
        doctor_result = value.get("doctor")
        if isinstance(doctor_result, dict):
            data["readiness"] = {
                "ready": doctor_result["ready"],
                "states": doctor_result.get("states", {}),
            }
    else:
        source = value.get("source")
        if isinstance(source, dict):
            data["source"] = {
                key: source[key]
                for key in ("revision", "archive_sha256")
                if isinstance(source.get(key), str)
            }
        reboot = value.get("reboot")
        data["reboot"] = {
            "observed": bool(
                isinstance(reboot, dict)
                and (
                    reboot.get("observed") is True
                    or reboot.get("changedBootIdObserved") is True
                    or reboot.get("changedBootEpochObserved") is True
                )
            )
        }
        guest = value.get("guest_checks")
        if isinstance(guest, dict):
            data["guestChecks"] = {
                key: guest[key]
                for key in (
                    "schema", "healthy", "source_digest_match",
                    "portable_checks", "native_checks", "staging_removed",
                    "failure",
                )
                if key in guest
            }
        if isinstance(value.get("final_power"), str):
            data["finalPower"] = value["final_power"]
        if isinstance(value.get("failed_stage"), str):
            data["failedStage"] = value["failed_stage"]
    if isinstance(value.get("failure"), str):
        data["failure"] = value["failure"]
    return data


def handle_maintenance(
    alias: str, target: dict[str, Any], arguments: list[str]
) -> int:
    if not arguments:
        raise ClientError("usage", "maintenance requires an operation")
    operation = arguments[0]
    if operation == "capabilities":
        if len(arguments) != 1:
            raise ClientError("usage", "maintenance capabilities takes no options")
        emit(maintenance_capabilities(alias, target))
        return 0
    if operation not in {"audit", "repair", "certify"}:
        raise ClientError(
            "unsupported_maintenance_operation",
            f"Unsupported maintenance operation '{operation}'",
        )
    spec = maintenance_spec(target)
    capability = spec["operations"][operation]
    if capability["availability"] != "available":
        raise ClientError(
            "maintenance_operation_unavailable",
            f"Maintenance operation '{operation}' is unavailable for this platform",
        )
    profile = spec["defaultProfile"]
    reboot = False
    index = 1
    while index < len(arguments):
        option = arguments[index]
        if option == "--profile" and index + 1 < len(arguments):
            profile = arguments[index + 1]
            if profile not in spec["profiles"]:
                raise ClientError(
                    "invalid_maintenance_profile",
                    "Maintenance profile is not supported by this platform",
                )
            index += 2
            continue
        if option == "--reboot":
            reboot = True
            index += 1
            continue
        raise ClientError("usage", f"Unsupported maintenance option '{option}'")
    if reboot and (
        operation != "repair" or capability["reboot"] == "prohibited"
    ):
        raise ClientError(
            "invalid_maintenance_reboot",
            "--reboot is valid only with maintenance repair",
        )
    if capability["requiresExactCandidate"] and "_workspaceHandle" in target:
        raise ClientError(
            "maintenance_inventory_target_required",
            "Maintenance mutation requires the exact private inventory target",
        )
    if spec["commandStyle"] == "chromeos":
        adapter_arguments = [
            "maintenance", operation, "--profile", profile,
            *(["--reboot"] if reboot else []), "--json",
        ]
    else:
        adapter_arguments = (
            ["appliance-certify", "--profile", profile, "--json"]
            if operation == "certify"
            else [
                "post-update", operation, "--profile", profile,
                *(["--reboot"] if reboot else []), "--json",
            ]
        )
    completed, parsed, elapsed_ms = run_adapter(
        target, adapter_arguments, accept_json_failure=True
    )
    value = validate_maintenance_result(
        parsed, target, operation, profile, reboot_requested=reboot
    )
    emit({
        "schema": MAINTENANCE_RESULT_SCHEMA,
        "operation": f"maintenance.{operation}",
        "accepted": True,
        "target": target_view(alias, target),
        "adapter": {
            "kind": "authoritative_testbed",
            "elapsedMs": elapsed_ms,
        },
        "data": _maintenance_projection(value, operation, profile),
    })
    return 0 if completed.returncode == 0 and value["healthy"] else 1


def handle_target(
    alias: str, target: dict[str, Any], arguments: list[str]
) -> int:
    if not arguments:
        raise ClientError("usage", "target requires an operation")
    operation = arguments[0]
    native_device = (
        target.get("interface", "machine-control-v0") == "native"
        and target["platform"] in DEVICE_DOCTOR_PLATFORMS
    )
    if (
        target.get("interface", "machine-control-v0") != "machine-control-v0"
        and not native_device
    ):
        raise ClientError(
            "unsupported_target_operation",
            "This target uses its native testbed interface; use inventory for "
            "readiness or testbed -- for platform commands",
        )
    allowed = {
        "status",
        "up",
        "suspend",
        "shutdown",
        "force-stop",
        "doctor",
        "capabilities",
        "ensure-ready",
        "validate-candidate",
        "prepare-promotion",
    }
    if target["platform"] == "linux":
        allowed.add("reboot")
    if native_device:
        allowed.add("reboot")
        allowed.difference_update({
            "ensure-ready", "validate-candidate", "prepare-promotion"
        })
    if operation not in allowed or len(arguments) != 1:
        raise ClientError(
            "unsupported_target_operation",
            f"Unsupported target operation '{operation}'",
        )
    if operation == "doctor":
        value, exit_code = doctor(alias, target)
        emit(value)
        return exit_code
    if operation == "ensure-ready":
        return ensure_ready(alias, target)
    if operation in {"validate-candidate", "prepare-promotion"}:
        return handle_candidate(alias, target, operation)
    if native_device:
        value, _ = doctor(alias, target)
        if operation == "status":
            emit(
                target_result(
                    alias,
                    target,
                    operation,
                    {
                        "ready": value["ready"],
                        "states": value["states"],
                        "extensions": value["extensions"],
                    },
                    value["adapter"]["elapsedMs"],
                )
            )
            return 0
        if operation == "capabilities":
            data = {
                "lifecycleOperations": value["lifecycleOperations"],
                "outerState": value["states"]["outer"],
                "targetKind": value["target"].get("kind", "device"),
            }
            if "lifecycle" in value["extensions"]:
                data["lifecycle"] = value["extensions"]["lifecycle"]
            emit(
                target_result(
                    alias,
                    target,
                    operation,
                    data,
                    value["adapter"]["elapsedMs"],
                )
            )
            return 0
        if operation not in value["lifecycleOperations"]:
            raise ClientError(
                "unsupported_target_operation",
                f"Target '{alias}' does not support lifecycle operation '{operation}'",
            )
        completed, _, elapsed_ms = run_adapter(target, [operation])
        del completed
        after, _ = doctor(alias, target)
        emit(
            target_result(
                alias,
                target,
                operation,
                {
                    "ready": after["ready"],
                    "states": after["states"],
                    "extensions": after["extensions"],
                },
                elapsed_ms + after["adapter"]["elapsedMs"],
            )
        )
        return 0
    if operation == "capabilities":
        value, _ = doctor(alias, target)
        data = {
            "lifecycleOperations": value["lifecycleOperations"],
            "outerState": value["states"]["outer"],
        }
        if "lifecycle" in value["extensions"]:
            data["lifecycle"] = value["extensions"]["lifecycle"]
        emit(
            target_result(
                alias,
                target,
                operation,
                data,
                value["adapter"]["elapsedMs"],
            )
        )
        return 0
    preflight_elapsed_ms = 0
    if operation in {"suspend", "reboot"}:
        value, _ = doctor(alias, target)
        preflight_elapsed_ms = value["adapter"]["elapsedMs"]
        if operation not in value["lifecycleOperations"]:
            lifecycle = value["extensions"].get("lifecycle")
            reasons = lifecycle.get(operation, {}).get("reasons", []) if lifecycle else []
            raise ClientError(
                "unsupported_target_operation",
                f"Target '{alias}' does not support lifecycle operation "
                f"'{operation}'"
                + (f": {', '.join(reasons)}" if reasons else ""),
                data={"lifecycle": lifecycle} if lifecycle else None,
            )
    completed, _, elapsed_ms = run_adapter(target, [operation])
    elapsed_ms += preflight_elapsed_ms
    raw_state = completed.stdout.strip() if operation == "status" else ""
    if operation != "status":
        status_completed, _, status_elapsed = run_adapter(target, ["status"])
        raw_state = status_completed.stdout.strip()
        elapsed_ms += status_elapsed
    emit(
        target_result(
            alias,
            target,
            operation,
            {
                "powerState": normalize_power(raw_state),
                "adapterState": raw_state,
            },
            elapsed_ms,
        )
    )
    return 0


class _OptionParser(argparse.ArgumentParser):
    """Report argparse's specific complaint as a JSON refusal, not stderr."""

    def error(self, message: str) -> NoReturn:
        raise ClientError("usage", message[:1].upper() + message[1:])


def parse_options(
    arguments: list[str],
    definitions: list[tuple[tuple[str, ...], dict[str, Any]]],
) -> argparse.Namespace:
    parser = _OptionParser(add_help=False)
    for flags, settings in definitions:
        parser.add_argument(*flags, **settings)
    return parser.parse_args(arguments)


def validate_lock_screen_status(value: Any) -> None:
    enums = {
        "captureState": {"ready", "unavailable", "unknown", "not_applicable"},
        "accessibilityState": {"unverified", "unavailable", "unknown", "not_applicable"},
        "nativeKeyboardPermission": {"granted", "denied", "unknown"},
        "ordinaryInputPolicy": {"blocked_while_locked"},
        "credentialEntry": {"not_implemented"},
    }
    if not isinstance(value, dict) or any(
        not isinstance(value.get(key), str) or value[key] not in choices
        for key, choices in enums.items()
    ) or value.get("observationRequiresUnlockHelper") is not False:
        raise ClientError("invalid_lock_screen_status", "Lock-screen capability projection is invalid", 1)


def validate_unlock_status(value: Any) -> None:
    enums = {
        "support": {"experimental", "native", "unsupported"},
        "installation": {"missing", "healthy", "inconsistent", "unknown"},
        "policy": {"enabled", "disabled", "unknown"},
        "callerEligibility": {"allowed", "denied", "unknown"},
        "readiness": {"ready", "not_needed", "unavailable", "unknown"},
    }
    if not isinstance(value, dict) or any(
        not isinstance(value.get(key), str) or value[key] not in choices
        for key, choices in enums.items()
    ) or not isinstance(value.get("reasons"), list) or any(
        not isinstance(reason, str) or len(reason) > 128
        for reason in value.get("reasons", [])
    ):
        raise ClientError("invalid_unlock_status", "Unlock readiness is invalid", 1)
    if "armingMode" in value and value["armingMode"] != "per_request":
        raise ClientError("invalid_unlock_status", "Unlock arming mode is invalid", 1)
    if "grantLifetimeSeconds" in value and (
        type(value["grantLifetimeSeconds"]) is not int or value["grantLifetimeSeconds"] != 10
    ):
        raise ClientError("invalid_unlock_status", "Unlock grant lifetime is invalid", 1)
    for key in ("helperGeneration", "helperDesktopGeneration"):
        if key in value and (
            not isinstance(value[key], str) or not 1 <= len(value[key]) <= 128
        ):
            raise ClientError("invalid_unlock_status", "Unlock generation is invalid", 1)
    if value["readiness"] == "ready" and (
        value["support"] == "unsupported" or value["installation"] != "healthy"
        or value["policy"] != "enabled" or value["callerEligibility"] != "allowed"
        or value["reasons"]
    ):
        raise ClientError("invalid_unlock_status", "Unlock readiness contradicts prerequisites", 1)


APPLICATION_TARGET = (
    "APP selects a running application. On macOS it is a pid, an exact name or "
    "bundle ID (Google Chrome, com.google.Chrome), or a unique partial match. On "
    "Windows it is a pid, process or product name, app user model ID or window "
    "title. Use desktop applications to list valid selectors on any target."
)

DESKTOP_USAGE = {
    "status": (
        "desktop status\n  Resident, session, lock-screen, grant and readiness state.\n"
        "  data.callerVerification reports Only verified callers (macOS). With it\n"
        "  on, other requests from a caller not started from an approved app\n"
        "  refuse caller_not_verified; status and capabilities still work. Ask\n"
        "  the operator to approve data.callerHost when it is approvable."
    ),
    "capabilities": "desktop capabilities\n  Operations, routes, fidelity and privilege this target supports.",
    "applications": "desktop applications\n  Running applications with names, application IDs and pids.",
    "windows": "desktop windows [--target APP]\n  Top-level windows, optionally for one application.\n  "
               + APPLICATION_TARGET,
    "snapshot": (
        "desktop snapshot --target APP [--query TEXT] [--projection compact|full]\n"
        "                 [--max-depth N] [--max-elements N]\n"
        "  Accessibility tree of one application, including open sheets and dialogs,\n"
        "  with element references for desktop action. --target is required.\n"
        "  --query keeps elements whose label, value or identifier contains TEXT\n"
        "  (case-insensitive). compact (default) keeps actionable elements; full keeps\n"
        "  every element. Deep dialogs such as a file chooser can need a larger\n"
        "  --max-depth; prefer --query over raising --max-elements.\n  "
        + APPLICATION_TARGET
    ),
    "action": (
        "desktop action --reference REF --action press|focus|set_value [--text T]\n"
        "  Act on an element from desktop snapshot. set_value requires --text.\n"
        "  References belong to one snapshot generation; snapshot again after the UI\n"
        "  changes instead of reusing an old reference. Verify the effect separately."
    ),
    "capture": (
        "desktop capture [--scope display|window] [--target APP] [--window-id N]\n"
        "  Screenshot artifact. --scope window with --target captures that\n"
        "  application's window. Fetch the image with desktop artifact HANDLE PATH,\n"
        "  passing data.artifactPath (macOS) or the returned handle unchanged.\n  "
        + APPLICATION_TARGET
    ),
    "artifact": "desktop artifact HANDLE [PATH]\n  Fetch a capture or other bounded resident artifact to PATH.",
    "dialog": (
        "desktop dialog choose --path PATH [--target APP] [--no-confirm]\n"
        "  Choose a location in the application's open native Open or Save panel\n"
        "  (macOS). The panel's Go to Folder sheet navigates; nothing is confirmed\n"
        "  unless the panel shows the requested folder. Open panels take an existing\n"
        "  file or folder; Save panels take the full path of the file to save. A\n"
        "  follow-up prompt such as Replace is reported in data.dialog.followUp and\n"
        "  left for you. --no-confirm leaves the panel open at the location.\n  "
        + APPLICATION_TARGET
    ),
    "input": (
        "desktop input text|key|click|move|drag|scroll ARGS\n"
        "  Raw keyboard and pointer input. Prefer desktop action on a snapshot\n"
        "  reference when one exists. Run desktop input KIND --help for each kind."
    ),
    "input text": (
        "desktop input text VALUE [--target APP]\n"
        "  Type literal text. With --target the application is activated first;\n"
        "  without it, keystrokes go to whatever has focus, named in the result's\n"
        "  data.keyboardReceiver. Check it before typing anything sensitive."
    ),
    "input key": (
        "desktop input key CHORD [--target APP]\n"
        "  Press one key chord: modifiers (cmd, shift, option, ctrl) and one key\n"
        "  joined with + or -, for example cmd+shift+g, cmd+l, return, escape, tab.\n"
        "  Without --target, keys go to whatever has focus (data.keyboardReceiver).\n"
        "  Some system sheets only accept untargeted input."
    ),
    "input click": (
        "desktop input click X Y [left|right|middle]\n"
        "  Click at integer screen coordinates in the target's global display space\n"
        "  (macOS: points from the top-left of the main display; snapshot bounds and\n"
        "  capture results report their coordinateSpace). There is no --target;\n"
        "  activate the application first with desktop application activate."
    ),
    "input move": "desktop input move X Y\n  Move the pointer to screen coordinates (see desktop input click --help).",
    "input drag": "desktop input drag X1 Y1 X2 Y2\n  Press at the first point, move, and release at the second.",
    "input scroll": "desktop input scroll DX DY\n  Signed wheel deltas at the current pointer position.",
    "application": (
        "desktop application launch|activate|terminate [--target APP]\n"
        "    [--application-id ID] [--executable PATH [--argument ARG]...]\n"
        "    [--expect-target APP] [--unit UNIT] [--process-id PID]\n"
        "  Launch, bring to front or quit an application. Which selectors apply\n"
        "  depends on the platform; see desktop capabilities.\n  "
        + APPLICATION_TARGET
    ),
    "session": (
        "desktop session control [--duration 5m]\n"
        "desktop session end --session-id ID\n"
        "desktop session unlock --expected-desktop-generation ID\n"
        "    [--expected-helper-generation ID] --request-id ID\n"
        "  Legacy and appliance-only routes. For locked work on macOS or Windows,\n"
        "  open `control stream|call --surface desktop --prepared-console`; it\n"
        "  unlocks behind covers at acceptance and relocks when it ends. Current\n"
        "  Mac residents refuse session control (control_session_required). On\n"
        "  macOS, session unlock requires a managed appliance (status\n"
        "  protectedAdministration: true)."
    ),
    "call": (
        "desktop call|call-local JSON\n"
        "  Translate and send one common resident request object.\n"
        "desktop raw|raw-local JSON\n"
        "  Send one provider-native resident request unchanged."
    ),
}
DESKTOP_USAGE["call-local"] = DESKTOP_USAGE["raw"] = DESKTOP_USAGE["raw-local"] = DESKTOP_USAGE["call"]


def desktop_help_key(arguments: list[str]) -> str | None:
    values = [value for value in arguments if value not in ("--help", "-h")]
    if not values:
        return None
    if values[0] == "input" and len(values) > 1 and f"input {values[1]}" in DESKTOP_USAGE:
        return f"input {values[1]}"
    return values[0] if values[0] in DESKTOP_USAGE else None


def desktop_overview() -> str:
    lines = ["Usage: machine-control --target ALIAS --claim ID desktop COMMAND ...", ""]
    for key, text in DESKTOP_USAGE.items():
        if key in {"call-local", "raw", "raw-local"} or key.startswith("input "):
            continue
        lines.append("  " + text.splitlines()[0])
    lines += ["", "Run desktop COMMAND --help (or desktop input KIND --help) for details."]
    return "\n".join(lines) + "\n"


def browser_overview() -> str:
    lines = ["Usage: machine-control --target ALIAS --claim ID browser COMMAND ...", ""]
    lines += ["  " + BROWSER_USAGE[name] for name in BROWSER_USAGE]
    lines += ["", "chrome:// and other internal pages are outside the browser route; use",
              "desktop commands for them. Run browser COMMAND --help for one command."]
    return "\n".join(lines) + "\n"


def command_help(arguments: list[str]) -> str | None:
    """Offline help for target commands; needs no registry, claim or grant."""
    if not arguments or not any(flag in arguments[1:] for flag in ("--help", "-h")):
        return None
    operation, rest = arguments[0], arguments[1:]
    if operation == "desktop":
        key = desktop_help_key(rest)
        return DESKTOP_USAGE[key] + "\n" if key else desktop_overview()
    if operation == "browser":
        values = [value for value in rest if value not in ("--help", "-h")]
        if values and values[0] in BROWSER_USAGE:
            return BROWSER_USAGE[values[0]] + "\n"
        return browser_overview()
    if operation == "grant":
        return (
            "grant request --scope observe|control|browser|devtools... --reason TEXT\n"
            "    [--duration D] [--timeout D]\n"
            "  Legacy per-request grant. Current residents refuse it\n"
            "  (legacy_grant_request_unsupported); open a live task with `control\n"
            "  stream|call --surface desktop|browser`, which waits for Ask first approval.\n"
            "grant status\n  The active grant, if any.\n"
            "grant revoke\n  End the active grant. Revoke only a grant this task requested.\n"
        )
    if operation == "claim":
        return claim_usage()
    if operation == "workspace":
        return workspace_usage()
    if operation == "audit":
        return (
            "audit history [--claim-id ID] [--claimant-id ID] [--session-ref ID]\n"
            "    [--since UTC] [--before N] [--limit 1..500]\n"
            "  Private controller history of claims and common CLI commands (offline).\n"
        )
    return None


def desktop_request(arguments: list[str]) -> tuple[dict[str, Any], bool]:
    try:
        return _desktop_request(arguments)
    except ClientError as error:
        key = desktop_help_key(arguments)
        if error.code != "usage" or key is None:
            raise
        raise ClientError(
            "usage",
            f"{error}. Usage: {DESKTOP_USAGE[key].splitlines()[0]}. "
            f"Run desktop {key} --help for details.",
        ) from error


def _desktop_request(arguments: list[str]) -> tuple[dict[str, Any], bool]:
    if not arguments:
        raise ClientError("usage", "desktop requires an operation; run desktop --help")
    command, rest = arguments[0], arguments[1:]
    if command in {"call", "call-local", "raw", "raw-local"}:
        if len(rest) != 1:
            raise ClientError(
                "usage", f"desktop {command} requires one JSON object"
            )
        try:
            request = json.loads(rest[0])
        except json.JSONDecodeError as error:
            raise ClientError(
                "invalid_request", f"Request is not valid JSON: {error}"
            ) from error
        if not isinstance(request, dict) or not isinstance(
            request.get("operation"), str
        ):
            raise ClientError(
                "invalid_request", "Request must be an object with operation"
            )
        return request, command in {"call-local", "raw-local"}
    if command in {"status", "capabilities", "applications"}:
        if rest:
            raise ClientError(
                "usage", f"desktop {command} accepts no arguments"
            )
        return {"operation": command}, False
    if command == "session":
        if rest and rest[0] == "control":
            options = parse_options(rest[1:], [(("--duration",), {"default":"5m", "type":parse_duration_seconds})])
            duration = options.duration
            if not 1 <= duration <= 900:
                raise ClientError("usage", "Control-session duration must be 1s through 15m")
            return {"operation":"session.control", "durationSeconds":duration}, False
        if rest and rest[0] == "end":
            options = parse_options(rest[1:], [(("--session-id",), {"required":True})])
            return {"operation":"session.control.end", "controlSessionId":options.session_id}, False
        if not rest or rest[0] != "unlock":
            raise ClientError("usage", "desktop session requires control, end, or unlock")
        options = parse_options(rest[1:], [
            (("--expected-desktop-generation",), {"required": True}),
            (("--expected-helper-generation",), {}),
            (("--request-id",), {"required": True}),
        ])
        request = {
            "operation": "session.unlock",
            "expectedDesktopGeneration": options.expected_desktop_generation,
            "requestId": options.request_id,
        }
        if options.expected_helper_generation is not None:
            request["expectedHelperGeneration"] = options.expected_helper_generation
        return request, False
    if command == "windows":
        options = parse_options(
            rest, [(('--target',), {"dest": "target"})]
        )
        request = {"operation": "windows"}
        if options.target is not None:
            request["target"] = options.target
        return request, False
    if command == "snapshot":
        options = parse_options(
            rest,
            [
                (("--target",), {"required": True}),
                (("--query",), {}),
                (
                    ("--projection",),
                    {"choices": ["compact", "full"], "default": "compact"},
                ),
                (("--max-depth",), {"type": int}),
                (("--max-elements",), {"type": int}),
            ],
        )
        request = {
            "operation": "snapshot",
            "target": options.target,
            "projection": options.projection,
        }
        for name, key in (
            ("query", "query"),
            ("max_depth", "maxDepth"),
            ("max_elements", "maxElements"),
        ):
            value = getattr(options, name)
            if value is not None:
                request[key] = value
        return request, False
    if command == "action":
        options = parse_options(
            rest,
            [
                (("--reference",), {"required": True}),
                (
                    ("--action",),
                    {
                        "required": True,
                        "choices": ["press", "focus", "set_value"],
                    },
                ),
                (("--text",), {}),
            ],
        )
        request = {
            "operation": "action",
            "reference": options.reference,
            "action": options.action,
        }
        if options.text is not None:
            request["text"] = options.text
        return request, False
    if command == "capture":
        options = parse_options(
            rest,
            [
                (
                    ("--scope",),
                    {"choices": ["display", "window"], "default": "display"},
                ),
                (("--target",), {}),
                (("--window-id",), {"type": int}),
            ],
        )
        request = {"operation": "capture", "scope": options.scope}
        if options.target is not None:
            request["target"] = options.target
        if options.window_id is not None:
            request["windowId"] = options.window_id
        return request, False
    if command == "input":
        if not rest:
            raise ClientError("usage", "desktop input requires a kind")
        kind, values = rest[0], rest[1:]
        if kind in {"text", "key"}:
            if not values:
                raise ClientError("usage", f"desktop input {kind} requires a value")
            request = {"operation": f"input.{kind}", kind: values[0]}
            if len(values) == 3 and values[1] == "--target":
                request["target"] = values[2]
            elif len(values) != 1:
                raise ClientError("usage", f"desktop input {kind} VALUE [--target APP]")
            return request, False
        if kind in {"click", "move"} and len(values) in {2, 3}:
            request = {
                "operation": f"input.{kind}",
                "x": int(values[0]),
                "y": int(values[1]),
            }
            if kind == "click" and len(values) == 3:
                request["button"] = values[2]
            return request, False
        if kind == "drag" and len(values) == 4:
            return {
                "operation": "input.drag",
                "x": int(values[0]),
                "y": int(values[1]),
                "x2": int(values[2]),
                "y2": int(values[3]),
            }, False
        if kind == "scroll" and len(values) == 2:
            return {
                "operation": "input.scroll",
                "deltaX": int(values[0]),
                "deltaY": int(values[1]),
            }, False
        raise ClientError(
            "usage", f"Invalid desktop input {kind} arguments"
            if f"input {kind}" in DESKTOP_USAGE
            else "desktop input kind must be text, key, click, move, drag or scroll"
        )
    if command == "dialog":
        if not rest or rest[0] != "choose":
            raise ClientError("usage", "desktop dialog requires choose")
        options = parse_options(rest[1:], [
            (("--path",), {"required": True}),
            (("--target",), {}),
            (("--no-confirm",), {"action": "store_true"}),
        ])
        request = {"operation": "dialog.choose", "path": options.path,
                   "confirm": not options.no_confirm}
        if options.target is not None:
            request["target"] = options.target
        return request, False
    if command == "application":
        if not rest or rest[0] not in {"launch", "activate", "terminate"}:
            raise ClientError(
                "usage",
                "desktop application requires launch, activate, or terminate",
            )
        action, values = rest[0], rest[1:]
        # `--argument --gui` passes a dash-prefixed program argument; argparse
        # would otherwise read it as an unknown option.
        joined: list[str] = []
        index = 0
        while index < len(values):
            if values[index] == "--argument" and index + 1 < len(values) \
                    and values[index + 1].startswith("-"):
                joined.append("--argument=" + values[index + 1])
                index += 2
            else:
                joined.append(values[index])
                index += 1
        values = joined
        options = parse_options(
            values,
            [
                (("--application-id",), {}),
                (("--target",), {}),
                (("--executable",), {}),
                (("--argument",), {"action": "append", "default": []}),
                (("--expect-target",), {}),
                (("--unit",), {}),
                (("--process-id",), {"type": int}),
            ],
        )
        request: dict[str, Any] = {
            "operation": f"application.{action}"
        }
        fields = {
            "applicationId": options.application_id,
            "target": options.target,
            "executablePath": options.executable,
            "expectTarget": options.expect_target,
            "unit": options.unit,
            "processId": options.process_id,
        }
        request.update(
            {key: value for key, value in fields.items() if value is not None}
        )
        if options.executable:
            request["command"] = [options.executable, *options.argument]
            if options.argument:
                request["argumentsList"] = options.argument
        return request, False
    raise ClientError(
        "unsupported_desktop_command",
        f"Unsupported desktop command '{command}'; run desktop --help",
    )


LOGO_KEY = {"macos": "cmd", "windows": "win", "linux": "super"}
MODIFIER_ALIASES = {"control": "ctrl", "option": "alt", "opt": "alt"}
LOGO_ALIASES = {"cmd", "command", "meta", "super", "win", "windows"}


def normalize_key_chord(platform: str, chord: str) -> str:
    """Map common key names onto each resident's vocabulary.

    Separators are `+` everywhere. The logo modifier keeps its physical
    meaning (Command, Windows or Super); it is never remapped to Control.
    """
    if platform not in LOGO_KEY or len(chord) <= 1 or "+" not in chord and chord.lower() not in (
            LOGO_ALIASES | {"return", "esc", "escape"}):
        return chord
    parts = chord.split("+")
    if len(parts) > 1 and parts[-1] == "":
        # A trailing empty part means the key itself is "+".
        parts = parts[:-1]
        parts[-1] += "+"
    def name(part: str, final: bool) -> str:
        lowered = part.lower()
        if lowered in LOGO_ALIASES:
            return LOGO_KEY[platform]
        if not final:
            return MODIFIER_ALIASES.get(lowered, lowered)
        if lowered == "return":
            return "enter"
        if lowered in ("esc", "escape"):
            return "esc" if platform == "linux" else "escape"
        # With modifiers, a letter names the physical key; Shift is explicit.
        return lowered if len(parts) > 1 and len(part) == 1 else part
    return "+".join(name(part, index == len(parts) - 1) for index, part in enumerate(parts))


def translate_request(platform: str, request: dict[str, Any]) -> dict[str, Any]:
    translated = dict(request)
    operation = str(request.get("operation", ""))
    if operation == "input.key" and isinstance(request.get("key"), str):
        translated["key"] = normalize_key_chord(platform, request["key"])
    if platform == "windows":
        operation_map = {
            "application.launch": "app.launch",
            "application.activate": "app.activate",
            "capture": "screenshot",
            "input.click": "click",
            "input.move": "move",
            "input.drag": "drag",
            "input.scroll": "scroll",
            "input.key": "key",
            "input.text": "type",
            "window.close": "window.state",
        }
        if operation == "action":
            action = request.get("action")
            if action == "press":
                operation_map["action"] = "invoke"
            elif action == "set_value":
                operation_map["action"] = "set.value"
        translated["operation"] = operation_map.get(operation, operation)
        if "windowId" in translated:
            translated["hwnd"] = translated.pop("windowId")
        if operation == "window.close":
            translated["state"] = "closed"
        command = translated.pop("command", None)
        arguments_list = translated.pop("argumentsList", None)
        if operation == "application.launch" and command:
            translated.setdefault("executablePath", command[0])
            if arguments_list:
                translated.setdefault(
                    "arguments", subprocess.list2cmdline(arguments_list)
                )
    elif platform == "linux" and operation == "action":
        action = request.get("action")
        if action == "focus":
            translated["operation"] = "focus"
        elif action == "set_value":
            translated["operation"] = "set_value"
            translated["value"] = translated.get("text", "")
    return translated


def add_client_projection(
    value: dict[str, Any],
    alias: str,
    target: dict[str, Any],
    requested_operation: str,
    request_bytes: int,
    result_bytes: int,
    elapsed_ms: int,
    local: bool,
) -> dict[str, Any]:
    if isinstance(value.get("data"), dict) and "unlock" in value["data"]:
        validate_unlock_status(value["data"]["unlock"])
    if isinstance(value.get("data"), dict) and "lockScreen" in value["data"]:
        validate_lock_screen_status(value["data"]["lockScreen"])
    value["client"] = {
        "version": CLIENT_VERSION,
        "logicalTarget": alias,
        "platform": target["platform"],
        "profile": target["profile"],
        "placement": (
            "guest_local_cli" if local else "outside_testbed_adapter"
        ),
        "requestedOperation": requested_operation,
        "residentOperation": value["operation"],
        "requestBytes": request_bytes,
        "resultBytes": result_bytes,
        "transportElapsedMs": elapsed_ms,
        "compatibilityProjection": value.pop(
            "_clientCompatibilityFields", []
        ),
    }
    data = value.get("data") if isinstance(value.get("data"), dict) else {}
    if value.get("errorCode") == "approval_required" and isinstance(
        data.get("requiredScope"), str
    ):
        surface = "browser" if data["requiredScope"] in ("browser", "devtools") else "desktop"
        value["client"]["remediation"] = {
            "command": [
                "control", "stream", "--surface", surface, "--reason", "REASON",
            ],
            "note": "Open one live task; under Ask first the operator approves it.",
        }
    return value


GRANT_SCOPES = {"observe", "control", "browser", "devtools"}


def grant_request(arguments: list[str]) -> dict[str, Any]:
    if not arguments or arguments[0] not in {"request", "status", "revoke"}:
        raise ClientError("usage", "grant requires request, status, or revoke")
    command, rest = arguments[0], arguments[1:]
    if command != "request":
        if rest:
            raise ClientError("usage", f"grant {command} accepts no arguments")
        return {"operation": f"grant.{command}"}
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--scope", action="append", choices=sorted(GRANT_SCOPES))
    parser.add_argument("--duration")
    parser.add_argument("--timeout")
    parser.add_argument("--reason")
    try:
        options = parser.parse_args(rest)
    except (argparse.ArgumentError, SystemExit) as error:
        raise ClientError("usage", "grant request accepts --scope, --duration, "
                          "--timeout, and --reason") from error
    if not options.scope or not options.reason or not options.reason.strip():
        raise ClientError(
            "usage", "grant request requires at least one --scope and --reason"
        )
    request: dict[str, Any] = {
        "operation": "grant.request",
        "scopes": sorted(set(options.scope)),
        "reason": options.reason.strip(),
    }
    try:
        if options.duration is not None:
            request["durationSeconds"] = parse_duration_seconds(options.duration)
        if options.timeout is not None:
            request["timeoutSeconds"] = parse_duration_seconds(options.timeout)
    except argparse.ArgumentTypeError as error:
        raise ClientError("usage", str(error)) from error
    return request


BROWSER_COMMANDS = {
    "profiles", "tabs", "navigate", "snapshot", "click", "type", "key", "capture", "upload",
    "cdp", "eval", "endpoint", "wait", "release", "dialog",
}

BROWSER_USAGE = {
    "profiles": "browser profiles — list known profile IDs, names and availability",
    "tabs": "browser tabs — list open tabs (tabId, url, title, status, discarded)",
    "wait": "browser wait [--tab ID] [--timeout D] — wait until the tab finishes loading",
    "navigate": "browser navigate --url URL [--tab ID] [--new-tab [--background|--foreground]] — open "
                "http/https/about:blank; new tabs stay in the background unless --foreground is explicit",
    "snapshot": "browser snapshot [--tab ID] [--max N] [--interactive] — compact accessibility tree",
    "click": "browser click --reference R [--tab ID] — click an element from a snapshot",
    "type": "browser type --text T [--reference R] [--tab ID] — insert text (focus R first)",
    "key": "browser key --key NAME [--tab ID] — press a named key: Enter, Tab, Escape, "
           "Backspace, Delete, Home, End, PageUp, PageDown, ArrowUp/Down/Left/Right "
           "(aliases like return, esc, up work). Use browser type for characters.",
    "capture": "browser capture [--tab ID] — viewport PNG artifact",
    "upload": "browser upload --reference R --file PATH [--file PATH]... — attach files "
              "to a file input or upload button, without the OS dialog",
    "cdp": "browser cdp --method Domain.method [--params JSON] [--tab ID] [--foreground] — one raw "
           "DevTools call (devtools grant); foreground commands require explicit --foreground",
    "eval": "browser eval --expression JS [--tab ID] — evaluate JavaScript (devtools grant)",
    "endpoint": "browser endpoint — browser and per-tab CDP WebSocket URLs for a live session (devtools grant)",
    "release": "browser release — detach all debugger sessions (claim release already "
               "releases the tabs its claim attached)",
    "dialog": "browser dialog [--tab ID] [--action status|accept|dismiss --dialog-id ID] — inspect or handle a page dialog",
}


def browser_request(arguments: list[str], target_platform: str | None = None) -> dict[str, Any]:
    if not arguments or arguments[0] not in BROWSER_COMMANDS:
        raise ClientError(
            "usage", "browser requires " + "|".join(sorted(BROWSER_COMMANDS))
            + "; run browser --help"
        )
    command, rest = arguments[0], arguments[1:]
    if any(flag in rest for flag in ("--help", "-h")):
        raise ClientError("usage", BROWSER_USAGE.get(command, "browser " + command))
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--tab", type=int)
    parser.add_argument("--profile")
    parser.add_argument("--url")
    parser.add_argument("--new-tab", action="store_true")
    presentation = parser.add_mutually_exclusive_group()
    presentation.add_argument("--background", action="store_true")
    presentation.add_argument("--foreground", action="store_true")
    parser.add_argument("--reference")
    parser.add_argument("--text")
    parser.add_argument("--key")
    parser.add_argument("--max", type=int)
    parser.add_argument("--interactive", action="store_true")
    parser.add_argument("--file", action="append")
    parser.add_argument("--method")
    parser.add_argument("--params")
    parser.add_argument("--expression")
    parser.add_argument("--timeout")
    parser.add_argument("--action", choices=["status", "accept", "dismiss"])
    parser.add_argument("--dialog-id")
    parser.add_argument("--prompt-text")
    try:
        options = parser.parse_args(rest)
    except (argparse.ArgumentError, SystemExit) as error:
        raise ClientError("usage", BROWSER_USAGE.get(command, f"Invalid browser {command} options")) from error
    if command == "upload":
        if not options.reference or not options.file:
            raise ClientError(
                "usage",
                "browser upload requires --reference R (a file input or upload "
                "button from browser snapshot) and one or more --file ABSOLUTE_PATH",
            )
        # Upload paths belong to the selected target, not this controller.
        # Windows Python 3.13+ rejects POSIX roots in os.path.isabs.
        path_type = PureWindowsPath if target_platform == "windows" else PurePosixPath
        if not all(path_type(path).is_absolute() for path in options.file):
            raise ClientError("usage", "browser upload --file paths must be absolute")
    request: dict[str, Any] = {"operation": f"browser.{command}"}
    if options.profile is not None:
        # The resident's advertised profileSelectionSupported capability, not
        # the platform name, decides support (send_resident_request checks it).
        if not options.profile or len(options.profile) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in options.profile):
            raise ClientError("usage", "--profile requires a profile ID or exact unique name")
        request["browserProfileId"] = options.profile
    if options.tab is not None:
        request["tabId"] = options.tab
    required = {
        "navigate": ("url",), "click": ("reference",), "type": ("text",),
        "key": ("key",),
    }.get(command, ())
    for field in required:
        if getattr(options, field) is None:
            raise ClientError("usage", f"browser {command} requires --{field}")
    for field, key in (("url", "url"), ("reference", "reference"),
                       ("text", "text"), ("key", "key"), ("max", "maxElements")):
        if getattr(options, field) is not None:
            request[key] = getattr(options, field)
    if command == "cdp":
        if not options.method:
            raise ClientError("usage", "browser cdp requires --method Domain.method [--params JSON]")
        request["method"] = options.method
        if options.params is not None:
            try:
                params = json.loads(options.params)
            except json.JSONDecodeError as error:
                raise ClientError("usage", f"--params is not valid JSON: {error}") from error
            if not isinstance(params, dict):
                raise ClientError("usage", "--params must be a JSON object")
            request["params"] = params
    if command == "eval":
        if not options.expression:
            raise ClientError("usage", "browser eval requires --expression JS")
        request["expression"] = options.expression
    if command == "dialog":
        request["action"] = options.action or "status"
        if request["action"] != "status" and not options.dialog_id:
            raise ClientError("usage", "Handling a dialog requires --dialog-id from browser dialog")
        if options.dialog_id:
            request["dialogId"] = options.dialog_id
        if options.prompt_text is not None:
            request["promptText"] = options.prompt_text
    if options.file:
        request["files"] = options.file
    if options.background and not options.new_tab:
        raise ClientError("usage", "browser navigate --background requires --new-tab")
    if options.foreground and not (command == "cdp" or (command == "navigate" and options.new_tab)):
        raise ClientError("usage", "--foreground requires browser cdp or browser navigate --new-tab")
    if command == "cdp" and options.foreground:
        request["allowForeground"] = True
    if options.new_tab:
        request["newTab"] = True
        request["active"] = options.foreground
    if options.interactive:
        request["interactiveOnly"] = True
    if options.timeout is not None:
        request["timeoutMs"] = parse_duration_seconds(options.timeout) * 1000
    return request


def handle_browser(
    alias: str, target: dict[str, Any], arguments: list[str]
) -> int:
    request = browser_request(arguments, target["platform"])
    return send_resident_request(alias, target, with_browser_owner(target, request, target.get("_claimCheck")))


def handle_grant(
    alias: str, target: dict[str, Any], arguments: list[str]
) -> int:
    return send_resident_request(alias, target, grant_request(arguments))


def update_request(arguments: list[str]) -> dict[str, Any]:
    if len(arguments) != 1 or arguments[0] not in {"check", "status"}:
        raise ClientError("usage", "update requires check or status; accepts no arguments")
    return {"operation": f"update.{arguments[0]}"}


def require_browser_profile_selection(capabilities: dict[str, Any]) -> None:
    error_code = capabilities.get("errorCode")
    if capabilities.get("accepted") is False and isinstance(error_code, str) and error_code:
        raise ClientError(error_code, "Browser capability observation was refused", data=capabilities)
    data = capabilities.get("data")
    browser = data.get("browser") if isinstance(data, dict) else None
    if capabilities.get("accepted") is not True or not isinstance(browser, dict) or browser.get("profileSelectionSupported") is not True:
        raise ClientError("browser_profile_selection_unavailable",
                          "This resident cannot safely select browser profiles; update it before using --profile")


def send_resident_request(
    alias: str, target: dict[str, Any], request: dict[str, Any]
) -> int:
    if target.get("interface", "machine-control-v0") != "machine-control-v0":
        raise ClientError(
            "unsupported_desktop_interface",
            "This target does not expose the common resident interface",
        )
    if "browserProfileId" in request:
        _, capabilities, _ = run_adapter(target, ["control", '{"operation":"capabilities"}'], accept_json_failure=True)
        require_browser_profile_selection(validate_resident(capabilities, target["platform"]))
    # ASCII escapes survive every adapter argv/shell route; JSON decodes them
    # identically. Raw UTF-8 was mangled on the way to Windows residents.
    serialized = json.dumps(request, separators=(",", ":"))
    completed, parsed, elapsed_ms = run_adapter(
        target, ["control", serialized], accept_json_failure=True
    )
    value = validate_resident(parsed, target["platform"])
    from control_session import complete_session_handoff
    value, admission_ms = complete_session_handoff(target, request, value)
    value = add_client_projection(
        value, alias, target, str(request["operation"]),
        len(serialized.encode("utf-8")),
        len(completed.stdout.strip().encode("utf-8")) if admission_ms is None else len(json.dumps(value).encode("utf-8")),
        elapsed_ms + (admission_ms or 0), False,
    )
    emit(value)
    return 0 if value["accepted"] else 1


def ios_request(arguments: list[str]) -> dict[str, Any]:
    if not arguments:
        raise ClientError("usage", "ios requires an operation")
    command, rest = arguments[0], arguments[1:]
    if command in {"capabilities", "home"}:
        if rest:
            raise ClientError("usage", f"ios {command} accepts no arguments")
        return {
            "operation": (
                "capabilities" if command == "capabilities" else "navigation.home"
            )
        }
    if command == "runner":
        if not rest or rest[0] != "prepare":
            raise ClientError("usage", "ios runner requires prepare")
        options = parse_options(
            rest[1:], [(('--refresh',), {"action": "store_true"})]
        )
        return {"operation": "runner.prepare", "refresh": options.refresh}
    if command == "application":
        if not rest or rest[0] not in {
            "copy-from",
            "copy-to",
            "install",
            "launch",
            "list",
            "open-url",
            "terminate",
            "uninstall",
        }:
            raise ClientError(
                "usage",
                "ios application requires copy-from, copy-to, install, launch, "
                "list, open-url, terminate, or uninstall",
            )
        action, values = rest[0], rest[1:]
        if action == "list":
            options = parse_options(
                values, [(('application',), {"nargs": "?"})]
            )
            request: dict[str, Any] = {"operation": "application.list"}
            if options.application:
                request["application"] = options.application
            return request
        if action == "install":
            if len(values) != 1:
                raise ClientError(
                    "usage", "ios application install requires PATH.app"
                )
            return {"operation": "application.install", "path": values[0]}
        if action == "launch":
            options = parse_options(
                values,
                [
                    (("application",), {}),
                    (("--relaunch",), {"action": "store_true"}),
                ],
            )
            return {
                "operation": "application.launch",
                "application": options.application,
                "relaunch": options.relaunch,
            }
        if action == "open-url":
            options = parse_options(
                values,
                [
                    (("application",), {}),
                    (("url",), {}),
                    (("--relaunch",), {"action": "store_true"}),
                ],
            )
            return {
                "operation": "application.open_url",
                "application": options.application,
                "url": options.url,
                "relaunch": options.relaunch,
            }
        if action == "uninstall":
            options = parse_options(values, [(("application",), {})])
            return {
                "operation": "application.uninstall",
                "application": options.application,
            }
        if action in {"copy-to", "copy-from"}:
            options = parse_options(
                values,
                [
                    (("application",), {}),
                    (("source",), {}),
                    (("destination",), {}),
                    (("--max-bytes",), {"type": int}),
                ],
            )
            request = {
                "operation": f"application.{action.replace('-', '_')}",
                "application": options.application,
                "source": options.source,
                "destination": options.destination,
            }
            if options.max_bytes is not None:
                request["maxBytes"] = options.max_bytes
            return request
        options = parse_options(values, [(("application",), {"nargs": "?"})])
        request: dict[str, Any] = {"operation": "application.terminate"}
        if options.application:
            request["application"] = options.application
        return request
    if command == "logs":
        if not rest or rest[0] not in {"start", "collect"}:
            raise ClientError("usage", "ios logs requires start or collect")
        action, values = rest[0], rest[1:]
        if action == "start":
            if values:
                raise ClientError("usage", "ios logs start accepts no arguments")
            return {"operation": "diagnostics.logs.start"}
        options = parse_options(
            values,
            [
                (("output",), {}),
                (("--max-bytes",), {"type": int}),
            ],
        )
        request = {
            "operation": "diagnostics.logs.collect",
            "output": options.output,
        }
        if options.max_bytes is not None:
            request["maxBytes"] = options.max_bytes
        return request
    if command == "system-logs":
        if not rest or rest[0] not in {"start", "collect"}:
            raise ClientError(
                "usage", "ios system-logs requires start or collect"
            )
        action, values = rest[0], rest[1:]
        if action == "start":
            if values:
                raise ClientError(
                    "usage", "ios system-logs start accepts no arguments"
                )
            return {"operation": "diagnostics.system_logs.start"}
        options = parse_options(
            values,
            [
                (("output",), {}),
                (("--max-bytes",), {"type": int}),
            ],
        )
        request = {
            "operation": "diagnostics.system_logs.collect",
            "output": options.output,
        }
        if options.max_bytes is not None:
            request["maxBytes"] = options.max_bytes
        return request
    if command == "crashes":
        if not rest or rest[0] not in {"list", "collect"}:
            raise ClientError("usage", "ios crashes requires list or collect")
        action, values = rest[0], rest[1:]
        if action == "list":
            options = parse_options(values, [(("--match",), {})])
            request = {"operation": "diagnostics.crashes.list"}
            if options.match is not None:
                request["match"] = options.match
            return request
        options = parse_options(
            values,
            [
                (("source",), {}),
                (("output",), {}),
                (("--max-bytes",), {"type": int}),
            ],
        )
        request = {
            "operation": "diagnostics.crashes.collect",
            "source": options.source,
            "output": options.output,
        }
        if options.max_bytes is not None:
            request["maxBytes"] = options.max_bytes
        return request
    if command == "snapshot":
        options = parse_options(
            rest,
            [
                (("--interactive", "-i"), {"action": "store_true"}),
                (("--depth", "-d"), {"type": int}),
                (("--scope", "-s"), {}),
            ],
        )
        request = {
            "operation": "semantic.snapshot",
            "interactive": options.interactive,
        }
        if options.depth is not None:
            request["depth"] = options.depth
        if options.scope is not None:
            request["scope"] = options.scope
        return request
    if command in {"press", "fill"}:
        definitions: list[tuple[tuple[str, ...], dict[str, Any]]] = [
            (("target",), {}),
        ]
        if command == "fill":
            definitions.append((("text",), {}))
        definitions.append((("--settle",), {"action": "store_true"}))
        options = parse_options(rest, definitions)
        request = {
            "operation": f"semantic.{command}",
            "target": options.target,
            "settle": options.settle,
        }
        if command == "fill":
            request["text"] = options.text
        return request
    raise ClientError(
        "unsupported_ios_command", f"Unsupported iOS command '{command}'"
    )


def handle_ios(
    alias: str, target: dict[str, Any], arguments: list[str]
) -> int:
    if target["platform"] != "ios" or target.get("interface") != "native":
        raise ClientError(
            "unsupported_ios_target",
            "The ios command family requires a native physical-iOS target",
        )
    request = ios_request(arguments)
    if "browserProfileId" in request:
        _, capabilities, _ = run_adapter(target, ["control", '{"operation":"capabilities"}'], accept_json_failure=True)
        require_browser_profile_selection(validate_resident(capabilities, target["platform"]))
    # ASCII escapes survive every adapter argv/shell route; JSON decodes them
    # identically. Raw UTF-8 was mangled on the way to Windows residents.
    serialized = json.dumps(request, separators=(",", ":"))
    completed, parsed, elapsed_ms = run_adapter(
        target,
        ["control"],
        accept_json_failure=True,
        input_text=serialized,
    )
    value = validate_resident(parsed, "ios")
    value = add_client_projection(
        value,
        alias,
        target,
        str(request["operation"]),
        len(serialized.encode("utf-8")),
        len(completed.stdout.strip().encode("utf-8")),
        elapsed_ms,
        False,
    )
    emit(value)
    return 0 if value["accepted"] else 1


def parse_duration_seconds(value: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]*)([smh]?)", value)
    if match is None:
        raise argparse.ArgumentTypeError("duration must use seconds, m, or h")
    amount = int(match.group(1))
    multiplier = {"": 1, "s": 1, "m": 60, "h": 3600}[match.group(2)]
    return amount * multiplier


def parse_claim_metadata(values: list[str]) -> dict[str, str]:
    metadata: dict[str, str] = {}
    for value in values:
        key, separator, item = value.partition("=")
        if not separator or not key or key in metadata:
            raise ClientError(
                "invalid_claim_metadata",
                "Claim metadata must use unique KEY=VALUE entries",
            )
        metadata[key] = item
    return metadata


def claim_acquire_options(arguments: list[str]) -> argparse.Namespace:
    options = parse_options(
        arguments,
        [
            (("--duration",), {"type": parse_duration_seconds}),
            (("--disruptive",), {"action": "store_true"}),
            (("--reason",), {"required": True}),
            (("--claimant-authority",), {}),
            (("--claimant-id",), {}),
            (("--session-id",), {}),
            (("--label",), {}),
            (("--metadata",), {"action": "append", "default": []}),
        ],
    )
    default_claimant(options)
    if not options.claimant_authority or not options.claimant_id:
        raise ClientError(
            "usage",
            "claim acquire requires --claimant-authority and --claimant-id "
            "outside a session-publishing agent host",
        )
    return options


CLAIMANT_AUTHORITIES = {
    "AGENTCTL_SESSION_ID": "yepanywhere",
    "CLAUDE_CODE_SESSION_ID": "claude-code",
    "CODEX_THREAD_ID": "codex",
}


def default_claimant(options: argparse.Namespace) -> None:
    """Attribute an unlabeled claim to the agent host's own session ID.

    Explicit attribution always wins; a partial pair is never completed.
    """
    if options.claimant_authority is not None or options.claimant_id is not None:
        return
    reference = audit_history.session_ref()
    if reference is None:
        return
    options.claimant_authority = CLAIMANT_AUTHORITIES[reference["source"]]
    options.claimant_id = reference["id"]
    if options.session_id is None:
        options.session_id = reference["id"]


def claim_acquire_adapter_arguments(options: argparse.Namespace) -> list[str]:
    result = [
        "--reason", options.reason,
        "--claimant-authority", options.claimant_authority,
        "--claimant-id", options.claimant_id,
    ]
    if options.duration is not None:
        result.extend(["--duration-seconds", str(options.duration)])
    if options.disruptive:
        result.append("--disruptive")
    if options.session_id is not None:
        result.extend(["--session-id", options.session_id])
    if options.label is not None:
        result.extend(["--label", options.label])
    result.extend([
        "--metadata-json",
        json.dumps(
            parse_claim_metadata(options.metadata),
            separators=(",", ":"),
            ensure_ascii=False,
        ),
    ])
    return result


def _claim_adapter_call(
    target: dict[str, Any], arguments: list[str]
) -> tuple[Any, int]:
    try:
        _, parsed, elapsed_ms = run_adapter(
            target, arguments, accept_json_failure=True
        )
    except ClientError as error:
        if error.code == "adapter_failed":
            raise ClientError(
                "claim_adapter_failed",
                "The authoritative adapter could not complete the claim request",
                error.exit_code,
            ) from error
        raise
    if parsed is None:
        raise ClientError(
            "invalid_claim_result",
            "The authoritative adapter returned no target-use claim JSON",
            1,
        )
    return parsed, elapsed_ms


def handle_claim(
    alias: str, target: dict[str, Any], arguments: list[str]
) -> int:
    if arguments in (["help"], ["-h"], ["--help"]):
        print(claim_usage())
        return 0
    selected = target.get("_claimId")
    if arguments[:1] in (["release"], ["renew"]):
        rest = list(arguments[1:])
        # Agents guess a flag for the ID; accept it as the positional form.
        if "--claim-id" in rest:
            index = rest.index("--claim-id")
            value = rest[index + 1] if index + 1 < len(rest) else ""
            del rest[index:index + 2]
            rest.insert(0, value)
        # Agents carry --claim on every call; the selected claim is the
        # natural subject of release or renew.
        if selected is not None and (not rest or rest[0].startswith("--")):
            rest.insert(0, selected)
        arguments = [arguments[0], *rest]
        if selected is not None and rest[0] == selected:
            target = {key: value for key, value in target.items() if key != "_claimId"}
            selected = None
    if selected is not None:
        raise ClientError(
            "claim_selection_conflict",
            "Claim management cannot run through an already selected claim",
        )
    if target.get("claimPolicy", "unsupported") == "unsupported":
        raise ClientError(
            "unsupported_claim_interface",
            "This target does not expose target-use claims",
        )
    if not arguments:
        raise ClientError("usage", "claim requires an operation")
    operation, rest = arguments[0], arguments[1:]
    if operation == "capabilities":
        if rest not in ([], ["--version", "1"]):
            raise ClientError("usage", "claim capabilities accepts --version 1")
        parsed, elapsed_ms = _claim_adapter_call(
            target, ["claim-capabilities", *rest, "--json"]
        )
        if rest:
            from claim_session import validate_capabilities
            value = validate_capabilities(parsed)
        else:
            value = validate_claim_capabilities(parsed)
    elif operation == "status":
        if rest:
            raise ClientError("usage", "claim status accepts no arguments")
        parsed, elapsed_ms = _claim_adapter_call(
            target, ["claim-status", "--json"]
        )
        value = validate_claim_result(parsed, operation)
    elif operation == "acquire":
        options = claim_acquire_options(rest)
        parsed, elapsed_ms = _claim_adapter_call(
            target,
            [
                "claim-acquire",
                *claim_acquire_adapter_arguments(options),
                "--json",
            ],
        )
        value = validate_claim_result(parsed, operation)
    elif operation == "renew":
        options = parse_options(
            rest,
            [
                (("claim_id",), {}),
                (("--duration",), {"type": parse_duration_seconds}),
            ],
        )
        if not _valid_claim_id(options.claim_id):
            raise ClientError("invalid_claim_id", _claim_id_shape(options.claim_id))
        adapter_arguments = [
            "claim-renew", "--claim-id", options.claim_id,
        ]
        if options.duration is not None:
            adapter_arguments.extend([
                "--duration-seconds", str(options.duration)
            ])
        parsed, elapsed_ms = _claim_adapter_call(
            target, [*adapter_arguments, "--json"]
        )
        value = validate_claim_result(parsed, operation)
        if value["accepted"]:
            # The extension learns a claim's lease only from its requests.
            browser = refresh_claim_browser(target, options.claim_id)
            if browser is not None:
                value["browser"] = browser
    elif operation == "release":
        if len(rest) != 1 or not _valid_claim_id(rest[0]):
            raise ClientError(
                "invalid_claim_id",
                "claim release requires one claim ID. "
                + _claim_id_shape(rest[0] if len(rest) == 1 else None),
            )
        # While the claim still holds the target, release browser tabs it
        # attached. Best effort: it never blocks releasing the claim itself.
        browser = release_claim_browser(target, rest[0])
        parsed, elapsed_ms = _claim_adapter_call(
            target,
            ["claim-release", "--claim-id", rest[0], "--json"],
        )
        value = validate_claim_result(parsed, operation)
        if browser is not None:
            value["browser"] = browser
    else:
        raise ClientError(
            "unsupported_claim_operation",
            f"Unsupported claim operation '{operation}'",
        )
    value["target"] = target_view(alias, target)
    value["adapter"] = {
        "kind": "authoritative_testbed",
        "elapsedMs": elapsed_ms,
    }
    emit(value)
    return 0 if value.get("accepted", True) else 1


def require_selected_claim(
    target: dict[str, Any], required_use_class: str | None = None
) -> dict[str, Any] | None:
    """Verify the selected live claim; return its check data when enforced."""
    if target.get("claimPolicy", "unsupported") != "required":
        return None
    claim_id = target.get("_claimId")
    if not _valid_claim_id(claim_id):
        raise ClientError(
            "claim_required",
            "Exclusive target use requires a live claim",
            data={
                "remediation": {
                    "operation": "claim.acquire",
                    "durationRequired": False,
                    "reasonRequired": True,
                    "claimantRequired": True,
                }
            },
        )
    adapter_arguments = ["claim-check", "--claim-id", claim_id]
    if required_use_class is not None:
        if required_use_class not in CLAIM_USE_CLASSES:
            raise ClientError(
                "invalid_claim_use_class", "Required claim use class is invalid"
            )
        adapter_arguments.extend([
            "--required-use-class", required_use_class,
        ])
    parsed, _ = _claim_adapter_call(
        target, [*adapter_arguments, "--json"]
    )
    value = validate_claim_result(parsed, "check")
    if not value["accepted"]:
        raise ClientError(
            str(value["errorCode"]),
            str(value["message"]),
            1,
            data=value["data"],
        )
    return value["data"] if value["data"].get("claimId") == claim_id else None


# Claim IDs this process has already attributed browser work to.
_BROWSER_OWNERS: set[str] = set()
# Claims whose browser tabs this process has already released.
_BROWSER_RELEASED: set[str] = set()
# Profiles attach nothing, release is scoped by ownerClaimId, and a retained
# endpoint's streams are bound to their own live owner.
_BROWSER_UNOWNED = {"browser.profiles", "browser.release", "browser.endpoint"}


def with_browser_owner(
    target: dict[str, Any], request: dict[str, Any], claim: dict[str, Any] | None
) -> dict[str, Any]:
    """Attribute a browser request to the claim just verified for it.

    The extension ties each tab it attaches to this owner and releases the
    tab once the claim's remaining lease runs out. This is self-asserted
    attribution for cleanup, never authority.
    """
    operation = request.get("operation")
    if (not isinstance(operation, str) or not operation.startswith("browser.")
            or operation in _BROWSER_UNOWNED or not isinstance(claim, dict)
            or not _valid_claim_id(claim.get("claimId"))
            or not _valid_claim_timestamp(claim.get("expiresAt"))):
        return request
    expires = datetime.fromisoformat(claim["expiresAt"][:-1] + "+00:00")
    lease = int((expires - datetime.now(timezone.utc)).total_seconds())
    if lease < 1:
        return request
    owner: dict[str, Any] = {"claimId": claim["claimId"], "leaseSeconds": min(lease, 86400)}
    session = audit_history.session_ref()
    if session is not None:
        owner["sessionRef"] = session["id"]
    if claim["claimId"] not in _BROWSER_OWNERS:
        # Claim release consults this to decide whether tabs need releasing.
        _BROWSER_OWNERS.add(claim["claimId"])
        audit_history.best_effort(
            "browser.owner", claimId=claim["claimId"], sessionRef=session,
            logicalTarget=target.get("environment", {}).get("MACHINE_CONTROL_AUDIT_TARGET"),
        )
    return {**request, "owner": owner}


def _claim_browser_housekeeping(target: dict[str, Any], claim_id: str, work) -> dict[str, Any] | None:
    """Run best-effort browser housekeeping for a live claim; never raise.

    Returns None when history shows no browser work under the claim.
    """
    try:
        if not audit_history.claim_recorded(claim_id, "browser.owner"):
            return None
    except (audit_history.AuditError, OSError, sqlite3.Error):
        return None
    selected = {**target, "_claimId": claim_id, "environment": {
        **target.get("environment", {}), "MACHINE_CONTROL_CLAIM_ID": claim_id}}
    try:
        return work(selected)
    except ClientError as error:
        return {"accepted": False, "errorCode": error.code}
    except Exception:  # Housekeeping must never block the claim operation itself.
        return {"accepted": False, "errorCode": "browser_housekeeping_unavailable"}


def release_claim_browser(target: dict[str, Any], claim_id: str) -> dict[str, Any] | None:
    """Release browser tabs a still-live claim attached, once per process."""
    if claim_id in _BROWSER_RELEASED:
        return None
    from control_session import release_claim_tabs
    result = _claim_browser_housekeeping(target, claim_id, lambda selected: release_claim_tabs(selected, claim_id))
    if result is not None:
        _BROWSER_RELEASED.add(claim_id)
    return result


def refresh_claim_browser(target: dict[str, Any], claim_id: str) -> dict[str, Any] | None:
    """Carry a just-renewed claim's lease to the browser tabs it attached."""
    from control_session import refresh_claim_tabs
    return _claim_browser_housekeeping(target, claim_id, refresh_claim_tabs)


def operation_requires_claim(operation: str, arguments: list[str]) -> bool:
    subcommand = arguments[0] if arguments else ""
    if operation == "testbed":
        values = arguments[1:] if arguments[:1] == ["--"] else arguments
        # Precreation and exact inventory bootstrap cannot require a claim on
        # a VM which does not exist or has not been pinned. Adapter guards
        # still require an unused destination; guest operations stay fenced.
        if values[:1] in (["factory-create"], ["factory-preflight"],
                          ["target-id"], ["pin-target"], ["help"]):
            return False
        if values[:2] in (["factory-stages", "preflight"],
                          ["bootstrap-stages", "preflight"]):
            return False
    if operation == "target":
        return subcommand not in {"status", "doctor", "capabilities"}
    if operation == "maintenance":
        return subcommand != "capabilities"
    if operation == "workspace":
        return False
    return operation in {"control", "desktop", "grant", "update", "browser", "ios", "testbed", "os"}


def operation_required_claim_use_class(
    operation: str, arguments: list[str], target: dict[str, Any]
) -> str | None:
    if operation != "testbed":
        return None
    values = list(arguments)
    if values and values[0] == "--":
        values = values[1:]
    command = values[0] if values else ""
    disruptive = DISRUPTIVE_TESTBED_COMMANDS.get(target["platform"], set())
    return "disruptive" if command in disruptive else None


def _workspace_adapter_call(
    target: dict[str, Any], arguments: list[str]
) -> tuple[Any, int]:
    try:
        _, parsed, elapsed_ms = run_adapter(
            target, arguments, accept_json_failure=True
        )
    except ClientError as error:
        if error.code == "adapter_failed":
            raise ClientError(
                "workspace_adapter_failed",
                "The authoritative adapter could not complete the workspace request",
                error.exit_code,
            ) from error
        raise
    if parsed is None:
        raise ClientError(
            "invalid_workspace_result",
            "The authoritative adapter returned no workspace JSON",
            1,
        )
    return parsed, elapsed_ms


def _workspace_acquire_options(arguments: list[str]) -> argparse.Namespace:
    return parse_options(
        arguments,
        [
            (("--intent",), {}),
            (("--claim-duration",), {"type": parse_duration_seconds}),
            (("--reason",), {}),
            (("--claimant-authority",), {}),
            (("--claimant-id",), {}),
            (("--session-id",), {}),
            (("--label",), {}),
            (("--metadata",), {"action": "append", "default": []}),
        ],
    )


def _workspace_claim_arguments(
    target: dict[str, Any], options: argparse.Namespace
) -> list[str]:
    supplied = any((
        options.claim_duration is not None,
        options.reason is not None,
        options.claimant_authority is not None,
        options.claimant_id is not None,
        options.session_id is not None,
        options.label is not None,
        bool(options.metadata),
    ))
    required = target.get("claimPolicy") == "required"
    if required or supplied:
        default_claimant(options)
        if not all((
            options.reason,
            options.claimant_authority,
            options.claimant_id,
        )):
            raise ClientError(
                "claim_metadata_required",
                "Workspace acquisition requires a reason, claimant authority, "
                "and claimant ID",
            )
        claim_options = argparse.Namespace(
            duration=options.claim_duration,
            disruptive=False,
            reason=options.reason,
            claimant_authority=options.claimant_authority,
            claimant_id=options.claimant_id,
            session_id=options.session_id,
            label=options.label,
            metadata=options.metadata,
        )
        return claim_acquire_adapter_arguments(claim_options)
    return []


def handle_workspace(
    alias: str, target: dict[str, Any], arguments: list[str]
) -> int:
    if arguments in (["help"], ["-h"], ["--help"]):
        print(workspace_usage())
        return 0
    if target.get("_workspaceHandle") is not None:
        raise ClientError(
            "workspace_selection_conflict",
            "Workspace management cannot run through an already selected workspace",
        )
    if target.get("interface", "machine-control-v0") != "machine-control-v0":
        raise ClientError(
            "unsupported_workspace_interface",
            "This target does not expose the VM workspace interface",
        )
    if not arguments:
        raise ClientError("usage", "workspace requires an operation")
    operation, rest = arguments[0], arguments[1:]
    browser = None
    if operation == "capabilities":
        if rest:
            raise ClientError(
                "usage", "workspace capabilities accepts no arguments"
            )
        parsed, elapsed_ms = _workspace_adapter_call(
            target, ["workspace-capabilities", "--json"]
        )
        value = validate_workspace_capabilities(parsed)
        default_intent = target.get("workspaceDefaultIntent")
        if default_intent is not None:
            value["defaultIntent"] = default_intent
        value["target"] = target_view(alias, target)
        value["adapter"] = {
            "kind": "authoritative_testbed",
            "elapsedMs": elapsed_ms,
        }
        emit(value)
        return 0
    if operation == "acquire":
        options = _workspace_acquire_options(rest)
        intent = options.intent or target.get("workspaceDefaultIntent")
        if intent is None:
            raise ClientError(
                "workspace_intent_required",
                "Workspace intent is required because this target has no default",
            )
        if intent not in WORKSPACE_INTENTS:
            raise ClientError(
                "invalid_workspace_intent",
                f"Unsupported workspace intent '{intent}'",
            )
        adapter_arguments = [
            "workspace-acquire", "--intent", intent,
            *_workspace_claim_arguments(target, options), "--json",
        ]
    elif operation == "inventory":
        if rest:
            raise ClientError("usage", "workspace inventory accepts no arguments")
        adapter_arguments = ["workspace-inventory", "--json"]
    elif operation == "release":
        if len(rest) != 1 or not _valid_workspace_handle(rest[0]):
            raise ClientError(
                "invalid_workspace_handle",
                "workspace release requires one opaque workspace handle",
            )
        if (
            target.get("claimPolicy") == "required"
            and not _valid_claim_id(target.get("_claimId"))
        ):
            raise ClientError(
                "claim_required",
                "Workspace release requires its live target-use claim",
                data={
                    "remediation": {
                        "operation": "workspace.release",
                        "claimRequired": True,
                    }
                },
            )
        adapter_arguments = [
            "workspace-release", "--handle", rest[0], "--json"
        ]
        if _valid_claim_id(target.get("_claimId")):
            # Releasing the workspace releases its claim: release the browser
            # tabs that claim attached inside the workspace first.
            browser = release_claim_browser({**target, "environment": {
                **target.get("environment", {}),
                "MACHINE_CONTROL_WORKSPACE_HANDLE": rest[0]}}, target["_claimId"])
    elif operation == "gc":
        if rest != ["--dry-run"]:
            raise ClientError(
                "workspace_gc_requires_dry_run",
                "Workspace garbage collection currently requires --dry-run",
            )
        adapter_arguments = ["workspace-gc", "--dry-run", "--json"]
    else:
        raise ClientError(
            "unsupported_workspace_operation",
            f"Unsupported workspace operation '{operation}'",
        )
    parsed, elapsed_ms = _workspace_adapter_call(target, adapter_arguments)
    value = validate_workspace_result(parsed, operation)
    if (
        operation == "acquire"
        and value["accepted"]
        and target.get("claimPolicy") == "required"
        and "claim" not in value["data"]
    ):
        raise ClientError(
            "invalid_workspace_result",
            "Required-claim workspace acquisition omitted its target-use claim",
            1,
        )
    if (
        operation == "acquire"
        and value["accepted"]
        and value["data"]["requestedIntent"] != intent
    ):
        raise ClientError(
            "workspace_intent_mismatch",
            "Adapter workspace intent does not match the request",
            1,
        )
    if browser is not None:
        value["browser"] = browser
    value["target"] = target_view(alias, target)
    value["adapter"] = {
        "kind": "authoritative_testbed",
        "elapsedMs": elapsed_ms,
    }
    emit(value)
    return 0 if value["accepted"] else 1


def artifact(
    alias: str, target: dict[str, Any], arguments: list[str]
) -> int:
    if not 1 <= len(arguments) <= 2:
        raise ClientError(
            "usage", "desktop artifact requires HANDLE [OUTPUT]"
        )
    command = (
        "artifact-fetch" if target["platform"] == "macos" else "artifact"
    )
    completed, _, elapsed_ms = run_adapter(target, [command, *arguments])
    path = completed.stdout.strip()
    if not path:
        raise ClientError(
            "artifact_failed", "Artifact adapter returned no output path", 1
        )
    emit(
        {
            "schema": "machine-control-artifact/v0",
            "accepted": True,
            "target": target_view(alias, target),
            "handle": arguments[0],
            "outputPath": path,
            "adapter": {
                "kind": "authoritative_testbed",
                "elapsedMs": elapsed_ms,
            },
        }
    )
    return 0


def handle_desktop(
    alias: str, target: dict[str, Any], arguments: list[str]
) -> int:
    if target.get("interface", "machine-control-v0") != "machine-control-v0":
        raise ClientError(
            "unsupported_desktop_interface",
            "This target does not expose the common desktop interface",
        )
    if arguments and arguments[0] == "artifact":
        return artifact(alias, target, arguments[1:])
    raw = bool(arguments and arguments[0] in {"raw", "raw-local"})
    request, local = desktop_request(arguments)
    translated = request if raw else translate_request(target["platform"], request)
    serialized = json.dumps(translated, separators=(",", ":"))
    command = "control-local" if local else "control"
    completed, parsed, elapsed_ms = run_adapter(
        target, [command, serialized], accept_json_failure=True
    )
    value = validate_resident(parsed, target["platform"])
    # Local-call parity explicitly selects an in-target CLI route. Do not
    # silently replace that proof with the outside admission adapter.
    admission_ms = None
    if not local:
        from control_session import complete_session_handoff
        value, admission_ms = complete_session_handoff(target, translated, value)
    value = add_client_projection(
        value,
        alias,
        target,
        str(request["operation"]),
        len(serialized.encode("utf-8")),
        len(completed.stdout.strip().encode("utf-8")) if admission_ms is None else len(json.dumps(value).encode("utf-8")),
        elapsed_ms + (admission_ms or 0),
        local,
    )
    emit(value)
    return 0 if value["accepted"] else 1


def exec_escape(
    target: dict[str, Any], arguments: list[str], *, os_escape: bool
) -> int:
    values = list(arguments)
    if values and values[0] == "--":
        values = values[1:]
    if not values:
        raise ClientError(
            "usage", "Escape hatch requires arguments after --"
        )
    adapter = resolved_adapter_command(target)
    if adapter is None:
        raise ClientError("adapter_unavailable", "Testbed adapter is unavailable")
    if not os_escape:
        command = [*adapter, *values]
    elif target["platform"] == "windows":
        command = [*adapter, "ps", *values]
    elif target["platform"] == "macos":
        command = [*adapter, "exec", *values]
    elif target["platform"] == "linux":
        command = [*adapter, "exec", "--", *values]
    else:
        raise ClientError(
            "unsupported_os_escape",
            "This target does not expose a generic guest OS command route",
        )
    try:
        provision = _PROVISION_COMMAND.get()
        if provision is not None and not os_escape and values[0] in {
            "factory-stages", "bootstrap-stages"
        } and "--json" in values:
            # Stream the normal output unchanged; retain only a bounded,
            # allowlisted stage projection, never raw output or stderr.
            with subprocess.Popen(command, stdout=subprocess.PIPE,
                                  env={**os.environ, **target.get("environment", {})}) as child:
                output = bytearray()
                size = 0
                while chunk := child.stdout.read(8192):
                    size += len(chunk)
                    if size <= provision_journal.MAX_OUTPUT_BYTES:
                        output.extend(chunk)
                    stream = getattr(sys.stdout, "buffer", None)
                    if stream is not None:
                        stream.write(chunk)
                        stream.flush()
                    else:
                        sys.stdout.write(chunk.decode("utf-8", errors="replace"))
                        sys.stdout.flush()
                result = child.wait()
            provision.stages(output if size <= provision_journal.MAX_OUTPUT_BYTES else b"")
            return result
        return subprocess.run(
            command,
            check=False,
            env={**os.environ, **target.get("environment", {})},
        ).returncode
    except OSError as error:
        raise ClientError(
            "adapter_failed", f"Testbed adapter could not execute: {error}"
        ) from error


def run_inventory(path_text: str | None, arguments: list[str]) -> int:
    path = provider_path(path_text)
    if path is None:
        raise ClientError(
            "inventory_provider_unavailable",
            "No private inventory provider is configured",
        )
    if not arguments:
        raise ClientError("usage", "inventory requires a provider command")
    return subprocess.run(
        [*provider_command(path), *arguments], check=False
    ).returncode


def usage() -> str:
    return """Usage: machine-control [--registry PATH] [--inventory-provider PATH]
                       [--target ALIAS] [--workspace HANDLE] [--claim ID]
                       [--provision-run ID]
                       COMMAND ...

Commands:
  agent identity|instructions     Read CLI identity or agent workflow (offline)
                                    identity --paths includes resolved locations
  audit history [--claim-id ID] [--claimant-id ID] [--session-ref ID]
        [--since UTC] [--limit N]  Read private controller history (offline)
  storage analyze [--root PATH] [--minimum-bytes N]
                                    Inspect disk images; never deletes (offline)
  provision begin|note|show|finish  Dated private bring-up journal (offline)
                                    Use `provision --help` for details
  usage note|show                   Record or review difficult control use (offline)
                                    Use `usage --help`; carry --target/--claim
  inventory list|status|guide|credentials|doctor
                                    Use the private deployment inventory
  targets                         List logical targets without private paths
  target status|up|suspend|shutdown|force-stop|reboot|doctor|capabilities
         ensure-ready|validate-candidate|prepare-promotion
  presentation status|set personal|minimal|appliance|reset [--socket SOCKET]
                           Local desktop operator preference; Windows/Linux accept
                           --instance NAME; independent of grants
  claim capabilities|status|acquire|renew|release
                                    Use `claim --help` for attribution syntax
  run [CLAIM OPTIONS] [--intent INTENT] -- PROGRAM ARG...
                                    Scoped task; use `run --help`
  maintenance capabilities|audit|repair [--reboot]|certify [--profile ...]
  workspace capabilities|acquire|inventory|release|gc --dry-run
                                    Use `workspace --help` for claim composition
  grant request --scope observe|control|browser|devtools... --reason TEXT
        [--duration D] [--timeout D] | grant status | grant revoke
                                    Legacy grants; use control stream|call
  update check|status             Queue desktop update discovery or read status
  browser tabs|wait|navigate|snapshot|click|type|key|capture|upload|cdp|eval
        |endpoint|release   (browser --help or browser CMD --help)
        [--tab ID] [--url URL] [--new-tab] [--background|--foreground] [--reference R] [--text T]
        [--file PATH]... [--method M --params JSON] [--expression JS]
                                    Operate Chrome through the extension
  control status | call JSON --reason TEXT [--wait 5m] [--duration 5m]
                                    Wait, accept, execute once and release
  control stream --reason TEXT [--surface desktop|browser] [--prepared-console]
                                    JSON lines; one live owner
  control keep-unlocked --for D --reason TEXT
                                    Hold a locked console unlocked behind covers
                                    (max 4h); relocks when it exits
  control frames                    Diagnostic: raw channel frames from stdin
                                    caller_not_verified: see agent instructions
  mcp [--reason TEXT] [--observe action|explicit]
                                    Candidate persistent Python MCP session
  desktop status|capabilities|applications|windows|snapshot|action|capture
        (desktop --help or desktop COMMAND --help; help works offline)
  desktop input text|key|click|move|drag|scroll
  desktop session unlock --expected-desktop-generation ID --expected-helper-generation ID --request-id ID
                                    Mac appliance-only; use --prepared-console
  desktop session control|end       Legacy; use control stream while locked
  desktop application launch|activate|terminate
  desktop call|call-local JSON     Translate a common resident request
  desktop raw|raw-local JSON       Send a provider-native resident request
  desktop artifact HANDLE [PATH]   Fetch a bounded resident artifact
  ios capabilities|runner prepare [--refresh]
  ios application install|list|launch|open-url|terminate|uninstall
  ios application copy-to|copy-from
  ios logs start|collect           Typed physical-iOS diagnostics
  ios system-logs start|collect    Bounded physical-iOS os_log capture
  ios crashes list|collect         Inventory and copy crash reports
  ios snapshot|press|fill|home     Typed physical-iOS XCTest operations
  hid [HIDCTL OPTIONS] COMMAND ... Pico Hands outer USB/BLE HID dongle route
                                    (providers/usb-hid hidctl; hid --help).
                                    --target ALIAS selects --dongle ALIAS;
                                    --registry PATH is passed through
  testbed -- ARG...                Explicit testbed escape hatch
  os -- ARG...                     Explicit guest administration escape hatch
"""


HIDCTL_SCRIPT = ROOT / "providers" / "usb-hid" / "scripts" / "hidctl.py"


def _has_option(arguments: list[str], option: str) -> bool:
    return any(a == option or a.startswith(option + "=") for a in arguments)


def hid_arguments(known: argparse.Namespace, arguments: list[str]) -> list[str]:
    """Translate global selection into hidctl options the caller did not give.

    The dongle is an outer hardware route, not a claimed machine target, so
    only --target (as --dongle) and --registry carry over. hidctl's own
    resolution (USB_HID_* environment, default registry) applies otherwise;
    --inventory-provider has no hidctl equivalent and is not forwarded.
    """
    prefix: list[str] = []
    if known.target and not _has_option(arguments, "--dongle"):
        prefix += ["--dongle", known.target]
    if known.registry and not _has_option(arguments, "--registry"):
        prefix += ["--registry", str(Path(known.registry).expanduser())]
    return [*prefix, *arguments]


def run_hid(known: argparse.Namespace, arguments: list[str]) -> int:
    if not HIDCTL_SCRIPT.is_file():
        raise ClientError("hid_unavailable", "The usb-hid provider is not part of this installation")
    import importlib.util

    name = "machine_control_hidctl"
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(name, HIDCTL_SCRIPT)
        if spec is None or spec.loader is None:
            raise ClientError("hid_unavailable", "The usb-hid provider could not be loaded")
        module = importlib.util.module_from_spec(spec)
        # dataclasses resolve annotations through sys.modules during import.
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(name, None)
            raise
    program = sys.argv[0] if sys.argv else ""
    # argparse names the program from argv[0]; show the real invocation.
    sys.argv[0:1] = ["machine-control hid"]
    try:
        return int(module.main(hid_arguments(known, arguments)) or 0)
    except SystemExit as exit_:
        # argparse --help and usage errors exit; keep their status.
        code = exit_.code
        if code is None:
            return 0
        if isinstance(code, int):
            return code
        print(code, file=sys.stderr)
        return 1
    finally:
        sys.argv[0:1] = [program]


def claim_usage() -> str:
    return """Usage: machine-control --target ALIAS claim capabilities [--version 1]
       machine-control --target ALIAS claim status
       machine-control --target ALIAS claim acquire [--duration DURATION]
           [--disruptive]
           --reason TEXT [--claimant-authority NAMESPACE --claimant-id ID]
           [--session-id ID] [--label TEXT] [--metadata KEY=VALUE]...
       machine-control --target ALIAS claim renew CLAIM_ID
           [--duration DURATION]
       machine-control --target ALIAS claim release CLAIM_ID
       machine-control --target ALIAS --claim CLAIM_ID claim release|renew

Without an explicit claimant pair, the agent host's published session ID
(AGENTCTL_SESSION_ID, CLAUDE_CODE_SESSION_ID or CODEX_THREAD_ID) becomes the
claimant and session ID, so audit history leads back to the transcript.
Durations accept seconds or an s, m, or h suffix. Caller attribution is
bounded and self-asserted; do not include secrets or private target identity.
Carry the returned claim ID with global --claim, renew during active work, and
release from cleanup. Accepted VM use is exclusive.
Releasing or renewing a claim also releases, or extends, the browser tabs its
work attached and reports that under "browser"; an expired claim's tabs are
released by the extension.
Ordinary is the default use class. --disruptive is required for host-visible
VM capture and host-injected pointer or keyboard recovery.
For cancellable queued use, choose run --wait DURATION with a local task.
Version 1 explicitly reports connection-owned waiting; v0 remains fail-fast.
"""


def workspace_usage() -> str:
    return """Usage: machine-control --target ALIAS workspace capabilities
       machine-control --target ALIAS workspace acquire --intent INTENT
           [--claim-duration DURATION] --reason TEXT
           --claimant-authority NAMESPACE --claimant-id ID
           [--session-id ID] [--label TEXT] [--metadata KEY=VALUE]...
       machine-control --target ALIAS workspace inventory
       machine-control --target ALIAS --claim CLAIM_ID workspace release HANDLE
       machine-control --target ALIAS workspace gc --dry-run

Acquisition returns an opaque workspace handle and its already-acquired
exclusive target-use claim. Use both for target operations and pass the claim
when releasing the workspace.
"""


def parse_global_options(
    arguments: list[str],
) -> tuple[argparse.Namespace, list[str]]:
    """Parse only options before COMMAND.

    Desktop operations also use ``--target`` for an application or window.
    Keeping the global parse bounded by COMMAND prevents that resource selector
    from replacing the logical machine selector.
    """
    values: dict[str, Any] = {
        "registry": None,
        "inventory_provider": None,
        "target": None,
        "workspace": None,
        "claim": None,
        "provision_run": None,
        "help": False,
    }
    index = 0
    while index < len(arguments):
        token = arguments[index]
        if token == "--help":
            values["help"] = True
            index += 1
            continue
        matched = False
        for option, name in (
            ("--registry", "registry"),
            ("--inventory-provider", "inventory_provider"),
            ("--target", "target"),
            ("--workspace", "workspace"),
            ("--claim", "claim"),
            ("--provision-run", "provision_run"),
        ):
            if token == option:
                if index + 1 >= len(arguments):
                    raise ClientError("usage", f"{option} requires a value")
                values[name] = arguments[index + 1]
                index += 2
                matched = True
                break
            if token.startswith(f"{option}="):
                value = token.partition("=")[2]
                if not value:
                    raise ClientError("usage", f"{option} requires a value")
                values[name] = value
                index += 1
                matched = True
                break
        if matched:
            continue
        break
    return argparse.Namespace(**values), arguments[index:]


def _dispatch(alias, target, remainder):
    operation = remainder[0]
    if operation != "claim" and operation_requires_claim(
        operation, remainder[1:]
    ):
        checked = require_selected_claim(
            target,
            operation_required_claim_use_class(
                operation, remainder[1:], target
            ),
        )
        if checked is not None:
            target = {**target, "_claimCheck": checked}
    if operation == "target":
        return handle_target(alias, target, remainder[1:])
    if operation == "run":
        from scoped_run import handle_run

        return handle_run(alias, target, remainder[1:])
    if operation == "claim":
        return handle_claim(alias, target, remainder[1:])
    if operation == "maintenance":
        return handle_maintenance(alias, target, remainder[1:])
    if operation == "workspace":
        return handle_workspace(alias, target, remainder[1:])
    if operation == "control":
        from control_session import handle_control

        return handle_control(alias, target, remainder[1:])
    if operation == "mcp":
        from agent_session_mcp import serve

        if target.get("_claimId"):
            raise ClientError("claim_selection_conflict", "The persistent MCP session acquires and owns its claim")
        return serve(alias, target, remainder[1:])
    if operation == "desktop":
        return handle_desktop(alias, target, remainder[1:])
    if operation == "grant":
        return handle_grant(alias, target, remainder[1:])
    if operation == "update":
        return send_resident_request(alias, target, update_request(remainder[1:]))
    if operation == "browser":
        return handle_browser(alias, target, remainder[1:])
    if operation == "ios":
        return handle_ios(alias, target, remainder[1:])
    if operation == "testbed":
        return exec_escape(target, remainder[1:], os_escape=False)
    if operation == "os":
        return exec_escape(target, remainder[1:], os_escape=True)
    raise ClientError(
        "unsupported_command", f"Unsupported command '{operation}'"
    )


def main(argv: list[str] | None = None) -> int:
    state: dict[str, int] = {}
    try:
        code = _main(argv, state)
    except BaseException:
        # A provisioning result that could not be persisted overrides even an
        # escaping error; the run already has an unpaired intent to inspect.
        if "override" in state:
            return state["override"]
        raise
    return state.get("override", code)


def _main(argv: list[str] | None, state: dict[str, int]) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    remainder: list[str] = []
    operation = "client"
    command = None
    token = None
    provision = None
    provision_token = None
    result = None
    try:
        known, remainder = parse_global_options(arguments)
        from scoped_run import apply_scope

        apply_scope(known, remainder)
        if known.help or not remainder:
            print(usage(), end="")
            return 0 if known.help else 2
        operation = remainder[0]
        if operation == "hid":
            result = run_hid(known, remainder[1:])
            return result
        help_text = command_help(remainder)
        if help_text is not None:
            print(help_text, end="")
            return 0
        if operation == "provision":
            try:
                value = provision_journal.handle(remainder[1:])
            except provision_journal.JournalError as error:
                raise ClientError("invalid_provision_request", str(error)) from error
            except (audit_history.AuditError, OSError, sqlite3.Error,
                    ValueError, UnicodeError) as error:
                raise ClientError("provision_journal_unavailable",
                    "Provisioning journal is unavailable or the request is invalid") from error
            if isinstance(value, str):
                print(value, end="")
            else:
                emit(value)
            return 0
        if operation == "usage":
            try:
                value = usage_journal.handle(
                    remainder[1:], target=known.target, claim=known.claim)
            except usage_journal.JournalError as error:
                raise ClientError("invalid_usage_request", str(error)) from error
            except (audit_history.AuditError, OSError, sqlite3.Error,
                    ValueError, UnicodeError) as error:
                raise ClientError("usage_journal_unavailable",
                    "Usage journal is unavailable or the request is invalid") from error
            if isinstance(value, str):
                print(value, end="")
            else:
                emit(value)
            return 0
        provision_id = known.provision_run or os.environ.get("MACHINE_CONTROL_PROVISION_RUN")
        cleanup = remainder[:2] in (
            ["claim", "release"], ["workspace", "release"],
            ["target", "shutdown"], ["grant", "revoke"],
        )
        if provision_id:
            try:
                provision = provision_journal.Command(
                    provision_id, remainder, known.claim)
                provision_token = _PROVISION_COMMAND.set(provision)
            except (provision_journal.JournalError, audit_history.AuditError,
                    OSError, sqlite3.Error, ValueError):
                if not cleanup:
                    raise ClientError("provision_journal_unavailable",
                        "Provisioning intent could not be persisted; nothing dispatched")
                print("machine-control: provisioning persistence unavailable; cleanup continues with a coverage gap", file=sys.stderr)
        if operation == "presentation":
            result = run_local_presentation(remainder[1:], known.target)
            return result
        if operation == "agent":
            from agent_interface import identity, instructions

            if remainder in (["agent", "identity"], ["agent", "identity", "--paths"]):
                emit(identity(paths="--paths" in remainder))
                result = 0
                return result
            if remainder == ["agent", "instructions"]:
                print(instructions(), end="")
                result = 0
                return result
            raise ClientError("usage", "agent requires identity [--paths]|instructions")
        if operation == "audit":
            try:
                emit(audit_history.handle(remainder[1:], target=known.target))
                result = 0
                return result
            except (audit_history.AuditError, OSError, sqlite3.Error,
                    ValueError, KeyError, TypeError) as error:
                raise ClientError(
                    "audit_history_unavailable",
                    "Controller audit history is unavailable or the query is invalid",
                ) from error
        if operation == "storage":
            from storage_analysis import handle

            emit(handle(remainder[1:]))
            result = 0
            return result
        if operation == "inventory":
            result = run_inventory(known.inventory_provider, remainder[1:])
            return result
        targets, registry_source = load_registry(
            known.registry, known.inventory_provider
        )
        if operation == "targets":
            if len(remainder) != 1:
                raise ClientError("usage", "targets accepts no arguments")
            emit(
                {
                    "schema": TARGET_SCHEMA,
                    "registrySource": registry_source,
                    "targets": [
                        {
                            **target_view(alias, target),
                            "adapterAvailable": command_available(target),
                        }
                        for alias, target in sorted(targets.items())
                    ],
                }
            )
            result = 0
            return result
        alias, target = select_target(targets, known.target)
        target = {
            **target,
            "environment": {
                **target.get("environment", {}),
                "MACHINE_CONTROL_CLAIM_POLICY": target.get(
                    "claimPolicy", "unsupported"
                ),
            },
        }
        if (ROOT / "client-runtime.json").is_file():
            target["environment"].update({
                "MACHINE_CONTROL_HOST_PYTHON": sys.executable,
                "MACHINE_CONTROL_CLAIMS_PYTHON": sys.executable,
            })
            if alias == "host" and target["platform"] == "windows":
                target["environment"]["MACHINE_CONTROL_DESKTOP_INSTALL_DIR"] = str(ROOT.parent)
        attendance = controller_host_attendance()
        if attendance and not os.environ.get("MACHINE_CONTROL_HOST_ATTENDANCE"):
            target["environment"]["MACHINE_CONTROL_HOST_ATTENDANCE"] = attendance
        if known.workspace is not None:
            if not _valid_workspace_handle(known.workspace):
                raise ClientError(
                    "invalid_workspace_handle",
                    "--workspace requires an opaque workspace handle",
                )
            target = {
                **target,
                "environment": {
                    **target.get("environment", {}),
                    "MACHINE_CONTROL_WORKSPACE_HANDLE": known.workspace,
                },
                "_workspaceHandle": known.workspace,
            }
        if known.claim is not None:
            if not _valid_claim_id(known.claim):
                raise ClientError(
                    "invalid_claim_id", "--claim is malformed. " + _claim_id_shape(known.claim)
                )
            target = {
                **target,
                "environment": {
                    **target.get("environment", {}),
                    "MACHINE_CONTROL_CLAIM_ID": known.claim,
                },
                "_claimId": known.claim,
            }
        target["environment"]["MACHINE_CONTROL_AUDIT_TARGET"] = alias
        if provision_id:
            target["environment"]["MACHINE_CONTROL_PROVISION_RUN"] = provision_id
        identifier = target.get("_claimId")
        if (operation == "claim" and len(remainder) >= 3
                and remainder[1] in {"renew", "release"}
                and _valid_claim_id(remainder[2])):
            identifier = remainder[2]
        try:
            command = audit_history.Command(alias, target["platform"], remainder, identifier)
        except (audit_history.AuditError, OSError, sqlite3.Error):
            # Missing history must not prevent prompt release or safe teardown.
            cleanup = remainder[:2] in (
                ["claim", "release"], ["workspace", "release"],
                ["target", "shutdown"], ["grant", "revoke"],
            )
            if not cleanup:
                raise ClientError(
                    "audit_unavailable",
                    "Controller audit intent could not be persisted; nothing dispatched",
                )
            audit_history.best_effort("cleanup.audit_unavailable", logicalTarget=alias, claimId=identifier)
        if command is not None:
            token = _AUDIT_COMMAND.set(command)
            if provision is not None:
                provision.bind(command)
        result = _dispatch(alias, target, remainder)
        if command is not None and command.finish(result) is None:
            result = result or 1
            return result
        return result
    except ClientError as error:
        emit(
            refusal(
                remainder[0] if remainder else "client",
                error.code,
                str(error),
                error.data,
            )
        )
        if command is not None:
            command.finish(error.exit_code, error.code)
        if provision is not None:
            provision.finish(error.exit_code, error.code)
        return error.exit_code
    except ValueError:
        emit(
            refusal(
                operation, "invalid_number", "A numeric argument is invalid"
            )
        )
        if command is not None:
            command.finish(2, "invalid_number")
        if provision is not None:
            provision.finish(2, "invalid_number")
        return 2
    finally:
        if command is not None and not command.finished:
            command.finish(error_code="client_aborted")
        if token is not None:
            _AUDIT_COMMAND.reset(token)
        persistence_failed = False
        if provision is not None and not provision.finished:
            # Includes offline commands and registry/claim refusals. A killed
            # process can leave an unpaired intent; never invent its outcome.
            persistence_failed = provision.finish(result, None) is None
        if provision_token is not None:
            _PROVISION_COMMAND.reset(provision_token)
        if persistence_failed and result is not None:
            state["override"] = result or 1


if __name__ == "__main__":
    # Scoped helpers import this module; preserve exception identity when the
    # implementation file itself is used as the entry point.
    sys.modules.setdefault("machine_control", sys.modules[__name__])
    raise SystemExit(main())
