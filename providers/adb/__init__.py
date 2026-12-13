"""Neutral Android Debug Bridge provider primitives."""

from .capture import Capture, CaptureError, capture_screen
from .client import (
    SHELL_TIMEOUT_EXIT,
    AdbClient,
    AdbDevice,
    AdbError,
    describe_adb_server,
    find_adb,
    parse_battery,
    parse_resolved_component,
    parse_wake_state,
    resolve_launcher_component,
    run_bounded_shell,
)

from .fleet import (
    RemoteHost,
    find_remote_serial,
    list_remote_devices,
    load_remote_hosts,
    probe_adb_server,
    probe_adb_version,
)

__all__ = [
    "Capture",
    "CaptureError",
    "capture_screen",
    "SHELL_TIMEOUT_EXIT",
    "AdbClient",
    "AdbDevice",
    "AdbError",
    "RemoteHost",
    "describe_adb_server",
    "find_adb",
    "find_remote_serial",
    "list_remote_devices",
    "load_remote_hosts",
    "probe_adb_server",
    "probe_adb_version",
    "parse_battery",
    "parse_resolved_component",
    "parse_wake_state",
    "resolve_launcher_component",
    "run_bounded_shell",
]
