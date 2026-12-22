#!/usr/bin/env python3
"""Local adapter for the Machine Control resident on this Mac.

The resident owns authorization. This adapter only selects the local socket,
attributes requests with the caller's claim ID, and projects doctor state.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
from pathlib import Path
import shutil
import select
import socket
import struct
import sys
import tempfile
import selectors
from typing import Any

DOCTOR_SCHEMA = "machine-control-doctor/v0"
PROFILE = "macos-host-resident"
SUPPORT = Path.home() / "Library" / "Application Support" / "MachineControl"
ARTIFACT_ROOT = Path.home() / "Library" / "Caches" / "machine-control" / "artifacts"
SOL_LOCAL = 0
LOCAL_PEERPID = 2
PROC_PIDTBSDINFO = 3
PROC_BSDINFO_SIZE = 136
PROC_FLAG_PA_SUSP = 0x1000
_LIBSYSTEM: Any = None


class ResidentSuspendedError(OSError):
    """Raised when macOS has Mach-suspended the listening resident (PROC_FLAG_PA_SUSP)."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        super().__init__(
            f"resident process (pid {pid}) is suspended by macOS (PROC_FLAG_PA_SUSP); "
            "force-quit and reopen Machine Control.app"
        )


def _libsystem() -> Any:
    global _LIBSYSTEM
    if _LIBSYSTEM is None:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        lib.proc_pidinfo.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int
        ]
        lib.proc_pidinfo.restype = ctypes.c_int
        _LIBSYSTEM = lib
    return _LIBSYSTEM


def peer_pid(client: socket.socket) -> int | None:
    if sys.platform != "darwin":
        return None
    try:
        raw = client.getsockopt(SOL_LOCAL, LOCAL_PEERPID, 4)
    except OSError:
        return None
    if len(raw) != 4:
        return None
    pid = struct.unpack("i", raw)[0]
    return pid if pid > 0 else None


def process_flags(pid: int) -> int | None:
    if sys.platform != "darwin" or pid <= 0:
        return None
    try:
        buf = ctypes.create_string_buffer(PROC_BSDINFO_SIZE)
        size = _libsystem().proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, buf, PROC_BSDINFO_SIZE)
    except OSError:
        return None
    if size < 4:
        return None
    return struct.unpack_from("=I", buf.raw, 0)[0]


def check_peer_suspended(client: socket.socket) -> None:
    pid = peer_pid(client)
    if pid is None:
        return
    flags = process_flags(pid)
    if flags is not None and (flags & PROC_FLAG_PA_SUSP):
        raise ResidentSuspendedError(pid)


def socket_path() -> str:
    return os.environ.get("MACHINE_CONTROL_HOST_SOCKET", str(SUPPORT / "control.sock"))


def call(request: dict[str, Any]) -> dict[str, Any]:
    timeout = 300.0
    if request.get("operation") == "grant.request":
        timeout = float(request.get("timeoutSeconds", 120)) + 15
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(socket_path())
        check_peer_suspended(client)
        try:
            client.sendall(json.dumps(request, separators=(",", ":")).encode() + b"\n")
            session = request.get("operation") == "session.control"
            if not session:
                try:
                    client.shutdown(socket.SHUT_WR)
                except OSError as error:
                    # Darwin reports ENOTCONN once the resident has answered
                    # and closed; its buffered reply is still readable.
                    if error.errno != errno.ENOTCONN:
                        raise
            chunks = []
            while True:
                chunk = client.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if chunk.endswith(b"\n"):
                    break
            if session:
                initial = json.loads(b"".join(chunks))
                if initial.get("accepted") is not True:
                    return initial
                parent = os.getppid()
                while os.getppid() == parent:
                    readable, _, _ = select.select([client], [], [], 1)
                    if readable:
                        final = bytearray()
                        while b"\n" not in final:
                            chunk = client.recv(65536)
                            if not chunk:
                                raise OSError("Control-session connection ended")
                            final.extend(chunk)
                            if len(final) > 1048576:
                                raise ValueError("Control-session response is too large")
                        return json.loads(final)
                    client.sendall(b'{"operation":"heartbeat"}\n')
                raise OSError("Control-session owner exited")
        except socket.timeout:
            check_peer_suspended(client)
            raise
    value = json.loads(b"".join(chunks))
    if not isinstance(value, dict):
        raise ValueError("resident returned a non-object result")
    return value


