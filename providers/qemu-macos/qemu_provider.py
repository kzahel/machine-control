#!/usr/bin/env python3
"""Headless Homebrew QEMU/HVF primitives for Apple silicon macOS controllers.

One VM is one directory holding a `vm.json` manifest, its disk and its UEFI
variables. QEMU runs detached with no display backend, so no operation here
opens a window, changes the frontmost application, or sends an Apple Event.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterator, Sequence
import uuid
import zlib

try:
    import fcntl
except ImportError:  # Windows only collects this module's tests.
    fcntl = None  # type: ignore[assignment]

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libvirt-linux"))
from libvirt_provider import (  # noqa: E402
    ProviderError, named_key_events, nonnegative_integer, pointer_events,
    positive_integer, require_uuid, text_input_events,
)


MANIFEST_SCHEMA = "machine-control-qemu-macos/v1"
HOST_SCHEMA = "machine-control-qemu-macos-host-doctor/v0"
INSPECT_SCHEMA = "machine-control-qemu-macos-inspect/v0"
STATE_SCHEMA = "machine-control-qemu-macos-state/v0"
FIRMWARE_CANDIDATES = (
    "/opt/homebrew/share/qemu/edk2-aarch64-code.fd",
    "/usr/local/share/qemu/edk2-aarch64-code.fd",
)
PFLASH_BYTES = 64 * 1024 * 1024
# sun_path is 104 bytes on macOS, including the terminating NUL.
SOCKET_PATH_LIMIT = 103
LONGEST_SOCKET = "swtpm.sock"
LOCK_NAME = ".run.lock"
FILE_CHUNK = 48 * 1024
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,127}")
MAC_ADDRESS = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}")
UTM_DISK_INTERFACES = {"VirtIO": "virtio-blk", "NVMe": "nvme"}
# Everything a run may leave behind except its two bounded diagnostic logs.
RUNTIME_FILES = (
    "qmp.sock", "qga.sock", "qga.lock", "swtpm.sock", "swtpm.log", "pid",
    "state.json", "screendump.ppm", "disposable.qcow2", "efi_vars.fd",
    "tpmdata",
)


@dataclass(frozen=True)
class Configuration:
    vm_dir: str
    expected_uuid: str
    expected_name: str
    qemu: str
    qemu_img: str
    swtpm: str
    runtime_root: str
    ssh_port: int
    boot_timeout: int
    shutdown_timeout: int
    exec_timeout: int
    minimum_free_bytes: int

    @classmethod
    def from_environment(cls) -> "Configuration":
        # Adapters pass an unset port as an empty string: pick a free one.
        port = os.environ.get("MC_QEMU_SSH_PORT") or "0"
        if not port.isdecimal() or int(port) > 65535:
            raise ProviderError(
                "configuration_invalid", "MC_QEMU_SSH_PORT is not a TCP port"
            )
        return cls(
            vm_dir=os.environ.get("MC_QEMU_VM_DIR", ""),
            expected_uuid=os.environ.get("MC_QEMU_EXPECTED_UUID", ""),
            expected_name=os.environ.get("MC_QEMU_EXPECTED_NAME", ""),
            qemu=os.environ.get("MC_QEMU_BIN") or "qemu-system-aarch64",
            qemu_img=os.environ.get("MC_QEMU_IMG", ""),
            swtpm=os.environ.get("MC_QEMU_SWTPM") or "swtpm",
            runtime_root=os.environ.get("MC_QEMU_RUNTIME_DIR", ""),
            ssh_port=int(port),
            boot_timeout=positive_integer("MC_QEMU_BOOT_TIMEOUT", 600),
            shutdown_timeout=positive_integer("MC_QEMU_SHUTDOWN_TIMEOUT", 180),
            exec_timeout=positive_integer("MC_QEMU_EXEC_TIMEOUT", 300),
            minimum_free_bytes=nonnegative_integer("MC_QEMU_MIN_FREE_BYTES", 0),
        )


def run(arguments: Sequence[str], *, timeout: int = 60) -> str:
    try:
        completed = subprocess.run(
            list(arguments), text=True, capture_output=True, timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ProviderError(
            "provider_unavailable", "A local QEMU tool could not run"
        ) from error
    if completed.returncode != 0:
        debug(completed.stderr)
        raise ProviderError(
            "provider_refused", "A local QEMU tool refused the operation"
        )
    return completed.stdout


def debug(text: str) -> None:
    if os.environ.get("MC_QEMU_DEBUG") == "true" and text.strip():
        print(text.rstrip(), file=sys.stderr)


def qemu_binary(configuration: Configuration) -> str:
    path = shutil.which(configuration.qemu)
    if path is None:
        raise ProviderError("qemu_unavailable", "qemu-system-aarch64 is unavailable")
    return path


def qemu_img_binary(configuration: Configuration) -> str:
    """Prefer the qemu-img shipped with the selected QEMU.

    Other SDKs put their own, older qemu-img first on PATH.
    """
    if configuration.qemu_img:
        path = shutil.which(configuration.qemu_img)
    else:
        path = None
        qemu = shutil.which(configuration.qemu)
        if qemu is not None:
            path = shutil.which(str(Path(qemu).with_name("qemu-img")))
        path = path or shutil.which("qemu-img")
    if path is None:
        raise ProviderError("qemu_img_unavailable", "qemu-img is unavailable")
    return path


def firmware_path(configuration: Configuration, configured: str = "") -> Path:
    if configured:
        candidates = [configured]
    else:
        candidates = list(FIRMWARE_CANDIDATES)
        qemu = shutil.which(configuration.qemu)
        if qemu is not None:
            candidates.insert(0, str(
                Path(qemu).resolve().parents[1] / "share/qemu/edk2-aarch64-code.fd"
            ))
    for candidate in candidates:
        if Path(candidate).is_file():
            return Path(candidate)
    raise ProviderError("firmware_unavailable", "The AArch64 UEFI firmware is unavailable")


# --- manifest -------------------------------------------------------------


@dataclass(frozen=True)
class Manifest:
    directory: Path
    uuid: str
    name: str
    os: str
    cpus: int
    memory_mb: int
    disk: Path
    disk_interface: str
    disk_serial: str
    efi_code: str
    efi_vars: Path
    mac_address: str
    display_width: int
    display_height: int
    tpm: bool
    extra_drives: tuple[Path, ...]
    backing: dict[str, Any] | None
    derived_from: str


def manifest_error(message: str) -> ProviderError:
    return ProviderError("manifest_invalid", message)


def load_manifest(directory: Path) -> Manifest:
    try:
        value = json.loads((directory / "vm.json").read_text(encoding="utf-8"))
    except OSError as error:
        raise ProviderError(
            "manifest_unavailable", "The VM manifest is unavailable"
        ) from error
    except ValueError as error:
        raise manifest_error("The VM manifest is not valid JSON") from error
    return parse_manifest(directory, value)


def parse_manifest(directory: Path, value: Any) -> Manifest:
    if not isinstance(value, dict) or value.get("schema") != MANIFEST_SCHEMA:
        raise manifest_error("The VM manifest schema is unsupported")

    def text(key: str, default: str | None = None) -> str:
        result = value.get(key, default)
        if not isinstance(result, str) or "\0" in result or "\n" in result:
            raise manifest_error(f"The VM manifest {key} is invalid")
        return result

    def integer(key: str, minimum: int, maximum: int, default: int | None = None) -> int:
        result = value.get(key, default)
        if type(result) is not int or not minimum <= result <= maximum:
            raise manifest_error(f"The VM manifest {key} is invalid")
        return result

    def path(raw: Any, key: str) -> Path:
        if not isinstance(raw, str) or not raw or "\0" in raw or "\n" in raw:
            raise manifest_error(f"The VM manifest {key} is invalid")
        return directory / raw  # An absolute path replaces the directory.

    identifier = text("uuid")
    try:
        require_uuid(identifier)
    except ProviderError as error:
        raise manifest_error("The VM manifest uuid is invalid") from error
    name = text("name")
    if not SAFE_NAME.fullmatch(name):
        raise manifest_error("The VM manifest name is invalid")
    operating_system = text("os")
    if operating_system not in {"linux", "windows"}:
        raise manifest_error("The VM manifest os must be linux or windows")
    if text("arch", "aarch64") != "aarch64":
        raise ProviderError(
            "native_architecture_required", "The VM architecture must be aarch64"
        )
    interface = text("disk_interface", "virtio-blk")
    if interface not in UTM_DISK_INTERFACES.values():
        raise manifest_error("The VM manifest disk_interface is invalid")
    serial = text("disk_serial", "")
    if not re.fullmatch(r"[A-Za-z0-9-]{0,20}", serial):
        raise manifest_error("The VM manifest disk_serial is invalid")
    mac_address = text("mac_address", "")
    if mac_address and not MAC_ADDRESS.fullmatch(mac_address):
        raise manifest_error("The VM manifest mac_address is invalid")
    tpm = value.get("tpm", False)
    if type(tpm) is not bool:
        raise manifest_error("The VM manifest tpm must be true or false")
    drives = value.get("extra_drives", [])
    if not isinstance(drives, list) or len(drives) > 4:
        raise manifest_error("The VM manifest extra_drives is invalid")
    backing = value.get("backing")
    if backing is not None and not (
        isinstance(backing, dict) and isinstance(backing.get("path"), str)
        and type(backing.get("size")) is int
        and type(backing.get("modified_ns")) is int
    ):
        raise manifest_error("The VM manifest backing record is invalid")
    return Manifest(
        directory=directory,
        uuid=identifier,
        name=name,
        os=operating_system,
        cpus=integer("cpus", 1, 64),
        memory_mb=integer("memory_mb", 512, 1024 * 1024),
        disk=path(value.get("disk"), "disk"),
        disk_interface=interface,
        disk_serial=serial,
        efi_code=text("efi_code", ""),
        efi_vars=path(value.get("efi_vars"), "efi_vars"),
        mac_address=mac_address,
        display_width=integer("display_width", 640, 7680, 1280),
        display_height=integer("display_height", 480, 4320, 800),
        tpm=tpm,
        extra_drives=tuple(path(item, "extra_drives") for item in drives),
        backing=backing,
        derived_from=text("derived_from", ""),
    )


def configured_directory(configuration: Configuration) -> Path:
    if not configuration.vm_dir:
        raise ProviderError(
            "identity_unpinned",
            "The VM directory is unconfigured. Set WINVM_QEMU_VM_DIR or "
            "LINUXVM_QEMU_VM_DIR, or select another provider")
    directory = Path(configuration.vm_dir).expanduser()
    if not directory.is_absolute():
        raise ProviderError("configuration_invalid", "The VM directory must be absolute")
    return directory.resolve()


def selected_manifest(
    configuration: Configuration, *, require_pin: bool = True
) -> Manifest:
    """Load the manifest and require it to match private inventory."""
    manifest = load_manifest(configured_directory(configuration))
    if require_pin and require_uuid(configuration.expected_uuid) != require_uuid(
        manifest.uuid
    ):
        raise ProviderError(
            "identity_mismatch", "The VM UUID does not match private inventory"
        )
    if configuration.expected_name and manifest.name != configuration.expected_name:
        raise ProviderError(
            "identity_mismatch", "The VM name does not match private inventory"
        )
    return manifest


def backing_record(path: Path) -> dict[str, Any]:
    info = path.stat()
    return {"path": str(path), "size": info.st_size, "modified_ns": info.st_mtime_ns}


def backing_owner(manifest: Manifest) -> Manifest | None:
    """The VM whose directory holds this overlay's base disk, if any."""
    if manifest.backing is None:
        return None
    directory = Path(manifest.backing["path"]).parent
    return load_manifest(directory) if (directory / "vm.json").is_file() else None


