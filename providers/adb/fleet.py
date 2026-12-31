"""Discover devices on configured remote ADB servers without invoking adb."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import time
from typing import Any, Iterable, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

from .client import AdbDevice, parse_devices


@dataclass(frozen=True)
class RemoteHost:
    id: str
    socket: str


def _tcp_address(socket_spec: str) -> tuple[str, int]:
    match = re.fullmatch(r"tcp:(\[[^\]]+\]|[^:]+):([0-9]{1,5})", socket_spec)
    if not match:
        raise ValueError("expected tcp:IPv4:port or tcp:[IPv6]:port")
    host, port_text = match.groups()
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    if host.startswith("["):
        host = str(ipaddress.IPv6Address(host[1:-1]))
    else:
        host = str(ipaddress.IPv4Address(host))
    return host, port


def _read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def load_remote_hosts(*, allow_loopback: bool = False) -> list[RemoteHost]:
    """Read private host configuration, ignoring invalid and local entries."""
    if os.environ.get("MC_ADB_NO_FLEET") == "1":
        return []
    configured = os.environ.get("MC_ADB_HOSTS_FILE")
    if configured:
        path = Path(configured).expanduser()
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        config_dir = Path(xdg).expanduser() if xdg else Path.home() / ".config"
        path = config_dir / "machine-control" / "adb-hosts.json"
    document = _read_object(path)
    entries = document.get("hosts")
    file_hosts = (
        entries
        if type(document.get("schema_version")) is int
        and document["schema_version"] == 1
        and isinstance(entries, list)
        else []
    )

    hostname = socket.gethostname()
    local_names = {
        name.casefold().rstrip(".")
        for name in (hostname, hostname.split(".", 1)[0], os.environ.get("MC_LOCAL_HOST_ID", ""))
        if name
    }
    hosts: list[RemoteHost] = []
    seen_ids: set[str] = set()
    seen_addresses: set[tuple[str, int]] = set()

    def add(host_id: str | None, spec: Any) -> None:
        if not isinstance(spec, str):
            return
        spec = spec.strip()
        try:
            host, port = _tcp_address(spec)
        except ValueError:
            return
        host_id = host if host_id is None else host_id.strip()
        if not host_id or not host_id.isprintable():
            return
        key = host_id.casefold().rstrip(".")
        if key in local_names or host.casefold() in local_names:
            return
        address = ipaddress.ip_address(host)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if address.is_unspecified or (address.is_loopback and not allow_loopback):
            return

        endpoint = (str(address), port)
        if key not in seen_ids and endpoint not in seen_addresses:
            hosts.append(RemoteHost(host_id, spec))
            seen_ids.add(key)
            seen_addresses.add(endpoint)

    for entry in file_hosts:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            add(entry["id"], entry.get("socket"))
    for entry in os.environ.get("MC_ADB_REMOTE_HOSTS", "").split(","):
        host_id, separator, spec = entry.partition("=")
        add(host_id if separator else None, spec if separator else entry)
    return hosts


def _read_exact(connection: socket.socket, size: int, deadline: float) -> bytes:
    result = bytearray()
    while len(result) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("ADB probe deadline expired")
        connection.settimeout(remaining)
        chunk = connection.recv(size - len(result))
        if not chunk:
            raise ConnectionError("ADB server closed an incomplete reply")
        result.extend(chunk)
    return bytes(result)


def _probe(socket_spec: str, request: bytes, timeout: float) -> bytes | None:
    try:
        address = _tcp_address(socket_spec)
        deadline = time.monotonic() + timeout
        with socket.create_connection(address, timeout=timeout) as connection:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            connection.settimeout(remaining)
            connection.sendall(request)
            if _read_exact(connection, 4, deadline) != b"OKAY":
                return None
            length = _read_exact(connection, 4, deadline)
            if not re.fullmatch(rb"[0-9a-fA-F]{4}", length):
                return None
            return _read_exact(connection, int(length, 16), deadline)
    except (OSError, ValueError, OverflowError):
        return None


DEFAULT_PROBE_TIMEOUT = 1.5


def probe_adb_server(
    socket_spec: str, timeout: float = DEFAULT_PROBE_TIMEOUT
) -> list[AdbDevice]:
    payload = _probe(socket_spec, b"000ehost:devices-l", timeout)
    return parse_devices(payload.decode("utf-8", errors="replace")) if payload else []


def probe_adb_version(
    socket_spec: str, timeout: float = DEFAULT_PROBE_TIMEOUT
) -> int | None:
    payload = _probe(socket_spec, b"000chost:version", timeout)
    if payload and re.fullmatch(rb"[0-9a-fA-F]{4}", payload):
        return int(payload, 16)
    return None


def _route_cache_path() -> Path:
    configured = os.environ.get("MC_ADB_ROUTES_FILE")
    if configured:
        return Path(configured).expanduser()
    xdg = os.environ.get("XDG_STATE_HOME")
    state_dir = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return state_dir / "machine-control" / "adb-routes.json"


@contextmanager
def _cache_write_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_name(f".{path.name}.lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(descriptor)


def _update_route(
    path: Path, serial: str, host: RemoteHost | None, previous: Any
) -> None:
    if host is None and previous is None:
        return
    # Cache writes are advisory. A failed write cannot invalidate a live probe.
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _cache_write_lock(path):
            routes = _read_object(path)
            if host is None:
                if serial not in routes or routes[serial] != previous:
                    return
                del routes[serial]
            else:
                routes[serial] = {
                    "host_id": host.id,
                    "socket": host.socket,
                    "updated_at": time.time(),
                }
            descriptor, name = tempfile.mkstemp(dir=path.parent)
            temporary = Path(name)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    os.chmod(temporary, 0o600)
                    json.dump(routes, stream)
                    stream.write("\n")
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
    except OSError:
        pass


def _probe_devices(host: RemoteHost, timeout: float, expected_version: int | None) -> list[AdbDevice]:
    if expected_version is not None:
        deadline = time.monotonic() + timeout
        if probe_adb_version(host.socket, timeout) != expected_version:
            return []
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            return []
    return probe_adb_server(host.socket, timeout)


def list_remote_devices(
    hosts: Iterable[RemoteHost],
    *,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
    expected_version: int | None = None,
) -> list[tuple[RemoteHost, AdbDevice]]:
    hosts = list(hosts)
    if not hosts:
        return []
    with ThreadPoolExecutor() as pool:
        devices_by_host = pool.map(lambda host: _probe_devices(host, timeout, expected_version), hosts)
        return [
            (host, device)
            for host, devices in zip(hosts, devices_by_host)
            for device in devices
        ]


def find_remote_serial(
    serial: str,
    hosts: Iterable[RemoteHost],
    *,
    cache_path: Path | str | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
    expected_version: int | None = None,
) -> tuple[RemoteHost, AdbDevice] | None:
    remaining = list(hosts)
    if not remaining:
        return None
    path = Path(cache_path) if cache_path is not None else _route_cache_path()
    previous = _read_object(path).get(serial)
    matches: list[tuple[RemoteHost, AdbDevice]] = []
    if isinstance(previous, dict):
        cached = RemoteHost(previous.get("host_id"), previous.get("socket"))
        if cached in remaining:
            matches = [
                (cached, device)
                for device in _probe_devices(cached, timeout, expected_version)
                if device.serial == serial
            ]
            authorized = next((item for item in matches if item[1].state == "device"), None)
            if authorized is not None:
                _update_route(path, serial, cached, previous)
                return authorized
            remaining.remove(cached)

    matches.extend(
        (host, device)
        for host, device in list_remote_devices(
            remaining, timeout=timeout, expected_version=expected_version
        )
        if device.serial == serial
    )
    match = next((item for item in matches if item[1].state == "device"), None)
    if match is None and matches:
        match = next((item for item in matches if item[1].state == "unauthorized"), matches[0])
    _update_route(path, serial, match[0] if match else None, previous)
    return match