def control(argument: str) -> int:
    request = json.loads(argument)
    if not isinstance(request, dict):
        print("Request must be a JSON object", file=sys.stderr)
        return 2
    claim = os.environ.get("MACHINE_CONTROL_CLAIM_ID")
    if claim and "claimId" not in request:
        request["claimId"] = claim
    try:
        value = call(request)
    except (OSError, ValueError) as error:
        print(f"Machine Control resident is unavailable: {error}", file=sys.stderr)
        return 1
    print(json.dumps(value, separators=(",", ":"), sort_keys=True))
    return 0 if value.get("accepted") is True else 1


def readiness(value: Any) -> str:
    return "ready" if value == "ready" else "unavailable"


def surface_check(data: dict[str, Any]) -> dict[str, str]:
    """Report the person's surface modes; per-request grants no longer exist."""
    admission = data.get("admission") if isinstance(data.get("admission"), dict) else {}
    surfaces = admission.get("surfaces") if isinstance(admission.get("surfaces"), dict) else None
    if surfaces is None:
        return {"id": "grant", "status": "warn", "summary": "Surface access state is unavailable"}
    enabled = []
    for name in ("desktop", "browser"):
        view = surfaces.get(name) if isinstance(surfaces.get(name), dict) else {}
        if view.get("mode") in {"ask", "automatic"} and view.get("expired") is not True:
            enabled.append(f"{name.capitalize()} {view['mode']}")
    if not enabled:
        return {"id": "grant", "status": "warn",
                "summary": "Desktop and Browser access are Off; the person enables a surface in Machine Control"}
    return {"id": "grant", "status": "pass", "summary": "Surface access: " + ", ".join(enabled)}


def locked_console(data: dict[str, Any]) -> dict[str, str]:
    """Normalized routes usable now on a locked console, for agent guidance."""
    surfaces = data.get("admission", {}).get("surfaces", {}) if isinstance(data.get("admission"), dict) else {}
    desktop_on = surfaces.get("desktop", {}).get("mode") in {"ask", "automatic"}
    browser = data.get("browserWhileLocked") if isinstance(data.get("browserWhileLocked"), dict) else {}
    phase = data.get("lockedUse", {}).get("phase") if isinstance(data.get("lockedUse"), dict) else None
    return {"browser": "available" if browser.get("active") is True else "unavailable",
            "desktop": "prepared_console" if desktop_on and phase in {"ready", "active"} else "unavailable",
            "access": "on" if any(surfaces.get(name, {}).get("mode") in {"ask", "automatic"}
                                  for name in ("desktop", "browser")) else "off"}