def validate_backing(manifest: Manifest) -> None:
    """An overlay is meaningless once anything has written to its base."""
    current: Manifest | None = manifest
    while current is not None and current.backing is not None:
        try:
            actual = backing_record(Path(current.backing["path"]))
        except OSError as error:
            raise ProviderError(
                "backing_unavailable", "The overlay's base disk is unavailable"
            ) from error
        if actual != current.backing:
            raise ProviderError(
                "backing_changed", "The overlay's base disk changed after derivation"
            )
        current = backing_owner(current)


def validate_storage(configuration: Configuration, manifest: Manifest) -> None:
    try:
        with manifest.disk.open("rb") as stream:
            magic = stream.read(4)
        vars_size = manifest.efi_vars.stat().st_size
    except OSError as error:
        raise ProviderError(
            "storage_unavailable", "The VM disk or UEFI variables are unavailable"
        ) from error
    if magic != b"QFI\xfb":
        raise ProviderError("storage_invalid", "The VM disk must be QCOW2")
    if vars_size != PFLASH_BYTES:
        raise ProviderError("storage_invalid", "The UEFI variable store must be 64 MiB")
    if firmware_path(configuration, manifest.efi_code).stat().st_size != PFLASH_BYTES:
        raise ProviderError("firmware_invalid", "The UEFI firmware must be 64 MiB")
    if not all(drive.is_file() for drive in manifest.extra_drives):
        raise ProviderError("storage_unavailable", "An extra drive is unavailable")
    validate_backing(manifest)


def identity_value(manifest: Manifest) -> dict[str, Any]:
    """What `selected_manifest` proved, and nothing about storage.

    Adapters guard every operation with this. A running VM must stay stoppable
    after its base disk changed or an extra drive went away.
    """
    return {"schema": INSPECT_SCHEMA, "identityVerified": True, "os": manifest.os}


def inspect_value(configuration: Configuration, manifest: Manifest) -> dict[str, Any]:
    validate_storage(configuration, manifest)
    return identity_value(manifest) | {
        "architecture": "aarch64",
        "machine": "virt",
        "acceleration": "hvf",
        "cpus": manifest.cpus,
        "memoryMb": manifest.memory_mb,
        "tpm2": manifest.tpm,
        "guestAgentChannel": True,
        "display": {"backend": "none"} | (
            {"device": "ramfb"} if manifest.os == "windows" else {
                "device": "virtio-gpu",
                "width": manifest.display_width,
                "height": manifest.display_height,
            }
        ),
        "primaryDisk": {
            "format": "qcow2",
            "bus": manifest.disk_interface,
            "path": str(manifest.disk),
            "overlay": manifest.backing is not None,
        },
    }


# --- run lock and runtime directory ----------------------------------------
#
# macOS QEMU has no OFD locks and therefore no working image locking. The QEMU
# process instead inherits an exclusive flock on `<vm_dir>/.run.lock`, which
# the kernel drops exactly when that process is gone. The lock file also names
# the process and its runtime directory. The process is trusted only while the
# lock is held; the directory also tells a later caller what a crash left.
# A running overlay additionally shares the lock of the VM that owns its base.


def try_lock(path: Path, operation: int) -> int | None:
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, operation | fcntl.LOCK_NB)
        return descriptor
    except OSError as error:
        os.close(descriptor)
        if error.errno in {errno.EWOULDBLOCK, errno.EAGAIN}:
            return None
        raise


def is_running(manifest: Manifest) -> bool:
    descriptor = try_lock(manifest.directory / LOCK_NAME, fcntl.LOCK_SH)
    if descriptor is None:
        return True
    os.close(descriptor)
    return False


def runtime_leaf(manifest: Manifest) -> str:
    # Separate directories may legitimately hold copies with the same UUID.
    return (
        require_uuid(manifest.uuid)[:8] + "-"
        + hashlib.sha256(os.fsencode(manifest.directory)).hexdigest()[:6]
    )


def default_runtime_directory(configuration: Configuration, manifest: Manifest) -> Path:
    leaf = runtime_leaf(manifest)

    def fits(root: Path) -> bool:
        return len(os.fsencode(root / leaf / LONGEST_SOCKET)) <= SOCKET_PATH_LIMIT

    if configuration.runtime_root:
        root = Path(configuration.runtime_root).expanduser()
        if not root.is_absolute() or not fits(root):
            raise ProviderError(
                "runtime_path_invalid",
                "The QEMU runtime directory is relative or too long for a socket",
            )
        return root / leaf
    # Not TMPDIR or /tmp by default: both are reaped under a long-running VM,
    # and callers with different TMPDIR values would disagree about the path.
    state = Path(
        os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    ) / "machine-control/qemu"
    if state.is_absolute() and fits(state):
        return state / leaf
    return Path("/tmp") / f"mc-qemu-{os.getuid()}" / leaf


