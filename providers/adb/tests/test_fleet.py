from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import socketserver
import stat
import subprocess
import tempfile
from threading import Event, Thread
import unittest
from unittest import mock

from providers.adb import (
    AdbClient,
    AdbDevice,
    AdbError,
    RemoteHost,
    find_remote_serial,
    list_remote_devices,
    load_remote_hosts,
    probe_adb_server,
    probe_adb_version,
)


@contextmanager
def fake_adb(host_id, *, devices=b"", version=b"0029", replies=None):
    requests = []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            prefix = self.rfile.read(4)
            service = self.rfile.read(int(prefix, 16))
            request = prefix + service
            requests.append(request)
            if replies is not None:
                self.wfile.write(replies(request))
                return
            payload = {b"host:devices-l": devices, b"host:version": version}[service]
            self.wfile.write(b"OK")
            self.wfile.write(f"AY{len(payload):04x}".encode())
            self.wfile.write(payload)

    class Server(socketserver.ThreadingTCPServer):
        request_queue_size = 32

    with Server(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield RemoteHost(host_id, f"tcp:127.0.0.1:{server.server_address[1]}"), requests
        finally:
            server.shutdown()
            thread.join()


class ConfigurationTests(unittest.TestCase):
    def test_merges_versioned_config_and_env_and_skips_local_and_invalid_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hosts.json"
            path.write_text(json.dumps({
                "schema_version": 1,
                "hosts": [
                    {"id": "usb-host", "socket": "tcp:192.0.2.10:5037"},
                    {"id": "loopback-v4", "socket": "tcp:127.0.0.1:5037"},
                    {"id": "loopback-name", "socket": "tcp:localhost.:5037"},
                    {"id": "loopback-v6", "socket": "tcp:[::1]:5037"},
                    {"id": "local-controller", "socket": "tcp:192.0.2.11:5037"},
                    {"id": "dev-host", "socket": "tcp:192.0.2.12:5037"},
                    {"id": "dev-host.local", "socket": "tcp:192.0.2.13:5037"},
                    {"id": "alias", "socket": "tcp:dev-host.invalid:5037"},
                    {"id": "usb-host", "socket": "tcp:192.0.2.14:5037"},
                    {"id": "bad-port", "socket": "tcp:192.0.2.15:99999"},
                    {"id": "bad-spec", "socket": "unix:/fixture"},
                    {"id": 3, "socket": "tcp:192.0.2.16:5037"},
                    {"socket": "tcp:192.0.2.17:5037"},
                    None,
                ],
            }), encoding="utf-8")
            environment = {
                "MC_ADB_HOSTS_FILE": str(path),
                "MC_LOCAL_HOST_ID": "LOCAL-CONTROLLER",
                "MC_ADB_REMOTE_HOSTS": (
                    "spare=tcp:[2001:db8::1]:5038, tcp:192.0.2.12:5037,broken,"
                    "duplicate=tcp:192.0.2.10:5037"
                ),
            }
            with (
                mock.patch.dict(os.environ, environment, clear=True),
                mock.patch("providers.adb.fleet.socket.gethostname", return_value="dev-host.local"),
            ):
                self.assertEqual(load_remote_hosts(), [
                    RemoteHost("usb-host", "tcp:192.0.2.10:5037"),
                    RemoteHost("spare", "tcp:[2001:db8::1]:5038"),
                    RemoteHost("192.0.2.12", "tcp:192.0.2.12:5037"),
                ])
                self.assertEqual(len(load_remote_hosts(allow_loopback=True)), 5)
                os.environ["MC_ADB_NO_FLEET"] = "1"
                self.assertEqual(load_remote_hosts(allow_loopback=True), [])

    def test_default_path_and_xdg_override(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for env, parent in (({}, root / ".config"), ({"XDG_CONFIG_HOME": directory}, root)):
                with self.subTest(env=env):
                    config = parent / "machine-control"
                    config.mkdir(parents=True)
                    path = config / "adb-hosts.json"
                    path.write_text(
                        '{"schema_version":1,"hosts":[{"id":"fixture",'
                        '"socket":"tcp:192.0.2.10:5037"}]}', encoding="utf-8",
                    )
                    with (
                        mock.patch.dict(os.environ, env, clear=True),
                        mock.patch("providers.adb.fleet.Path.home", return_value=root),
                    ):
                        self.assertEqual(
                            load_remote_hosts(),
                            [RemoteHost("fixture", "tcp:192.0.2.10:5037")],
                        )

    def test_bad_config_does_not_hide_valid_env_hosts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hosts.json"
            with mock.patch.dict(os.environ, {
                "MC_ADB_HOSTS_FILE": str(path), "MC_ADB_REMOTE_HOSTS": "tcp:192.0.2.10:5037",
            }, clear=True):
                for malformed in (None, b"\xff", b"{", b"[]", b'{"schema_version":true}', b'{"schema_version":2}'):
                    with self.subTest(malformed=malformed):
                        if malformed is not None:
                            path.write_bytes(malformed)
                        self.assertEqual(load_remote_hosts(), [
                            RemoteHost("192.0.2.10", "tcp:192.0.2.10:5037")
                        ])


class ProbeTests(unittest.TestCase):
    def test_reads_adb_devices_and_version_without_spawning_adb(self):
        with (
            fake_adb("fixture", devices=(
                b"DEVICE\tdevice product:sample model:Sample_Model device:sample\n"
                b"LOCKED\tunauthorized usb:1-2\nOFFLINE\toffline\n"
            )) as (host, requests),
            mock.patch("subprocess.run", side_effect=AssertionError("wire probe spawned a process")),
        ):
            self.assertEqual(probe_adb_server(host.socket), [
                AdbDevice("DEVICE", "device", {
                    "product": "sample", "model": "Sample_Model", "device": "sample",
                }),
                AdbDevice("LOCKED", "unauthorized", {"usb": "1-2"}),
                AdbDevice("OFFLINE", "offline", {}),
            ])
            self.assertEqual(probe_adb_version(host.socket), 41)
            self.assertEqual(requests, [b"000ehost:devices-l", b"000chost:version"])

    def test_rejects_fail_bad_length_short_read_and_bad_version(self):
        for response in (b"FAIL0004oops", b"OKAYz000", b"OKAY0005abc"):
            with self.subTest(response=response), fake_adb(
                "broken", replies=lambda request: response
            ) as (host, _):
                self.assertEqual(probe_adb_server(host.socket), [])
                self.assertIsNone(probe_adb_version(host.socket))
        with fake_adb("bad-version", version=b"not-hex") as (host, _):
            self.assertIsNone(probe_adb_version(host.socket))
        self.assertEqual(probe_adb_server("invalid"), [])

    def test_automatic_probes_reject_names_before_dns(self):
        with mock.patch.object(socket, "getaddrinfo") as resolve:
            self.assertEqual(probe_adb_server("tcp:fixture.invalid:5037"), [])
            self.assertIsNone(probe_adb_version("tcp:fixture.invalid:5037"))
        resolve.assert_not_called()

    def test_lists_devices_only_on_servers_with_matching_protocol(self):
        with (
            fake_adb("old", devices=b"SERIAL device\n", version=b"0028") as (old, old_requests),
            fake_adb("unknown", devices=b"SERIAL device\n", version=b"") as (unknown, unknown_requests),
            fake_adb("matching", devices=b"SERIAL device\n") as (matching, matching_requests),
        ):
            self.assertEqual(
                list_remote_devices([old, unknown, matching], expected_version=41),
                [(matching, AdbDevice("SERIAL", "device", {}))],
            )
            self.assertEqual(old_requests, [b"000chost:version"])
            self.assertEqual(unknown_requests, [b"000chost:version"])
            self.assertEqual(matching_requests, [b"000chost:version", b"000ehost:devices-l"])

    def test_incomplete_reply_times_out(self):
        release = Event()

        def stall(_request):
            release.wait(2)
            return b""

        with fake_adb("stalled", replies=stall) as (host, requests):
            try:
                self.assertEqual(probe_adb_server(host.socket, timeout=0.15), [])
                self.assertEqual(requests, [b"000ehost:devices-l"])
            finally:
                release.set()

    def test_parallel_fanout_reports_responsive_peers_and_skips_refused_peer(self):
        fast_received = Event()

        def slow_reply(_request):
            return b"OKAY0008S device" if fast_received.wait(1) else b"OKAY0000"

        def fast_reply(_request):
            fast_received.set()
            return b"OKAY0008F device"

        with (
            fake_adb("slow", replies=slow_reply) as (slow, _),
            socket.socket() as refused_socket,
            fake_adb("fast", replies=fast_reply) as (fast, _),
        ):
            refused_socket.bind(("127.0.0.1", 0))
            refused = RemoteHost("refused", f"tcp:127.0.0.1:{refused_socket.getsockname()[1]}")
            devices = list_remote_devices([slow, refused, fast], timeout=1)
            self.assertEqual([(host.id, device.serial) for host, device in devices],
                             [("slow", "S"), ("fast", "F")])


class RouteCacheTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state" / "routes.json"

    def read_cache(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_default_cache_uses_xdg_state_home(self):
        with (
            mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.path.parent)}, clear=True),
            fake_adb("fixture", devices=b"SERIAL device\n") as (host, _),
        ):
            self.assertIsNotNone(find_remote_serial("SERIAL", [host]))
        self.assertTrue((self.path.parent / "machine-control" / "adb-routes.json").is_file())

    def test_cached_serial_route_with_wrong_protocol_is_replaced(self):
        with (
            fake_adb("old", devices=b"SERIAL device\n", version=b"0028") as (old, old_requests),
            fake_adb("matching", devices=b"SERIAL device\n") as (matching, matching_requests),
        ):
            self.assertIsNotNone(find_remote_serial("SERIAL", [old], cache_path=self.path))
            self.assertEqual(
                find_remote_serial("SERIAL", [old, matching], cache_path=self.path, expected_version=41),
                (matching, AdbDevice("SERIAL", "device", {})),
            )
            self.assertEqual(self.read_cache()["SERIAL"]["host_id"], matching.id)
            self.assertEqual(old_requests, [b"000ehost:devices-l", b"000chost:version"])
            self.assertEqual(matching_requests, [b"000chost:version", b"000ehost:devices-l"])

    def test_cache_miss_writes_private_route_and_cache_hit_skips_other_hosts(self):
        with (
            fake_adb("empty") as (empty, empty_requests),
            fake_adb("fixture", devices=b"SERIAL device\n") as (fixture, fixture_requests),
            mock.patch.dict(os.environ, {"MC_ADB_ROUTES_FILE": str(self.path)}),
        ):
            hosts = [empty, fixture]
            expected = (fixture, AdbDevice("SERIAL", "device", {}))
            self.assertEqual(find_remote_serial("SERIAL", hosts), expected)
            entry = self.read_cache()["SERIAL"]
            self.assertEqual(entry["host_id"], fixture.id)
            self.assertEqual(entry["socket"], fixture.socket)
            self.assertGreater(entry["updated_at"], 0)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            self.assertEqual(find_remote_serial("SERIAL", hosts), expected)
            self.assertEqual(len(empty_requests), 1)
            self.assertEqual(len(fixture_requests), 2)

    def test_cached_unauthorized_route_loses_to_authorized_route_then_stale_is_removed(self):
        with (
            fake_adb("locked", devices=b"SERIAL unauthorized\n") as (locked, _),
            fake_adb("ready", devices=b"SERIAL device\n") as (ready, _),
            fake_adb("empty") as (empty, _),
        ):
            self.assertEqual(find_remote_serial("SERIAL", [locked], cache_path=self.path),
                             (locked, AdbDevice("SERIAL", "unauthorized", {})))
            self.assertEqual(find_remote_serial("SERIAL", [locked, ready], cache_path=self.path),
                             (ready, AdbDevice("SERIAL", "device", {})))
            # A reused label cannot authorize the previous endpoint again.
            replacement = RemoteHost(ready.id, empty.socket)
            self.assertIsNone(find_remote_serial("SERIAL", [replacement], cache_path=self.path))
            self.assertEqual(self.read_cache(), {})

    def test_unauthorized_route_explains_failure_even_if_cached_route_is_offline(self):
        with (
            fake_adb("offline", devices=b"SERIAL offline\n") as (offline, _),
            fake_adb("locked", devices=b"SERIAL unauthorized\n") as (locked, _),
        ):
            self.assertEqual(find_remote_serial("SERIAL", [offline], cache_path=self.path),
                             (offline, AdbDevice("SERIAL", "offline", {})))
            self.assertEqual(find_remote_serial("SERIAL", [offline, locked], cache_path=self.path),
                             (locked, AdbDevice("SERIAL", "unauthorized", {})))

    def test_cached_unreachable_host_is_replaced_and_miss_does_not_create_file(self):
        with fake_adb("old", devices=b"SERIAL device\n") as (old, _):
            self.assertIsNone(find_remote_serial("ABSENT", [old], cache_path=self.path))
            self.assertFalse(self.path.exists())
            self.assertIsNotNone(find_remote_serial("SERIAL", [old], cache_path=self.path))
        with fake_adb("new", devices=b"SERIAL device\n") as (new, _):
            self.assertEqual(find_remote_serial("SERIAL", [old, new], cache_path=self.path),
                             (new, AdbDevice("SERIAL", "device", {})))
            self.assertEqual(self.read_cache()["SERIAL"]["host_id"], new.id)


    def test_concurrent_writes_preserve_distinct_serial_routes(self):
        serials = [f"SERIAL-{index}" for index in range(8)]
        payload = "".join(f"{serial} device\n" for serial in serials).encode()
        with fake_adb("fixture", devices=payload) as (host, _), ThreadPoolExecutor() as pool:
            results = list(pool.map(
                lambda serial: find_remote_serial(serial, [host], cache_path=self.path),
                serials,
            ))
        self.assertEqual([device.serial for _, device in results], serials)
        self.assertEqual(set(self.read_cache()), set(serials))

    def test_unwritable_cache_does_not_block_verified_route(self):
        self.path.parent.write_text("not a directory", encoding="utf-8")
        with fake_adb("fixture", devices=b"SERIAL device\n") as (host, _):
            self.assertEqual(find_remote_serial("SERIAL", [host], cache_path=self.path),
                             (host, AdbDevice("SERIAL", "device", {})))