def doctor() -> int:
    checks: list[dict[str, str]] = []
    states = {
        "power": "running",
        "administration": "unavailable",
        "resident": "unavailable",
        "desktop": "unknown",
        "semantic": "unknown",
        "capture": "unknown",
        "input": "unknown",
        "outer": "unavailable",
    }
    extensions: dict[str, Any] = {"transport": "local_socket"}
    try:
        status = call({"operation": "status"})
        data = status.get("data") if isinstance(status.get("data"), dict) else {}
        states["resident"] = "ready" if status.get("accepted") is True else "degraded"
        desktop = data.get("desktopState", "unknown")
        states["desktop"] = desktop if desktop in {"unlocked", "locked", "no_session"} else "unknown"
        states["semantic"] = readiness(data.get("semanticState"))
        states["capture"] = readiness(data.get("captureState"))
        states["input"] = readiness(data.get("inputState"))
        deployment = data.get("deployment") if isinstance(data.get("deployment"), dict) else {}
        extensions["deployment"] = deployment
        if isinstance(data.get("lockScreen"), dict):
            extensions["lockScreen"] = data["lockScreen"]
        for name, fields in {
            "lockedUse": ("supported", "enabled", "phase", "permissionReady", "helperHealthy", "pauseReason",
                          "pausedUntilManualUnlock", "recoveryCondition", "recoveryDelaySeconds", "onlineDisplays", "multiDisplayQualification"),
            "browser": ("connected", "route", "extensionVersion", "health", "consecutiveTimeouts", "blockedTabs", "openDialogs", "pendingRequests", "lastSuccessAt"),
            "browserWhileLocked": ("supported", "enabled", "active", "requiresUnlockedApproval", "route"),
        }.items():
            if isinstance(data.get(name), dict):
                extensions[name] = {key:data[name][key] for key in fields if key in data[name]}
        verification = data.get("callerVerification")
        if isinstance(verification, dict):
            # Display labels only; refusals and status never carry requirements.
            extensions["callerVerification"] = {key: verification[key] for key in
                ("mode", "supported", "unsupportedReason", "storageInvalid", "approvedHosts", "limits")
                if key in verification}
            if isinstance(verification.get("approvedHosts"), list):
                extensions["callerVerification"]["approvedHosts"] = [
                    {key: host.get(key) for key in ("name", "publisher")}
                    for host in verification["approvedHosts"] if isinstance(host, dict)]
            if verification.get("mode") == "verified_only":
                checks.append({"id": "caller_verification", "status": "pass",
                               "summary": "Only verified callers is on; requests must come from an app the operator "
                                          "approved, and other callers refuse with caller_not_verified"})
        locked_use = extensions.get("lockedUse", {})
        if locked_use.get("enabled") or locked_use.get("phase") in {"paused", "recovering"}:
            checks.append({"id":"locked_use", "status":"pass" if locked_use.get("phase") == "ready" else "warn",
                           "summary":"Covered control phase: " + str(locked_use.get("phase", "unknown"))})
        if states["desktop"] == "locked":
            extensions["lockedConsole"] = locked_console(data)
        if extensions.get("browser", {}).get("health") == "degraded":
            checks.append({"id":"browser", "status":"warn", "summary":"Browser requests have timed out; connection alone does not establish route health"})
        checks.append({"id": "resident", "status": "pass",
                       "summary": "Machine Control resident is reachable"})
        checks.append(surface_check(data))
    except ResidentSuspendedError:
        extensions["residentSuspended"] = True
        checks.append({
            "id": "resident",
            "status": "fail",
            "summary": "Machine Control resident is suspended by macOS (PROC_FLAG_PA_SUSP); "
                       "force-quit and reopen Machine Control.app",
        })
    except (OSError, ValueError) as error:
        checks.append({"id": "resident", "status": "fail",
                       "summary": f"Machine Control resident is unavailable: {error.__class__.__name__}"})
    for name in ("desktop", "semantic", "capture", "input"):
        good = states[name] in {"ready", "unlocked"}
        checks.append({"id": name, "status": "pass" if good else "fail",
                       "summary": f"{name.capitalize()} state: {states[name]}"})
    checks.append({"id": "outer", "status": "skip",
                   "summary": "A physical host has no outer recovery route"})
    ready = states["resident"] == "ready" and states["desktop"] == "unlocked" and all(
        states[name] == "ready" for name in ("semantic", "capture", "input"))
    print(json.dumps({
        "schema": DOCTOR_SCHEMA,
        "ready": ready,
        "target": {"platform": "macos", "profile": PROFILE, "kind": "desktop"},
        "states": states,
        "checks": checks,
        "lifecycleOperations": [],
        "extensions": extensions,
    }, separators=(",", ":"), sort_keys=True))
    return 0 if ready else 1


def artifact_fetch(arguments: list[str]) -> int:
    if not 1 <= len(arguments) <= 2:
        print("Usage: machost artifact-fetch ARTIFACT [OUTPUT]", file=sys.stderr)
        return 2
    source = Path(arguments[0])
    root = ARTIFACT_ROOT.resolve()
    try:
        resolved = source.resolve(strict=True)
    except OSError:
        print("Artifact does not exist", file=sys.stderr)
        return 1
    if not source.is_absolute() or ".." in source.parts or resolved.parent != root \
            or not resolved.is_file():
        print("Refusing artifact path outside the resident artifact root", file=sys.stderr)
        return 2
    if len(arguments) == 2:
        output = Path(arguments[1])
        output.parent.mkdir(parents=True, exist_ok=True)
    else:
        output = Path(tempfile.mkdtemp(prefix="machost-artifact.")) / resolved.name
    shutil.copyfile(resolved, output)
    print(output)
    return 0


def channel() -> int:
    """Relay a live SDK channel; EOF or parent loss ends ownership."""
    parent = os.getppid()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(socket_path())
        check_peer_suspended(client)
        with selectors.DefaultSelector() as selector:
            selector.register(sys.stdin.buffer, selectors.EVENT_READ, "input")
            selector.register(client, selectors.EVENT_READ, "resident")
            while os.getppid() == parent:
                for key, _ in selector.select(1):
                    chunk = os.read(key.fd, 16384)
                    if not chunk:
                        return 0
                    if key.data == "input":
                        client.sendall(chunk)
                    else:
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
    return 0


def main(arguments: list[str]) -> int:
    if not arguments:
        return 2
    command, rest = arguments[0], arguments[1:]
    if command == "channel" and not rest:
        return channel()
    if command in {"control", "control-local"} and len(rest) == 1:
        return control(rest[0])
    if command == "doctor":
        return doctor()
    if command == "artifact-fetch":
        return artifact_fetch(rest)
    print(f"Unknown machost command: {command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