def recorded_runtime(manifest: Manifest) -> Path | None:
    try:
        record = json.loads((manifest.directory / LOCK_NAME).read_text())
        return Path(record["runtime"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def runtime_directory(configuration: Configuration, manifest: Manifest) -> Path:
    recorded = recorded_runtime(manifest) if is_running(manifest) else None
    return recorded or default_runtime_directory(configuration, manifest)


def finished_runtimes(configuration: Configuration, manifest: Manifest) -> list[Path]:
    """Every directory a finished run of this VM may have used.

    The last run may have had another runtime root than this caller. A copied
    VM directory brings the original's record along, so accept a recorded
    directory only under the name that belongs to this VM directory.
    """
    runtimes = [default_runtime_directory(configuration, manifest)]
    recorded = recorded_runtime(manifest)
    if (recorded is not None and recorded.is_absolute()
            and recorded.name == runtime_leaf(manifest) and recorded not in runtimes):
        runtimes.append(recorded)
    return runtimes


def private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ProviderError(
            "runtime_directory_unsafe", "The QEMU runtime directory is not private"
        )
    path.chmod(0o700)


def prepare_runtime(path: Path) -> None:
    private_directory(path.parent)
    private_directory(path)


def write_private(path: Path, text: str) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".write.", dir=path.parent)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(text)
    os.replace(temporary, path)


def read_state(runtime: Path) -> dict[str, Any]:
    try:
        value = json.loads((runtime / "state.json").read_text(encoding="utf-8"))
        if value.get("schema") == STATE_SCHEMA and type(value.get("pid")) is int:
            return value
    except (OSError, ValueError, AttributeError):
        pass
    raise ProviderError(
        "runtime_unavailable", "The running VM's runtime state is unavailable"
    )


def process_matches(pid: int, marker: str) -> bool:
    """Never signal a recycled PID: its command line must name our socket."""
    completed = subprocess.run(
        ["ps", "-ww", "-o", "command=", "-p", str(pid)],
        capture_output=True, text=True, check=False,
    )
    return completed.returncode == 0 and marker in completed.stdout


def stop_helper(runtime: Path) -> None:
    try:
        pid = read_state(runtime).get("swtpm_pid")
    except ProviderError:
        return
    marker = str(runtime / "swtpm.sock")
    if type(pid) is not int:
        return
    for number in (signal.SIGTERM, signal.SIGKILL):
        if not process_matches(pid, marker):
            break
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            break
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and process_matches(pid, marker):
            time.sleep(0.05)
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass


def clean_runtime(runtime: Path) -> None:
    """Remove a finished run. The caller must hold the exclusive run lock."""
    stop_helper(runtime)
    for name in RUNTIME_FILES:
        (runtime / name).unlink(missing_ok=True)
    shutil.rmtree(runtime / "tpm", ignore_errors=True)


def clean_stale_runtime(
    configuration: Configuration, manifest: Manifest, stopped: Path | None = None
) -> None:
    """Clean up after a finished run; `stopped` is one the caller just ended."""
    def leftovers() -> list[Path]:
        runtimes = finished_runtimes(configuration, manifest)
        if stopped is not None and stopped not in runtimes:
            runtimes.append(stopped)
        return [runtime for runtime in runtimes if any(
            os.path.lexists(runtime / name) for name in RUNTIME_FILES)]

    if not leftovers():
        return
    descriptor = try_lock(manifest.directory / LOCK_NAME, fcntl.LOCK_EX)
    if descriptor is not None:
        try:
            for runtime in leftovers():
                clean_runtime(runtime)
        finally:
            os.close(descriptor)


# --- QMP -------------------------------------------------------------------


class JsonSocket:
    def __init__(self, path: Path, timeout: float):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.settimeout(timeout)
        try:
            self.socket.connect(str(path))
        except OSError:
            self.socket.close()
            raise
        self.buffer = b""

    def close(self) -> None:
        self.socket.close()

    def send(self, data: bytes) -> None:
        self.socket.sendall(data)

    def read_until(self, delimiter: bytes, deadline: float) -> bytes:
        searched = 0
        while True:
            position = self.buffer.find(delimiter, searched)
            if position >= 0:
                data = self.buffer[:position]
                self.buffer = self.buffer[position + len(delimiter):]
                return data
            searched = len(self.buffer)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("socket deadline passed")
            self.socket.settimeout(remaining)
            chunk = self.socket.recv(1024 * 1024)
            if not chunk:
                raise ConnectionError("socket closed")
            self.buffer += chunk


class Qmp:
    """One serialized monitor session; QEMU serves one client at a time."""

    def __init__(self, runtime: Path, timeout: float = 10):
        self.timeout = timeout
        try:
            self.stream = JsonSocket(runtime / "qmp.sock", timeout)
        except OSError as error:
            raise ProviderError(
                "monitor_unavailable", "The QEMU monitor is unavailable"
            ) from error
        try:
            greeting = self.message(time.monotonic() + timeout)
            if "QMP" not in greeting:
                raise ProviderError("monitor_invalid", "The QEMU monitor is invalid")
            self.execute("qmp_capabilities")
        except BaseException:
            self.stream.close()
            raise

    def __enter__(self) -> "Qmp":
        return self

    def __exit__(self, *_: object) -> None:
        self.stream.close()

    def message(self, deadline: float) -> dict[str, Any]:
        try:
            value = json.loads(self.stream.read_until(b"\n", deadline))
        except (OSError, ValueError) as error:
            raise ProviderError(
                "monitor_unavailable", "The QEMU monitor did not answer"
            ) from error
        if not isinstance(value, dict):
            raise ProviderError("monitor_invalid", "The QEMU monitor is invalid")
        return value

    def execute(self, command: str, **arguments: Any) -> Any:
        payload: dict[str, Any] = {"execute": command}
        if arguments:
            payload["arguments"] = arguments
        deadline = time.monotonic() + self.timeout
        try:
            self.stream.send(json.dumps(payload).encode() + b"\n")
        except OSError as error:
            raise ProviderError(
                "monitor_unavailable", "The QEMU monitor is unavailable"
            ) from error
        while True:
            value = self.message(deadline)
            if "return" in value:
                return value["return"]
            if "error" in value:
                debug(json.dumps(value["error"]))
                raise ProviderError(
                    "monitor_refused", "The QEMU monitor refused the operation"
                )
            # Anything else is an asynchronous event.


def verify_monitor(qmp: Qmp, manifest: Manifest) -> None:
    actual = qmp.execute("query-uuid")
    if require_uuid(actual.get("UUID", "")) != require_uuid(manifest.uuid):
        raise ProviderError(
            "identity_mismatch", "The live VM UUID does not match private inventory"
        )


def vm_state(configuration: Configuration, manifest: Manifest) -> str:
    deadline = time.monotonic() + 3
    while is_running(manifest):
        try:
            with Qmp(runtime_directory(configuration, manifest)) as qmp:
                verify_monitor(qmp, manifest)
                status = qmp.execute("query-status").get("status")
            if status in {"running", "prelaunch", "inmigrate"}:
                return "started"
            if status in {"paused", "suspended"}:
                return "suspended"
            return "unknown"
        except ProviderError as error:
            if error.code == "identity_mismatch" or time.monotonic() >= deadline:
                return "unknown"
            time.sleep(0.1)  # The process is starting or exiting.
    clean_stale_runtime(configuration, manifest)
    return "stopped"


def require_started(configuration: Configuration, manifest: Manifest) -> Path:
    if vm_state(configuration, manifest) != "started":
        raise ProviderError("target_not_running", "The VM is not running")
    return runtime_directory(configuration, manifest)


def wait_until_exited(manifest: Manifest, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while is_running(manifest):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


# --- launch ----------------------------------------------------------------


def option(value: Any) -> str:
    """Escape one value inside a comma-separated QEMU option."""
    return str(value).replace(",", ",,")


def display_arguments(manifest: Manifest) -> list[str]:
    if manifest.os == "windows":
        # The Windows boot manager needs the linear framebuffer that only
        # ramfb gives AArch64 UEFI. Do not add virtio-gpu beside it: the
        # VirtIO display driver in UTM's guest tools then bugchecks (0x50).
        return ["-device", "ramfb"]
    return [
        "-device", f"virtio-gpu-pci,xres={manifest.display_width},"
        f"yres={manifest.display_height}",
    ]


def qemu_arguments(
    configuration: Configuration,
    manifest: Manifest,
    runtime: Path,
    *,
    disk: Path,
    efi_vars: Path,
    ssh_port: int,
) -> list[str]:
    serial = f",serial={manifest.disk_serial}" if manifest.disk_serial else ""
    model = "nvme" if manifest.disk_interface == "nvme" else "virtio-blk-pci"
    mac = f",mac={manifest.mac_address}" if manifest.mac_address else ""
    arguments = [
        qemu_binary(configuration),
        "-nodefaults",
        "-no-user-config",
        "-name", option(manifest.name),
        "-uuid", manifest.uuid,
        "-display", "none",
        "-machine", "virt,accel=hvf,highmem=on",
        "-cpu", "host",
        "-smp", str(manifest.cpus),
        "-m", f"{manifest.memory_mb}M",
        "-drive", "if=pflash,unit=0,format=raw,readonly=on,file="
        + option(firmware_path(configuration, manifest.efi_code)),
        "-drive", f"if=pflash,unit=1,format=raw,file={option(efi_vars)}",
        *display_arguments(manifest),
        "-device", "qemu-xhci,id=xhci",
        "-device", "usb-kbd,bus=xhci.0",
        "-device", "usb-tablet,bus=xhci.0",
        "-netdev", "user,id=net0,"
        f"hostfwd=tcp:127.0.0.1:{ssh_port}-:22",
        "-device", f"virtio-net-pci,netdev=net0{mac}",
        "-drive", "if=none,id=disk0,format=qcow2,discard=unmap,"
        f"detect-zeroes=unmap,file={option(disk)}",
        "-device", f"{model},drive=disk0,bootindex=0{serial}",
        "-device", "virtio-serial-pci",
        "-chardev", "socket,id=qga0,server=on,wait=off,path="
        + option(runtime / "qga.sock"),
        "-device", "virtserialport,chardev=qga0,name=org.qemu.guest_agent.0",
        "-device", "virtio-rng-pci",
        "-serial", f"file:{runtime / 'serial.log'}",
        "-qmp", f"unix:{option(runtime / 'qmp.sock')},server=on,wait=off",
    ]
    for index, drive in enumerate(manifest.extra_drives):
        arguments += [
            "-drive", f"if=none,id=extra{index},format=raw,media=cdrom,"
            f"readonly=on,file={option(drive)}",
            "-device", f"usb-storage,bus=xhci.0,drive=extra{index},removable=on",
        ]
    if manifest.tpm:
        arguments += [
            "-chardev", f"socket,id=chrtpm,path={option(runtime / 'swtpm.sock')}",
            "-tpmdev", "emulator,id=tpm0,chardev=chrtpm",
            "-device", "tpm-tis-device,tpmdev=tpm0",
        ]
    return arguments


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def tpm_state(base: Path) -> tuple[Path, str]:
    """An imported UTM TPM is one linear file; a new one is a directory."""
    linear = base / "tpmdata"
    if linear.is_file():
        return linear, f"backend-uri=file://{linear}"
    return base / "tpm", f"dir={base / 'tpm'}"


def start_swtpm(
    configuration: Configuration, manifest: Manifest, runtime: Path, disposable: bool
) -> subprocess.Popen[bytes]:
    binary = shutil.which(configuration.swtpm)
    if binary is None:
        raise ProviderError(
            "tpm_unavailable", "The VM requires a TPM but swtpm is not installed"
        )
    source, _ = tpm_state(manifest.directory)
    if disposable:
        if source.is_file():
            clone_file(source, runtime / source.name)
        elif source.is_dir():
            shutil.copytree(source, runtime / source.name)
    state_path, state_option = tpm_state(runtime if disposable else manifest.directory)
    if not state_path.is_file():
        private_directory(state_path)
    control = runtime / "swtpm.sock"
    with (runtime / "swtpm.log").open("wb") as log:
        process = subprocess.Popen(
            [binary, "socket", "--tpmstate", state_option,
             "--ctrl", f"type=unixio,path={control}", "--tpm2", "--terminate"],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
        )
    deadline = time.monotonic() + 10
    while not control.exists():
        if process.poll() is not None or time.monotonic() >= deadline:
            process.kill()
            process.wait()
            raise ProviderError("tpm_unavailable", "swtpm did not start")
        time.sleep(0.02)
    return process


def write_run_records(
    lock: int, runtime: Path, state: dict[str, Any]
) -> None:
    write_private(runtime / "state.json", json.dumps(state, sort_keys=True) + "\n")
    write_private(runtime / "pid", f"{state['pid']}\n")
    write_lock_record(lock, runtime, state["pid"])


def write_lock_record(lock: int, runtime: Path, pid: int) -> None:
    record = json.dumps({"pid": pid, "runtime": str(runtime)}).encode()
    os.ftruncate(lock, 0)
    os.pwrite(lock, record + b"\n", 0)


def launch(
    configuration: Configuration,
    manifest: Manifest,
    runtime: Path,
    locks: Sequence[int],
    *,
    disposable: bool,
    ssh_port: int,
) -> None:
    disk, efi_vars = manifest.disk, manifest.efi_vars
    if disposable:
        disk = runtime / "disposable.qcow2"
        create_overlay(configuration, manifest.disk, disk)
        efi_vars = runtime / "efi_vars.fd"
        clone_file(manifest.efi_vars, efi_vars)
    swtpm = (
        start_swtpm(configuration, manifest, runtime, disposable)
        if manifest.tpm else None
    )
    state = {
        "schema": STATE_SCHEMA,
        "uuid": manifest.uuid,
        "pid": 0,
        "swtpm_pid": swtpm.pid if swtpm else None,
        "ssh_port": ssh_port,
        "disposable": disposable,
        "started_at": time.time(),
    }
    process = None
    try:
        with (runtime / "qemu.log").open("wb") as log:
            process = subprocess.Popen(
                qemu_arguments(
                    configuration, manifest, runtime,
                    disk=disk, efi_vars=efi_vars, ssh_port=ssh_port,
                ),
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True, pass_fds=tuple(locks), cwd="/",
            )
        state["pid"] = process.pid
        write_run_records(locks[0], runtime, state)
        deadline = time.monotonic() + 30
        while True:
            if process.poll() is not None:
                raise launch_failure(runtime)
            try:
                with Qmp(runtime) as qmp:
                    verify_monitor(qmp, manifest)
                return
            except ProviderError as error:
                if (error.code != "monitor_unavailable"
                        or time.monotonic() >= deadline):
                    raise
                time.sleep(0.05)
    except BaseException:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        if swtpm is not None and swtpm.poll() is None:
            swtpm.kill()
            swtpm.wait()
        raise


def launch_failure(runtime: Path) -> ProviderError:
    log = (runtime / "qemu.log").read_text(encoding="utf-8", errors="replace")
    debug(log[-4000:])
    if "Could not set up host forwarding rule" in log:
        return ProviderError("ssh_port_unavailable", "The SSH forwarding port is in use")
    if "hvf" in log.lower() or "HV_" in log:
        return ProviderError(
            "hardware_acceleration_required", "QEMU could not start with HVF"
        )
    return ProviderError("launch_failed", f"QEMU did not start; see {runtime / 'qemu.log'}")


def acquire_run_locks(manifest: Manifest) -> list[int] | None:
    """Take this VM's lock, then share the lock of every VM it is built on."""
    own = try_lock(manifest.directory / LOCK_NAME, fcntl.LOCK_EX)
    if own is None:
        return None
    locks = [own]
    try:
        owner = backing_owner(manifest)
        while owner is not None:
            shared = try_lock(owner.directory / LOCK_NAME, fcntl.LOCK_SH)
            if shared is None:
                raise ProviderError(
                    "base_in_use", "The VM owning this overlay's base is running"
                )
            locks.append(shared)
            owner = backing_owner(owner)
        return locks
    except BaseException:
        close_all(locks)
        raise


def close_all(descriptors: Sequence[int]) -> None:
    for descriptor in descriptors:
        os.close(descriptor)


def start_vm(
    configuration: Configuration, manifest: Manifest, *, disposable: bool = False
) -> None:
    deadline = time.monotonic() + 15
    while True:
        state = vm_state(configuration, manifest)
        if state == "started":
            if disposable:
                raise ProviderError(
                    "lifecycle_state_invalid", "A disposable start requires a stopped VM"
                )
            return
        if state == "suspended":
            raise ProviderError(
                "lifecycle_state_invalid", "The VM is not in a startable state"
            )
        if state == "stopped":
            locks = acquire_run_locks(manifest)
            if locks is not None:
                break
        if time.monotonic() >= deadline:
            raise ProviderError(
                "lifecycle_state_invalid",
                "The VM is in an unknown state or a derived overlay is running",
            )
        time.sleep(0.2)
    try:
        host, exit_code = host_doctor(configuration)
        if exit_code != 0:
            raise ProviderError("host_not_ready", "The HVF controller host is not ready: "
                                + ", ".join(host["failures"]))
        validate_storage(configuration, manifest)
        runtime = default_runtime_directory(configuration, manifest)
        for stale in finished_runtimes(configuration, manifest):
            clean_runtime(stale)
        prepare_runtime(runtime)
        # The lock is held now, so replace whatever an earlier run recorded.
        write_lock_record(locks[0], runtime, 0)
        attempts = 1 if configuration.ssh_port else 5
        for attempt in range(attempts):
            clean_runtime(runtime)
            try:
                launch(
                    configuration, manifest, runtime, locks, disposable=disposable,
                    ssh_port=configuration.ssh_port or free_port(),
                )
                return
            except BaseException as error:
                clean_runtime(runtime)
                if not (isinstance(error, ProviderError)
                        and error.code == "ssh_port_unavailable"
                        and attempt + 1 < attempts):
                    raise
    finally:
        close_all(locks)


def shutdown_vm(configuration: Configuration, manifest: Manifest) -> None:
    state = vm_state(configuration, manifest)
    if state == "stopped":
        return
    if state != "started":
        raise ProviderError(
            "lifecycle_state_invalid", "The VM is not in a stoppable state"
        )
    runtime = runtime_directory(configuration, manifest)

    def power_button() -> None:
        try:
            with Qmp(runtime) as qmp:
                qmp.execute("system_powerdown")
        except ProviderError:
            if is_running(manifest):
                raise

    # A desktop session may answer the ACPI button with a dialog, so ask the
    # guest agent first and press the button only if that has no effect.
    asked_agent = request_agent_shutdown(runtime, "powerdown")
    if not asked_agent:
        power_button()
    first = configuration.shutdown_timeout / 2
    if not wait_until_exited(manifest, first):
        if asked_agent:
            power_button()
        if not wait_until_exited(manifest, configuration.shutdown_timeout - first):
            raise ProviderError(
                "lifecycle_timeout", "The VM did not power off within the timeout"
            )
    clean_stale_runtime(configuration, manifest, runtime)


def force_stop_vm(configuration: Configuration, manifest: Manifest) -> None:
    if not is_running(manifest):
        clean_stale_runtime(configuration, manifest)
        return
    runtime = runtime_directory(configuration, manifest)
    try:
        with Qmp(runtime, timeout=3) as qmp:
            qmp.execute("quit")
    except ProviderError:
        pass  # Closing the socket and refusing look alike; the lock decides.
    if not wait_until_exited(manifest, 5):
        try:
            record = json.loads((manifest.directory / LOCK_NAME).read_text())
            pid = int(record["pid"])
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise ProviderError(
                "runtime_unavailable", "The running QEMU process is unidentified"
            ) from error
        for number in (signal.SIGTERM, signal.SIGKILL):
            if process_matches(pid, str(runtime / "qmp.sock")):
                try:
                    os.kill(pid, number)
                except ProcessLookupError:
                    pass
            if wait_until_exited(manifest, 5):
                break
        else:
            raise ProviderError("lifecycle_timeout", "The QEMU process did not exit")
    clean_stale_runtime(configuration, manifest, runtime)


# --- guest agent -----------------------------------------------------------


class GuestAgent:
    """A synchronized guest-agent connection held for one logical operation."""

    def __init__(self, stream: JsonSocket):
        self.stream = stream

    def synchronize(self, timeout: float) -> None:
        # The leading 0xFF makes the agent drop any half-written request; the
        # 0xFF it answers with lets us drop any stale reply.
        identifier = int.from_bytes(os.urandom(4), "big")
        deadline = time.monotonic() + timeout
        self.stream.buffer = b""
        self.stream.send(b"\xff" + json.dumps({
            "execute": "guest-sync-delimited", "arguments": {"id": identifier},
        }).encode() + b"\n")
        while True:
            self.stream.read_until(b"\xff", deadline)
            try:
                value = json.loads(self.stream.read_until(b"\n", deadline))
            except ValueError:
                continue
            if isinstance(value, dict) and value.get("return") == identifier:
                return

    def command(self, name: str, *, timeout: float = 30, **arguments: Any) -> Any:
        payload: dict[str, Any] = {"execute": name}
        if arguments:
            payload["arguments"] = {
                key.replace("_", "-"): value for key, value in arguments.items()
            }
        try:
            self.stream.send(json.dumps(payload).encode() + b"\n")
            value = json.loads(
                self.stream.read_until(b"\n", time.monotonic() + timeout)
            )
        except TimeoutError as error:
            raise ProviderError(
                "guest_agent_timeout", "The guest agent did not answer in time"
            ) from error
        except OSError as error:
            raise ProviderError(
                "guest_agent_unavailable", "The guest agent connection was lost"
            ) from error
        except ValueError as error:
            raise ProviderError(
                "guest_agent_invalid", "The guest agent returned invalid JSON"
            ) from error
        if isinstance(value, dict) and "return" in value:
            return value["return"]
        if isinstance(value, dict) and "error" in value:
            debug(json.dumps(value["error"]))
            raise ProviderError(
                "guest_agent_refused", "The guest agent refused the operation"
            )
        raise ProviderError(
            "guest_agent_invalid", "The guest agent response was incomplete"
        )


@contextmanager
def guest_agent(runtime: Path, timeout: float = 5) -> Iterator[GuestAgent]:
    """Serialize callers: the agent channel carries one conversation."""
    deadline = time.monotonic() + timeout
    lock = None
    stream = None
    try:
        try:
            while (lock := try_lock(runtime / "qga.lock", fcntl.LOCK_EX)) is None:
                if time.monotonic() >= deadline:
                    raise ProviderError(
                        "guest_agent_busy", "The guest agent is serving another caller"
                    )
                time.sleep(0.05)
            stream = JsonSocket(runtime / "qga.sock", timeout)
            agent = GuestAgent(stream)
            agent.synchronize(timeout)
        except OSError as error:
            raise ProviderError(
                "guest_agent_unavailable", "The QEMU guest agent is unavailable"
            ) from error
        yield agent
    finally:
        if stream is not None:
            stream.close()
        if lock is not None:
            os.close(lock)


def agent_ready(configuration: Configuration, manifest: Manifest) -> bool:
    try:
        with guest_agent(require_started(configuration, manifest)) as agent:
            agent.command("guest-ping", timeout=5)
        return True
    except ProviderError:
        return False


def wait_for_agent(configuration: Configuration, manifest: Manifest) -> Path:
    runtime = require_started(configuration, manifest)
    deadline = time.monotonic() + configuration.boot_timeout
    while True:
        try:
            with guest_agent(runtime) as agent:
                agent.command("guest-ping", timeout=5)
            return runtime
        except ProviderError as error:
            if not is_running(manifest):
                raise ProviderError(
                    "target_not_running", "The VM stopped before its guest agent was ready"
                ) from error
            if time.monotonic() >= deadline:
                raise ProviderError(
                    "guest_agent_unavailable", "The QEMU guest agent is unavailable"
                ) from error
            time.sleep(0.5)


def request_agent_shutdown(runtime: Path, mode: str) -> bool:
    """Success has no reply; only a prompt error means the request failed."""
    try:
        with guest_agent(runtime) as agent:
            agent.command("guest-shutdown", mode=mode, timeout=2)
    except ProviderError as error:
        return error.code == "guest_agent_timeout" or (
            error.code == "guest_agent_unavailable"
            and isinstance(error.__cause__, ConnectionError)
            and "closed" in str(error.__cause__)
        )
    return True


def guest_exec(
    configuration: Configuration, manifest: Manifest, arguments: Sequence[str]
) -> tuple[int, bytes, bytes]:
    if not arguments:
        raise ProviderError("arguments_invalid", "A guest executable is required")
    runtime = wait_for_agent(configuration, manifest)
    deadline = time.monotonic() + configuration.exec_timeout

    def finished(agent: GuestAgent) -> tuple[int, bytes, bytes] | None:
        status = agent.command("guest-exec-status", pid=pid)
        if not isinstance(status, dict) or status.get("exited") is not True:
            return None
        code = (
            int(status["exitcode"]) if "exitcode" in status
            else 128 + min(127, int(status.get("signal", 1)))
        )
        return (
            max(0, min(255, code)),
            base64.b64decode(status.get("out-data", ""), validate=True),
            base64.b64decode(status.get("err-data", ""), validate=True),
        )

    # Reconnecting can cost the guest side a second, so poll a short command
    # on its own connection and release the channel between later polls.
    with guest_agent(runtime, timeout=30) as agent:
        started = agent.command("guest-exec", path=arguments[0],
                                arg=list(arguments[1:]), capture_output=True)
        pid = started.get("pid") if isinstance(started, dict) else None
        if type(pid) is not int:
            raise ProviderError(
                "guest_agent_invalid", "The guest command did not return a process ID"
            )
        interval = 0.01
        attached = min(deadline, time.monotonic() + 2)
        while time.monotonic() < attached:
            if (result := finished(agent)) is not None:
                return result
            time.sleep(interval)
            interval = min(0.1, interval * 2)
    while time.monotonic() < deadline:
        time.sleep(0.5)
        with guest_agent(runtime, timeout=30) as agent:
            if (result := finished(agent)) is not None:
                return result
    raise ProviderError(
        "guest_exec_timeout", "The guest command did not complete in time"
    )


@contextmanager
def guest_file(agent: GuestAgent, path: str, mode: str) -> Iterator[int]:
    handle = agent.command("guest-file-open", path=path, mode=mode)
    if type(handle) is not int:
        raise ProviderError(
            "guest_agent_invalid", "The guest file operation returned no handle"
        )
    try:
        yield handle
    finally:
        agent.command("guest-file-close", handle=handle)


def guest_push(
    configuration: Configuration, manifest: Manifest, local: str, remote: str
) -> None:
    source = Path(local)
    if not source.is_file():
        raise ProviderError("source_unreadable", "The local source is unreadable")
    runtime = wait_for_agent(configuration, manifest)
    with guest_agent(runtime, timeout=30) as agent, source.open("rb") as stream, \
            guest_file(agent, remote, "wb") as handle:
        while chunk := stream.read(FILE_CHUNK):
            encoded = base64.b64encode(chunk).decode("ascii")
            # The agent spells this argument buf-b64.
            result = agent.command("guest-file-write", handle=handle, buf_b64=encoded)
            if not isinstance(result, dict) or result.get("count") != len(chunk):
                raise ProviderError(
                    "guest_file_incomplete", "The guest file write was incomplete"
                )


def guest_pull(
    configuration: Configuration, manifest: Manifest, remote: str, local: str | None
) -> None:
    runtime = wait_for_agent(configuration, manifest)
    with guest_agent(runtime, timeout=30) as agent, \
            guest_file(agent, remote, "rb") as handle:
        output = Path(local).open("wb") if local else sys.stdout.buffer
        try:
            while True:
                result = agent.command("guest-file-read", handle=handle, count=FILE_CHUNK)
                if not isinstance(result, dict):
                    raise ProviderError(
                        "guest_agent_invalid", "The guest file read was invalid"
                    )
                output.write(base64.b64decode(result.get("buf-b64", ""), validate=True))
                if result.get("eof") is True:
                    break
            output.flush()
        finally:
            if local:
                output.close()


def linux_boot_id(configuration: Configuration, manifest: Manifest) -> str:
    code, output, _ = guest_exec(
        configuration, manifest,
        ["/usr/bin/cat", "/proc/sys/kernel/random/boot_id"],
    )
    if code != 0 or not output.strip():
        raise ProviderError(
            "guest_agent_unavailable", "The Linux boot identity is unavailable"
        )
    return output.decode("ascii", errors="replace").strip()


def reboot_linux(configuration: Configuration, manifest: Manifest) -> None:
    if manifest.os != "linux":
        raise ProviderError("operation_unsupported", "The VM is not a Linux guest")
    runtime = require_started(configuration, manifest)
    before = linux_boot_id(configuration, manifest)
    if not request_agent_shutdown(runtime, "reboot"):
        raise ProviderError("reboot_refused", "The guest agent refused the reboot")
    deadline = time.monotonic() + configuration.boot_timeout
    while time.monotonic() < deadline:
        time.sleep(1)
        try:
            if agent_ready(configuration, manifest) and linux_boot_id(
                configuration, manifest
            ) != before:
                return
        except ProviderError:
            pass
    raise ProviderError(
        "reboot_timeout", "The guest did not complete a changed-boot reboot"
    )


# --- network ---------------------------------------------------------------


def live_ssh_port(configuration: Configuration, manifest: Manifest) -> int:
    port = read_state(require_started(configuration, manifest)).get("ssh_port")
    if type(port) is not int or not 0 < port < 65536:
        raise ProviderError("runtime_unavailable", "The SSH forwarding port is unavailable")
    return port


def ssh_banner(port: int, timeout: float) -> bool:
    """User networking accepts every forwarded connection, so read the banner."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as stream:
            stream.settimeout(timeout)
            return stream.recv(4).startswith(b"SSH")
    except OSError:
        return False


def ssh_ready(configuration: Configuration, manifest: Manifest, wait: bool) -> bool:
    port = live_ssh_port(configuration, manifest)
    deadline = time.monotonic() + (configuration.boot_timeout if wait else 0)
    while not ssh_banner(port, 3):
        if time.monotonic() >= deadline or not is_running(manifest):
            return False
        time.sleep(0.5)
    return True


# --- outer recovery --------------------------------------------------------


def ppm_to_png(data: bytes) -> bytes:
    header = re.match(
        rb"P6(?:\s+#[^\n]*)*\s+(\d{1,5})(?:\s+#[^\n]*)*\s+(\d{1,5})(?:\s+#[^\n]*)*\s+255\s",
        data,
    )
    if header is None:
        raise ProviderError("capture_invalid", "The recovery capture is not a valid PPM")
    width, height = int(header[1]), int(header[2])
    pixels = memoryview(data)[header.end():]
    if not width or not height or len(pixels) != width * height * 3:
        raise ProviderError("capture_invalid", "The recovery capture is incomplete")
    stride = width * 3
    rows = b"".join(
        b"\0" + pixels[row * stride:(row + 1) * stride] for row in range(height)
    )

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (len(body).to_bytes(4, "big") + kind + body
                + zlib.crc32(kind + body).to_bytes(4, "big"))

    size = width.to_bytes(4, "big") + height.to_bytes(4, "big")
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", size + b"\x08\x02\0\0\0")
            + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def recovery_screenshot(
    configuration: Configuration, manifest: Manifest, output_value: str
) -> str:
    runtime = require_started(configuration, manifest)
    output = Path(output_value).expanduser()
    output = output.parent.resolve() / output.name
    if output.is_symlink() or (output.exists() and not output.is_file()):
        raise ProviderError(
            "capture_destination_invalid", "The capture destination is invalid"
        )
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    dump = runtime / "screendump.ppm"
    try:
        with Qmp(runtime, timeout=30) as qmp:
            verify_monitor(qmp, manifest)
            qmp.execute("screendump", filename=str(dump), format="ppm")
        image = ppm_to_png(dump.read_bytes())
    except OSError as error:
        raise ProviderError(
            "capture_unavailable", "The recovery capture was not written"
        ) from error
    finally:
        dump.unlink(missing_ok=True)
    # mkstemp creates the file with mode 0600.
    descriptor, temporary = tempfile.mkstemp(prefix=".qemu-capture.", dir=output.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(image)
        os.replace(temporary, output)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return str(output)


def send_input(
    configuration: Configuration,
    manifest: Manifest,
    batches: Sequence[list[dict[str, Any]]],
) -> None:
    runtime = require_started(configuration, manifest)
    with Qmp(runtime) as qmp:
        verify_monitor(qmp, manifest)
        for batch in batches:
            if qmp.execute("input-send-event", events=batch) != {}:
                raise ProviderError(
                    "input_refused", "The recovery input provider refused the batch"
                )
            time.sleep(0.03)


# --- storage and import ----------------------------------------------------


def clone_file(source: Path, destination: Path) -> None:
    """Copy a file, using an APFS clone when the filesystem offers one."""
    if platform.system() == "Darwin" and subprocess.run(
        ["/bin/cp", "-c", str(source), str(destination)],
        capture_output=True, check=False,
    ).returncode == 0:
        pass
    else:
        shutil.copyfile(source, destination)
    destination.chmod(0o600)


def create_overlay(configuration: Configuration, base: Path, overlay: Path) -> None:
    run([
        qemu_img_binary(configuration), "create", "-q", "-f", "qcow2", "-F", "qcow2",
        "-b", str(base), str(overlay),
    ])
    overlay.chmod(0o600)


def write_manifest(directory: Path, value: dict[str, Any]) -> None:
    parse_manifest(directory, value)
    write_private(directory / "vm.json", json.dumps(value, indent=2) + "\n")


def populate(destination: Path, build: Callable[[], None]) -> None:
    """Build a new VM directory, leaving nothing behind on failure."""
    if destination.exists() and any(destination.iterdir()):
        raise ProviderError("destination_exists", "The destination directory is not empty")
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination.chmod(0o700)
    try:
        build()
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def require_standalone_disk(configuration: Configuration, disk: Path) -> None:
    """A copy or overlay is only as complete and stable as its source image."""
    try:
        info = json.loads(run([
            qemu_img_binary(configuration), "info", "--output=json", str(disk),
        ]))
        image_format = info.get("format")
        detail = info.get("format-specific", {}).get("data", {})
        external = info.get("backing-filename") or detail.get("data-file")
    except (ValueError, AttributeError) as error:
        raise ProviderError(
            "source_invalid", "The UTM system disk could not be inspected"
        ) from error
    if image_format != "qcow2":
        raise ProviderError("source_unsupported", "The UTM system disk must be QCOW2")
    if external:
        raise ProviderError(
            "source_unsupported",
            "The UTM system disk depends on another backing or data file",
        )


def import_utm(
    configuration: Configuration, source: Path, destination: Path, mode: str,
    operating_system: str | None,
) -> dict[str, Any]:
    source = source.expanduser().resolve()
    destination = destination.expanduser().resolve()
    try:
        with (source / "config.plist").open("rb") as stream:
            config = plistlib.load(stream)
        information, system = config["Information"], config["System"]
        options = config["QEMU"]
        drives = config["Drive"]
        networks = config.get("Network", [])
        backend, architecture = config.get("Backend"), system["Architecture"]
        uefi, tpm = options["UEFIBoot"], options.get("TPMDevice", False)
        name, identifier = information["Name"], information["UUID"]
        icon = str(information.get("Icon", ""))
        memory, cpus = system["MemorySize"], system.get("CPUCount", 0)
    except (OSError, plistlib.InvalidFileException, KeyError, TypeError,
            AttributeError) as error:
        raise ProviderError(
            "source_invalid", "The source is not a readable UTM QEMU bundle"
        ) from error
    if backend != "QEMU" or architecture != "aarch64" or uefi is not True:
        raise ProviderError(
            "source_unsupported", "Only AArch64 UEFI QEMU bundles can be imported"
        )

    def data_file(drive: dict[str, Any]) -> Path:
        image = drive.get("ImageName")
        if not isinstance(image, str) or not image or image != Path(image).name:
            raise ProviderError("source_invalid", "A UTM drive image name is invalid")
        path = source / "Data" / image
        if path.is_symlink() or not path.is_file():
            raise ProviderError("source_invalid", "A UTM drive image is unavailable")
        return path

    disks = [drive for drive in drives if drive.get("ImageType") == "Disk"
             and drive.get("ReadOnly") is not True]
    if len(disks) != 1 or disks[0].get("Interface") not in UTM_DISK_INTERFACES:
        raise ProviderError(
            "source_unsupported", "One writable VirtIO or NVMe system disk is required"
        )
    for name_in_bundle in ("Data", "Data/efi_vars.fd", "Data/tpmdata"):
        if (source / name_in_bundle).is_symlink():
            raise ProviderError("source_invalid", "The UTM bundle data contains a link")
    disk = data_file(disks[0])
    interface = UTM_DISK_INTERFACES[disks[0]["Interface"]]
    # An ejected drive has no image; it carries nothing to import.
    isos = [data_file(drive) for drive in drives
            if drive is not disks[0] and drive.get("ImageName")]
    if operating_system is None:
        operating_system = (
            "windows" if "windows" in icon.lower() or interface == "nvme" else "linux"
        )
    manifest: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "uuid": identifier,
        "name": name,
        "os": operating_system,
        "arch": "aarch64",
        # UTM stores 0 for "all performance cores".
        "cpus": cpus or 4,
        "memory_mb": memory,
        "disk": "disk.qcow2",
        "disk_interface": interface,
        "disk_serial": str(disks[0].get("Identifier", ""))[:20],
        "efi_vars": "efi_vars.fd",
        "tpm": bool(tpm),
    }
    if networks and networks[0].get("MacAddress"):
        manifest["mac_address"] = networks[0]["MacAddress"]

    require_standalone_disk(configuration, disk)

    def build() -> None:
        clone_file(source / "Data/efi_vars.fd", destination / "efi_vars.fd")
        if mode == "overlay":
            create_overlay(configuration, disk, destination / "disk.qcow2")
            manifest["backing"] = backing_record(disk)
        else:
            clone_file(disk, destination / "disk.qcow2")
        for index, iso in enumerate(isos):
            clone_file(iso, destination / f"extra{index}.iso")
            manifest.setdefault("extra_drives", []).append(f"extra{index}.iso")
        if tpm and (source / "Data/tpmdata").is_file():
            clone_file(source / "Data/tpmdata", destination / "tpmdata")
        write_manifest(destination, manifest)
        validate_storage(configuration, load_manifest(destination))

    try:
        populate(destination, build)
    except OSError as error:
        raise ProviderError("import_failed", "The UTM bundle could not be copied") from error
    return manifest


# --- workspaces ------------------------------------------------------------


def derive_workspace(
    configuration: Configuration, source: Manifest, name: str, destination: Path
) -> dict[str, Any]:
    """Create an overlay VM with a new identity from a stopped VM."""
    if not SAFE_NAME.fullmatch(name):
        raise ProviderError("arguments_invalid", "The workspace name is invalid")
    clean_stale_runtime(configuration, source)
    lock = try_lock(source.directory / LOCK_NAME, fcntl.LOCK_SH)
    if lock is None:
        raise ProviderError("source_not_stopped", "The source VM is not stopped")
    try:
        validate_storage(configuration, source)
        value = json.loads((source.directory / "vm.json").read_text(encoding="utf-8"))
        identifier = str(uuid.uuid4())
        value.update({
            "uuid": identifier, "name": name, "disk": "disk.qcow2",
            "efi_vars": "efi_vars.fd", "derived_from": source.uuid,
            "extra_drives": [str(drive) for drive in source.extra_drives],
        })

        def build() -> None:
            create_overlay(configuration, source.disk, destination / "disk.qcow2")
            value["backing"] = backing_record(source.disk)
            clone_file(source.efi_vars, destination / "efi_vars.fd")
            state, _ = tpm_state(source.directory)
            if source.tpm and state.is_file():
                clone_file(state, destination / state.name)
            elif source.tpm and state.is_dir():
                shutil.copytree(state, destination / state.name)
            write_manifest(destination, value)

        populate(destination, build)
        return {"uuid": identifier, "name": name}
    finally:
        os.close(lock)


def release_workspace(
    configuration: Configuration, manifest: Manifest, source_uuid: str
) -> None:
    """Delete one stopped derived VM, and only files this provider creates."""
    if not manifest.derived_from or require_uuid(manifest.derived_from) != require_uuid(
        source_uuid
    ) or require_uuid(manifest.uuid) == require_uuid(source_uuid):
        raise ProviderError(
            "protected_workspace", "The VM was not derived from the named source"
        )
    if manifest.disk != manifest.directory / "disk.qcow2" or manifest.backing is None:
        raise ProviderError("protected_workspace", "The VM is not an owned overlay")
    lock = try_lock(manifest.directory / LOCK_NAME, fcntl.LOCK_EX)
    if lock is None:
        raise ProviderError("lifecycle_state_invalid", "The VM is not stopped")
    try:
        for runtime in finished_runtimes(configuration, manifest):
            clean_runtime(runtime)
            shutil.rmtree(runtime, ignore_errors=True)
        shutil.rmtree(manifest.directory / "tpm", ignore_errors=True)
        for name in ("disk.qcow2", "efi_vars.fd", "tpmdata", "vm.json", LOCK_NAME):
            (manifest.directory / name).unlink(missing_ok=True)
        manifest.directory.rmdir()
    except OSError as error:
        raise ProviderError(
            "workspace_cleanup_failed", "The derived VM directory could not be removed"
        ) from error
    finally:
        os.close(lock)


# --- host doctor -----------------------------------------------------------


def host_doctor(configuration: Configuration) -> tuple[dict[str, Any], int]:
    checks: list[dict[str, str]] = []
    failures: list[str] = []

    def check(identifier: str, passed: bool, good: str, bad: str, failure: str,
              *, optional: bool = False) -> bool:
        checks.append({
            "id": identifier,
            "status": "pass" if passed else "warn" if optional else "fail",
            "summary": good if passed else bad,
        })
        if not passed and not optional:
            failures.append(failure)
        return passed

    def available(probe: Callable[[], object]) -> bool:
        try:
            return bool(probe())
        except (ProviderError, OSError):
            return False

    check("controller", platform.system() == "Darwin"
          and platform.machine().lower() in {"arm64", "aarch64"},
          "The controller is Apple silicon macOS",
          "The controller is not Apple silicon macOS",
          "controller-not-apple-silicon-macos")
    qemu = available(lambda: qemu_binary(configuration))
    check("qemu", qemu, "qemu-system-aarch64 is available",
          "qemu-system-aarch64 is unavailable", "aarch64-qemu-unavailable")
    acceleration = check(
        "hardware_acceleration",
        qemu and available(lambda: "hvf" in run(
            [qemu_binary(configuration), "-accel", "help"]).split()),
        "Native AArch64 HVF acceleration is available",
        "Native AArch64 HVF acceleration is unavailable",
        "hvf-accelerator-unavailable")
    check("disk_tools", available(lambda: qemu_img_binary(configuration)),
          "qemu-img is available", "qemu-img is unavailable", "qemu-img-unavailable")
    firmware = check(
        "firmware", available(lambda: firmware_path(configuration)),
        "The AArch64 UEFI firmware is available",
        "The AArch64 UEFI firmware is unavailable", "aarch64-uefi-unavailable")
    tpm_required = False
    free_bytes = None
    if configuration.vm_dir:
        try:
            directory = configured_directory(configuration)
            free_bytes = shutil.disk_usage(directory).free
            tpm_required = load_manifest(directory).tpm
        except (ProviderError, OSError):
            pass  # `inspect` reports an unusable VM; this is about the host.
    swtpm = check(
        "tpm", shutil.which(configuration.swtpm) is not None,
        "swtpm is available for TPM 2.0 guests",
        "swtpm is not installed; TPM 2.0 guests cannot start",
        "swtpm-unavailable", optional=not tpm_required)
    if configuration.minimum_free_bytes:
        check("storage", free_bytes is not None
              and free_bytes >= configuration.minimum_free_bytes,
              "The VM storage reserve is available",
              "The VM storage reserve is unavailable", "storage-below-reserve")
    return {
        "schema": HOST_SCHEMA,
        "ready": not failures,
        "architecture": "aarch64",
        "acceleration": {"required": "hvf", "available": acceleration},
        "firmware": {"uefi": firmware},
        "tpm2": swtpm,
        "network": {"mode": "user", "privileged": False},
        "storage": {"freeBytes": free_bytes},
        "checks": checks,
        "failures": failures,
    }, 0 if not failures else 1


# --- command line ----------------------------------------------------------


def parse_arguments(arguments: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("host-doctor", "resolve-uuid", "status", "shutdown",
                 "force-stop", "agent-ready", "reboot-linux", "ssh-port",
                 "recovery-ready"):
        commands.add_parser(name)
    commands.add_parser("inspect").add_argument(
        "--identity-only", action="store_true",
        help="check the pinned manifest, UUID and name but not the storage",
    )
    commands.add_parser("start").add_argument("--disposable", action="store_true")
    commands.add_parser("ip").add_argument("--start", action="store_true")
    commands.add_parser("ssh-ready").add_argument("--wait", action="store_true")
    commands.add_parser("exec").add_argument("arguments", nargs=argparse.REMAINDER)
    push = commands.add_parser("push")
    push.add_argument("local")
    push.add_argument("remote")
    pull = commands.add_parser("pull")
    pull.add_argument("remote")
    pull.add_argument("local", nargs="?")
    commands.add_parser("screenshot").add_argument("output")
    commands.add_parser("input-text").add_argument("text")
    commands.add_parser("input-key").add_argument("name")
    for name, coordinates in (("input-click", ("x", "y")),
                              ("input-drag", ("x1", "y1", "x2", "y2"))):
        pointer = commands.add_parser(name)
        for coordinate in ("width", "height", *coordinates):
            pointer.add_argument(coordinate, type=int)
        pointer.add_argument("button", choices=["left", "right", "middle"])
    importer = commands.add_parser("import-utm")
    importer.add_argument("source", type=Path)
    importer.add_argument("destination", type=Path)
    importer.add_argument("--mode", choices=["copy", "overlay"], default="copy")
    importer.add_argument(
        "--os", choices=["linux", "windows"],
        help="default: windows for a Windows icon or NVMe disk, else linux",
    )
    derive = commands.add_parser("workspace-derive")
    derive.add_argument("--name", required=True)
    derive.add_argument("--destination", type=Path, required=True)
    commands.add_parser("workspace-release").add_argument("--source-uuid", required=True)
    return parser.parse_args(arguments)


def print_json(value: Any) -> None:
    print(json.dumps(value, separators=(",", ":"), sort_keys=True))


def dispatch(arguments: argparse.Namespace) -> int:
    command = arguments.command
    configuration = Configuration.from_environment()
    if command == "host-doctor":
        value, exit_code = host_doctor(configuration)
        print_json(value)
        return exit_code
    if fcntl is None:
        raise ProviderError("controller_unsupported", "This provider requires macOS")
    if command == "import-utm":
        print_json(import_utm(configuration, arguments.source, arguments.destination,
                              arguments.mode, arguments.os))
        return 0
    manifest = selected_manifest(configuration, require_pin=command != "resolve-uuid")
    if command == "resolve-uuid":
        print(manifest.uuid)
    elif command == "inspect":
        print_json(identity_value(manifest) if arguments.identity_only
                   else inspect_value(configuration, manifest))
    elif command == "status":
        print(vm_state(configuration, manifest))
    elif command == "start":
        start_vm(configuration, manifest, disposable=arguments.disposable)
    elif command == "shutdown":
        shutdown_vm(configuration, manifest)
        print("stopped")
    elif command == "force-stop":
        force_stop_vm(configuration, manifest)
        print("stopped")
    elif command == "agent-ready":
        return 0 if agent_ready(configuration, manifest) else 1
    elif command == "reboot-linux":
        reboot_linux(configuration, manifest)
        print("127.0.0.1")
    elif command == "ip":
        if arguments.start:
            start_vm(configuration, manifest)
        require_started(configuration, manifest)
        print("127.0.0.1")
    elif command == "ssh-port":
        print(live_ssh_port(configuration, manifest))
    elif command == "ssh-ready":
        return 0 if ssh_ready(configuration, manifest, arguments.wait) else 1
    elif command == "recovery-ready":
        return 0 if vm_state(configuration, manifest) == "started" else 1
    elif command == "exec":
        words = arguments.arguments
        if words and words[0] == "--":
            words = words[1:]
        start_vm(configuration, manifest)
        code, output, errors = guest_exec(configuration, manifest, words)
        sys.stdout.buffer.write(output)
        sys.stderr.buffer.write(errors)
        return code
    elif command == "push":
        start_vm(configuration, manifest)
        guest_push(configuration, manifest, arguments.local, arguments.remote)
    elif command == "pull":
        guest_pull(configuration, manifest, arguments.remote, arguments.local)
    elif command == "screenshot":
        print(recovery_screenshot(configuration, manifest, arguments.output))
    elif command == "input-text":
        text_input_events(arguments.text)  # Validate it all before typing any.
        send_input(configuration, manifest,
                   [text_input_events(character) for character in arguments.text])
    elif command == "input-key":
        send_input(configuration, manifest, [named_key_events(arguments.name)])
    elif command == "input-click":
        send_input(configuration, manifest, [pointer_events(
            arguments.width, arguments.height, arguments.x, arguments.y,
            arguments.button)])
    elif command == "input-drag":
        send_input(configuration, manifest, [pointer_events(
            arguments.width, arguments.height, arguments.x1, arguments.y1,
            arguments.button, arguments.x2, arguments.y2)])
    elif command == "workspace-derive":
        print_json(derive_workspace(
            configuration, manifest, arguments.name,
            arguments.destination.expanduser().resolve()))
    elif command == "workspace-release":
        release_workspace(configuration, manifest, arguments.source_uuid)
    return 0


def main(arguments: Sequence[str] | None = None) -> int:
    try:
        return dispatch(parse_arguments(arguments))
    except ProviderError as error:
        print(f"{error.code}: {error.message}", file=sys.stderr)
    except (OSError, ValueError) as error:
        debug(repr(error))
        print("provider_invalid: The provider hit an invalid local or guest value",
              file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
