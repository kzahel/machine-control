from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
from queue import Queue
import signal
import socket
import socketserver
import subprocess
import sys
from threading import Thread
import unittest
from unittest import mock

from providers.adb import proxy


ROOT = Path(__file__).resolve().parents[3]
WRAPPER = ROOT / "providers" / "adb" / "bin" / "adb-proxy"


class EchoHandler(socketserver.BaseRequestHandler):
    def handle(self):
        while chunk := self.request.recv(65536):
            self.request.sendall(chunk)
        self.request.sendall(b"upstream observed EOF")


class ProxyTests(unittest.TestCase):
    def test_refuses_wildcard_before_starting_adb(self):
        for address in ("0.0.0.0", "::", "::ffff:0.0.0.0"):
            with (
                self.subTest(address=address),
                mock.patch.object(proxy, "ensure_adb") as ensure,
                redirect_stderr(StringIO()) as stderr,
                self.assertRaises(SystemExit) as raised,
            ):
                proxy.main(["--bind", address])
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("refusing wildcard bind", stderr.getvalue())
            ensure.assert_not_called()

    def test_refuses_recursive_loopback_route(self):
        with redirect_stderr(StringIO()) as stderr:
            self.assertEqual(proxy.main(["--bind", "127.0.0.1", "--no-ensure-adb"]), 1)
        self.assertIn("listener and ADB upstream must be distinct", stderr.getvalue())

    def test_starts_adb_only_for_loopback_upstreams(self):
        for host, addresses, start in (
            ("local.invalid", ("127.0.0.1", "::1"), True),
            ("remote.invalid", ("192.0.2.42",), False),
            ("mixed.invalid", ("127.0.0.1", "192.0.2.42"), False),
        ):
            upstream = [(None, None, None, "", (address, 5038)) for address in addresses]
            with (
                self.subTest(host=host),
                mock.patch.object(proxy.socket, "getaddrinfo", return_value=upstream),
                mock.patch.object(proxy, "_ProxyServer") as create_server,
                mock.patch.object(proxy, "ensure_adb") as ensure,
                redirect_stdout(StringIO()),
            ):
                server = create_server.return_value.__enter__.return_value
                server.server_address = ("127.0.0.1", 5037)
                server.stopping = True
                self.assertEqual(proxy.main([
                    "--bind", "127.0.0.1", "--upstream-host", host, "--upstream-port", "5038",
                ]), 0)
                if start:
                    ensure.assert_called_once_with(5038)
                else:
                    ensure.assert_not_called()

    def test_interrupt_during_adb_startup_exits_cleanly(self):
        with mock.patch.object(proxy, "ensure_adb", side_effect=KeyboardInterrupt), redirect_stderr(StringIO()) as stderr:
            self.assertEqual(proxy.main(["--bind", "127.0.0.1", "--port", "0"]), 130)
        self.assertEqual(stderr.getvalue(), "")

    def test_stop_connections_closes_both_sockets_on_windows(self):
        address = proxy.ipaddress.ip_address("127.0.0.1")
        with proxy._ProxyServer(address, 0, ("127.0.0.1", 5037)) as server:
            client, upstream = mock.Mock(), mock.Mock()
            server.connections.add((client, upstream))
            with mock.patch.object(proxy.os, "name", "nt"):
                server.stop_connections()
            self.assertTrue(server.stopping)
            for connection in (client, upstream):
                connection.assert_has_calls([mock.call.shutdown(socket.SHUT_RDWR), mock.call.close()])

    def launch_proxy(self, *args):
        process = subprocess.Popen(
            [sys.executable, str(WRAPPER), *args], cwd=ROOT,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

        def cleanup():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

        self.addCleanup(cleanup)
        startup = Queue()
        Thread(target=lambda: startup.put(process.stdout.readline()), daemon=True).start()
        line = startup.get(timeout=5)
        self.assertIn("ADB proxy listening on", line)
        return process, int(line.split()[6])

    def test_proxy_round_trip_and_half_close(self):
        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), EchoHandler) as upstream:
            server_thread = Thread(
                target=upstream.serve_forever, kwargs={"poll_interval": 0.01}
            )
            server_thread.start()
            try:
                process, port = self.launch_proxy(
                    "--bind", "127.0.0.1", "--port", "0",
                    "--upstream-host", "127.0.0.1",
                    "--upstream-port", str(upstream.server_address[1]), "--no-ensure-adb",
                )
                payload = bytes(range(256)) * 1024
                with socket.create_connection(("127.0.0.1", port), timeout=3) as connection:
                    connection.sendall(payload)
                    connection.shutdown(socket.SHUT_WR)
                    with connection.makefile("rb") as stream:
                        self.assertEqual(stream.read(), payload + b"upstream observed EOF")
                if os.name != "nt":
                    with socket.create_connection(("127.0.0.1", port), timeout=3) as connection:
                        connection.sendall(b"active")
                        with connection.makefile("rb") as stream:
                            self.assertEqual(stream.read(6), b"active")
                            process.send_signal(signal.SIGTERM)
                            self.assertEqual(process.wait(timeout=5), 0)
                            self.assertEqual(stream.read(), b"")
            finally:
                upstream.shutdown()
                server_thread.join()

    @unittest.skipIf(os.name == "nt", "POSIX interrupt delivery")
    def test_sigint_stops_idle_proxy(self):
        process, _ = self.launch_proxy(
            "--bind", "127.0.0.1", "--port", "0", "--no-ensure-adb",
        )
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(timeout=5), 0)

    def test_tailscale_ipv4_falls_back_to_macos_app(self):
        with mock.patch.object(proxy.subprocess, "run", side_effect=[
            FileNotFoundError(), subprocess.CompletedProcess([], 0, "192.0.2.42\n", ""),
        ]) as run:
            self.assertEqual(str(proxy.tailscale_ipv4()), "192.0.2.42")
        self.assertEqual(run.call_args_list[0].args[0], ["tailscale", "ip", "-4"])
        self.assertEqual(run.call_args_list[1].args[0], [
            "/Applications/Tailscale.app/Contents/MacOS/Tailscale", "ip", "-4",
        ])

    def test_ensure_adb_starts_local_server_even_in_remotely_pinned_shell(self):
        environment = {
            "ADB_SERVER_SOCKET": "tcp:somewhere.invalid:5037",
            "ANDROID_ADB_SERVER_ADDRESS": "somewhere.invalid",
            "ANDROID_ADB_SERVER_PORT": "5037",
            "KEEP_ME": "yes",
        }
        with (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch.object(proxy, "find_adb", return_value="adb"),
            mock.patch.object(proxy.subprocess, "run") as run,
        ):
            proxy.ensure_adb(5038)
            self.assertEqual(run.call_args.args[0], ["adb", "-P", "5038", "start-server"])
            self.assertEqual(run.call_args.kwargs["env"], {"KEEP_ME": "yes"})
            self.assertEqual(dict(os.environ), environment)


if __name__ == "__main__":
    unittest.main()