class ClientRouteTests(unittest.TestCase):
    def test_explicit_server_precedence_and_child_environment(self):
        environment = {
            "ADB_SERVER_SOCKET": "tcp:primary.invalid:5037",
            "MC_ADB_SERVER_SOCKET": "tcp:fallback.invalid:5037",
            "MC_ADB_REMOTE_HOST": "pinned",
            "MC_ADB_REMOTE_HOST_SOCKET": "tcp:primary.invalid:5037",
            "KEEP_ME": "preserved",
        }
        with (
            mock.patch.dict(os.environ, environment, clear=True),
            mock.patch("providers.adb.client.find_adb", return_value="adb"),
            mock.patch("providers.adb.fleet.load_remote_hosts") as load,
            mock.patch("providers.adb.client.subprocess.run") as run,
        ):
            client = AdbClient()
            self.assertTrue(client.explicit_server_socket)
            self.assertEqual(client.remote_host_id, "pinned")
            self.assertIsNone(client.discover_serial("SERIAL"))
            self.assertEqual(client.discover_remote_devices(), [])
            load.assert_not_called()
            with self.assertRaises(AdbError):
                client.bind_remote("other", "tcp:other.invalid:5037")
            client.run(["devices"])
            child_env = run.call_args.kwargs["env"]
            self.assertEqual(child_env["ADB_SERVER_SOCKET"], environment["ADB_SERVER_SOCKET"])
            self.assertEqual(child_env["KEEP_ME"], "preserved")
            override = AdbClient(server_socket="tcp:argument.invalid:5037", remote_host_id="argument")
            override.run(["devices"])
            self.assertEqual(run.call_args.kwargs["env"]["ADB_SERVER_SOCKET"], override.server_socket)
            self.assertEqual(run.call_args.kwargs["env"]["MC_ADB_REMOTE_HOST"], "argument")
            self.assertEqual(run.call_args.kwargs["env"]["MC_ADB_REMOTE_HOST_SOCKET"], override.server_socket)
            self.assertEqual(dict(os.environ), environment)
            os.environ["ADB_SERVER_SOCKET"] = "tcp:changed.invalid:5037"
            changed = AdbClient()
            self.assertIsNone(changed.adb_server["host_id"])
            self.assertNotIn("MC_ADB_REMOTE_HOST", changed.adb_environment())
            del os.environ["ADB_SERVER_SOCKET"]
            self.assertEqual(AdbClient().server_socket, environment["MC_ADB_SERVER_SOCKET"])

    def test_android_server_address_and_port_each_prevent_discovery(self):
        for name, value, expected_socket in (
            ("ANDROID_ADB_SERVER_ADDRESS", "fixture.invalid", "tcp:fixture.invalid:5037"),
            ("ANDROID_ADB_SERVER_PORT", "5038", None),
        ):
            with (
                self.subTest(name=name),
                mock.patch.dict(os.environ, {name: value}, clear=True),
                mock.patch("providers.adb.client.find_adb", return_value="adb"),
                mock.patch("providers.adb.fleet.load_remote_hosts") as load,
            ):
                client = AdbClient()
                self.assertTrue(client.explicit_server_socket)
                self.assertEqual(client.server_socket, expected_socket)
                self.assertIsNone(client.discover_serial("SERIAL"))
                self.assertEqual(client.discover_remote_devices(), [])
                load.assert_not_called()

    def test_discover_serial_binds_real_probe_and_routes_adb_invocation(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            fake_adb("fixture", devices=b"SERIAL device\n") as (host, _),
            mock.patch.dict(os.environ, {"MC_ADB_ROUTES_FILE": str(Path(directory) / "routes")}, clear=True),
            mock.patch("providers.adb.client.find_adb", return_value="adb"),
            mock.patch("providers.adb.fleet.load_remote_hosts", return_value=[host]),
            mock.patch("providers.adb.client.subprocess.run") as run,
        ):
            run.return_value = subprocess.CompletedProcess(
                [], 0, "Android Debug Bridge version 1.0.41\nVersion 36.0.2-fixture\n", ""
            )
            client = AdbClient()
            self.assertEqual(client.discover_remote_devices(), [(host, AdbDevice("SERIAL", "device", {}))])
            self.assertIsNone(client.server_socket)
            self.assertEqual(client.discover_serial("SERIAL"), AdbDevice("SERIAL", "device", {}))
            self.assertEqual(client.remote_host_id, host.id)
            self.assertFalse(client.explicit_server_socket)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0], ["adb", "version"])
            client.run(["shell", "true"], serial="SERIAL")
            self.assertEqual(run.call_args.args[0], ["adb", "-s", "SERIAL", "shell", "true"])
            self.assertEqual(run.call_args.kwargs["env"]["ADB_SERVER_SOCKET"], host.socket)
            self.assertNotIn("ADB_SERVER_SOCKET", os.environ)

    def test_client_with_unknown_local_protocol_never_probes_hosts(self):
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("providers.adb.client.find_adb", return_value="adb"),
            mock.patch("providers.adb.fleet.load_remote_hosts", return_value=[RemoteHost("fixture", "tcp:192.0.2.10:5037")]),
            mock.patch("providers.adb.client.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "unknown\n", "")),
            mock.patch("providers.adb.fleet.probe_adb_version") as probe,
        ):
            client = AdbClient()
            self.assertIsNone(client.discover_serial("SERIAL"))
            self.assertEqual(client.discover_remote_devices(), [])
            probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
