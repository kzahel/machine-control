"""Expose a local ADB server on one explicitly selected interface."""

from __future__ import annotations

import argparse
from contextlib import suppress
import ipaddress
import os
import signal
import socket
import socketserver
import subprocess
import sys
from threading import Lock, Thread
from typing import Sequence

from .client import AdbError, find_adb


def tailscale_ipv4() -> ipaddress.IPv4Address:
    for executable in ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        try:
            result = subprocess.run(
                [executable, "ip", "-4"], stdin=subprocess.DEVNULL,
                capture_output=True, text=True, check=True, timeout=3,
            )
            return ipaddress.IPv4Address(result.stdout.strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    raise ValueError("could not determine a Tailscale IPv4 address with tailscale ip -4")


def ensure_adb(port: int) -> None:
    command = [find_adb()]
    if port != 5037:
        command.extend(["-P", str(port)])
    environment = os.environ.copy()
    for name in ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS", "ANDROID_ADB_SERVER_PORT"):
        environment.pop(name, None)
    subprocess.run(
        [*command, "start-server"], env=environment, check=True,
        stdin=subprocess.DEVNULL, timeout=10,
    )


def _shutdown(connection: socket.socket, how: int) -> None:
    with suppress(OSError):
        connection.shutdown(how)


def _forward(source: socket.socket, destination: socket.socket) -> None:
    try:
        while chunk := source.recv(65536):
            destination.sendall(chunk)
    except OSError:
        _shutdown(source, socket.SHUT_RDWR)
        _shutdown(destination, socket.SHUT_RDWR)
    else:
        _shutdown(destination, socket.SHUT_WR)


class _RelayHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        client = self.request
        server = self.server
        try:
            upstream = socket.create_connection(server.upstream, timeout=2)
        except OSError:
            return
        with upstream:
            upstream.settimeout(None)
            pair = (client, upstream)
            with server.connections_lock:
                if server.stopping:
                    return
                server.connections.add(pair)
            try:
                from_upstream = Thread(target=_forward, args=(upstream, client))
                from_upstream.start()
                _forward(client, upstream)
                from_upstream.join()
            finally:
                with server.connections_lock:
                    server.connections.remove(pair)


class _ProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = os.name != "nt"
    timeout = 0.2

    def __init__(
        self, address: ipaddress.IPv4Address | ipaddress.IPv6Address, port: int,
        upstream: tuple[str, int],
    ) -> None:
        self.address_family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
        self.upstream = upstream
        self.stopping = False
        self.connections_lock = Lock()
        self.connections: set[tuple[socket.socket, socket.socket]] = set()
        super().__init__((str(address), port), _RelayHandler)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()

    def stop_connections(self) -> None:
        self.stopping = True
        with self.connections_lock:
            for client, upstream in self.connections:
                for connection in (client, upstream):
                    _shutdown(connection, socket.SHUT_RDWR)
                    if os.name == "nt":
                        with suppress(OSError):
                            connection.close()


def _port(value: str) -> int:
    port = int(value)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 0 and 65535")
    return port


def _check_upstream(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address, port: int,
    upstream_port: int,
    upstream_addresses: set[ipaddress.IPv4Address | ipaddress.IPv6Address],
) -> None:
    if port != upstream_port:
        return
    for upstream_address in upstream_addresses:
        overlaps = address.is_unspecified and upstream_address.version == address.version
        if overlaps or address == upstream_address:
            raise ValueError("proxy listener and ADB upstream must be distinct sockets")


def _normalize_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    bind_group = parser.add_mutually_exclusive_group(required=True)
    bind_group.add_argument("--bind", type=ipaddress.ip_address, metavar="IP")
    bind_group.add_argument("--bind-tailscale", action="store_true")
    parser.add_argument("--port", type=_port, default=5037)
    parser.add_argument("--upstream-host", default="127.0.0.1")
    parser.add_argument("--upstream-port", type=_port, default=5037)
    parser.add_argument("--ensure-adb", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--allow-wildcard", action="store_true")
    args = parser.parse_args(argv)
    if not args.upstream_port:
        parser.error("--upstream-port must be between 1 and 65535")

    try:
        address = _normalize_address(tailscale_ipv4() if args.bind_tailscale else args.bind)
        if address.is_unspecified and not args.allow_wildcard:
            parser.error("refusing wildcard bind without --allow-wildcard")
        upstream = (args.upstream_host, args.upstream_port)
        upstream_addresses = {
            _normalize_address(ipaddress.ip_address(sockaddr[0]))
            for _, _, _, _, sockaddr in socket.getaddrinfo(*upstream, type=socket.SOCK_STREAM)
        }
        _check_upstream(address, args.port, args.upstream_port, upstream_addresses)
        with _ProxyServer(address, args.port, upstream) as server:
            host, port = server.server_address[:2]
            if args.port == 0:
                _check_upstream(address, port, args.upstream_port, upstream_addresses)
            if args.ensure_adb and all(item.is_loopback for item in upstream_addresses):
                ensure_adb(args.upstream_port)

            def stop(_signum: int, _frame: object) -> None:
                server.stopping = True

            previous = {}
            try:
                for sig in (signal.SIGINT, signal.SIGTERM):
                    previous[sig] = signal.signal(sig, stop)
                print(
                    f"ADB proxy listening on {host} port {port} -> {upstream[0]} port {upstream[1]}",
                    flush=True,
                )
                while not server.stopping:
                    server.handle_request()
            finally:
                server.stop_connections()
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
    except KeyboardInterrupt:
        return 130
    except (AdbError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"adb-proxy: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
