from __future__ import annotations

import subprocess
import json
import os
from pathlib import Path
import sys
from threading import Event
import unittest
from unittest import mock

from providers.adb import (
    AdbClient,
    AdbDevice,
    MdnsService,
    RemoteHost,
    is_tcp_endpoint,
    mdns_instance_matches_serial,
    parse_battery,
    parse_mdns_services,
    parse_wake_state,
    tcp_endpoint_reachable,
)


HARDWARE = "FIXTURE123"
INSTANCE = f"adb-{HARDWARE}-abc123"
TLS = "_adb-tls-connect._tcp"
LEGACY = "_adb._tcp"
MDNS_SERIAL = f"{INSTANCE}.{TLS}"
TLS_ENDPOINT = "192.0.2.31:37111"
TCP_ENDPOINT = "192.0.2.32:5555"


class ParsingTests(unittest.TestCase):
    def test_parses_devices_and_attributes(self) -> None:
        output = (
            "List of devices attached\n"
            "SERIAL device product:sample model:Example device:sample transport_id:1\n"
            "LOCKED unauthorized usb:1-1\n"
        )
        client = object.__new__(AdbClient)
        client.adb = "adb"
        client.requested_serial = None
        with mock.patch.object(
            client,
            "run",
            return_value=subprocess.CompletedProcess(["adb"], 0, output, ""),
        ):
            devices = client.devices()
        self.assertEqual(
            devices,
            [
                AdbDevice(
                    "SERIAL",
                    "device",
                    {
                        "product": "sample",
                        "model": "Example",
                        "device": "sample",
                        "transport_id": "1",
                    },
                ),
                AdbDevice("LOCKED", "unauthorized", {"usb": "1-1"}),
            ],
        )

    def test_parses_shared_power_and_battery_state(self) -> None:
        battery = parse_battery(
            "AC powered: false\nUSB powered: true\nlevel: 42\nstatus: 2\n"
        )
        self.assertEqual(battery["level"], 42)
        self.assertTrue(battery["powered"])
        self.assertEqual(parse_wake_state("mWakefulness=Awake"), "awake")
        self.assertEqual(parse_wake_state("Wakefulness: Asleep"), "asleep")

    def test_parses_mdns_services(self) -> None:
        output = (
            "List of discovered mdns services\r\n"
            f"{INSTANCE}\t{TLS}.\t{TLS_ENDPOINT}\r\n"
            f"{INSTANCE} {LEGACY} [2001:db8::1]:5555\n"
            f"{INSTANCE} _adb-tls-pairing._tcp. {TCP_ENDPOINT}\n"
            f"{INSTANCE} {LEGACY} invalid-endpoint\n"
            "malformed\n"
        )
        self.assertEqual(parse_mdns_services(output), [
            MdnsService(INSTANCE, TLS, TLS_ENDPOINT),
            MdnsService(INSTANCE, LEGACY, "[2001:db8::1]:5555"),
            MdnsService(INSTANCE, "_adb-tls-pairing._tcp", TCP_ENDPOINT),
        ])

    def test_mdns_instance_requires_exact_serial_boundary_and_connect_service(self) -> None:
        for name in (INSTANCE, MDNS_SERIAL, f"{INSTANCE}.{LEGACY}."):
            with self.subTest(name=name):
                self.assertTrue(mdns_instance_matches_serial(name, HARDWARE))
        for name in (
            f"prefix-{INSTANCE}", f"adb-extra{HARDWARE}-abc123", f"adb-{HARDWARE}9-abc123",
            f"adb-{HARDWARE}-OTHER-abc123", f"adb-{HARDWARE}-",
            f"{INSTANCE}._adb-tls-pairing._tcp", f"{INSTANCE}.{LEGACY}.{TLS}",
        ):
            with self.subTest(name=name):
                self.assertFalse(mdns_instance_matches_serial(name, HARDWARE))
        self.assertTrue(mdns_instance_matches_serial("adb-FIXTURE-123-abc123", "FIXTURE-123"))

    def test_tcp_endpoint_validation(self) -> None:
        for endpoint in (TCP_ENDPOINT, "[2001:db8::1]:5555", "example.invalid:1", "example:65535"):
            with self.subTest(endpoint=endpoint):
                self.assertTrue(is_tcp_endpoint(endpoint))
        for endpoint in (
            HARDWARE, MDNS_SERIAL, "2001:db8::1:5555", "[bad]:5555",
            "192.0.2.256:5555", "example.invalid:0", "example.invalid:65536",
            "http://example.invalid:5555", "--flag:5555", "bad name:5555",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertFalse(is_tcp_endpoint(endpoint))

    @mock.patch("providers.adb.client.socket.create_connection")
    def test_tcp_precheck_uses_default_timeout_and_closes_socket(self, connect) -> None:
        self.assertTrue(tcp_endpoint_reachable("[2001:db8::1]:5555"))
        connect.assert_called_once_with(("2001:db8::1", 5555), timeout=0.4)
        connect.return_value.__exit__.assert_called_once()
        connect.side_effect = OSError
        self.assertFalse(tcp_endpoint_reachable(TCP_ENDPOINT))

    def test_tcp_precheck_can_return_while_hostname_lookup_is_blocked(self) -> None:
        release = Event()
        finished = Event()

        def blocked_lookup(*_args, **_kwargs):
            release.wait(2)
            finished.set()
            raise OSError()

        try:
            with mock.patch("providers.adb.client.socket.create_connection", side_effect=blocked_lookup):
                self.assertFalse(tcp_endpoint_reachable("example.invalid:5555", timeout=0.01))
                self.assertFalse(finished.is_set())
        finally:
            release.set()
            finished.wait(1)


class ResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock.patch.dict(os.environ, {}, clear=True))
        self.enterContext(mock.patch("providers.adb.client.find_adb", return_value="adb"))
        self.reachable = self.enterContext(mock.patch(
            "providers.adb.client.tcp_endpoint_reachable", return_value=True
        ))
        self.client = AdbClient()
        self.run = self.enterContext(mock.patch.object(self.client, "run", side_effect=self.adb))
        self.fleet_hosts = self.enterContext(mock.patch(
            "providers.adb.fleet.load_remote_hosts", return_value=[]
        ))
        self.fleet_exact = self.enterContext(mock.patch(
            "providers.adb.fleet.find_remote_serial", return_value=None
        ))
        self.fleet_devices = self.enterContext(mock.patch(
            "providers.adb.fleet.list_remote_devices", return_value=[]
        ))
        self.devices = ""
        self.services = ""
        self.connect_results = {}
        self.serial_properties = {}
        self.reads = []

    def adb(self, argv, *, serial=None, timeout=None, **_kwargs):
        if argv == ["devices", "-l"]:
            stdout = self.devices
        elif argv == ["version"]:
            stdout = "Android Debug Bridge version 1.0.41\n"
        elif argv == ["mdns", "services"]:
            self.assertEqual(timeout, 2)
            stdout = self.services
        elif argv[0] == "connect":
            self.assertEqual(timeout, 5)
            self.devices += self.connect_results[argv[1]]
            stdout = "connected\n"
        else:
            self.assertEqual(argv, ["shell", "getprop", "ro.serialno"])
            self.assertEqual(timeout, 2)
            self.reads.append(serial)
            stdout = self.serial_properties[serial]
            if isinstance(stdout, Exception):
                raise stdout
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    def assert_route(self, serial: str, transport: str, **kwargs) -> None:
        self.assertEqual(self.client.resolve_serial(HARDWARE, **kwargs).serial, serial)
        self.assertEqual(self.client.adb_transport, transport)

    def test_usb_wins_even_if_wireless_appears_first(self) -> None:
        self.devices = (
            f"{MDNS_SERIAL} device\n{TCP_ENDPOINT} device\n{HARDWARE} device usb:1-1\n"
        )
        self.assert_route(HARDWARE, "usb")
        self.assertEqual([call.args[0] for call in self.run.call_args_list], [["devices", "-l"]])

    def test_connected_mdns_prefers_authorized_and_never_reconnects(self) -> None:
        self.devices = (
            f"adb-{HARDWARE}-stale.{TLS} offline\n"
            f"{MDNS_SERIAL} device\n{TCP_ENDPOINT} device\n"
        )
        self.serial_properties[MDNS_SERIAL] = HARDWARE
        self.assert_route(MDNS_SERIAL, "mdns-tls")
        self.reachable.assert_not_called()
        self.assertEqual(self.reads, [MDNS_SERIAL])

    def test_connected_dhcp_endpoint_uses_bounded_hardware_serial_probe(self) -> None:
        stale = "192.0.2.30:5555"
        self.devices = f"{stale} device\n{TCP_ENDPOINT} device\n"
        self.serial_properties = {stale: subprocess.TimeoutExpired("adb", 2), TCP_ENDPOINT: HARDWARE}
        self.assert_route(TCP_ENDPOINT, "tcp")
        self.assertEqual(self.reads, [stale, TCP_ENDPOINT])
        self.reachable.assert_not_called()

    def test_mdns_connect_prefers_tls_and_verifies_new_instance(self) -> None:
        self.services = (
            f"{INSTANCE} {LEGACY} {TCP_ENDPOINT}\n"
            f"{INSTANCE} {TLS} {TLS_ENDPOINT}\n"
            f"{INSTANCE} _adb-tls-pairing._tcp {TCP_ENDPOINT}\n"
        )
        self.connect_results[TLS_ENDPOINT] = f"{MDNS_SERIAL} device\n"
        self.serial_properties[MDNS_SERIAL] = HARDWARE
        self.assert_route(MDNS_SERIAL, "mdns-tls")
        self.assertEqual(self.reads, [MDNS_SERIAL])
        self.reachable.assert_called_once_with(TLS_ENDPOINT)

    def test_mdns_mismatch_falls_back_to_verified_legacy_endpoint(self) -> None:
        self.services = f"{INSTANCE} {TLS} {TLS_ENDPOINT}\n{INSTANCE} {LEGACY} {TCP_ENDPOINT}\n"
        self.connect_results = {
            TLS_ENDPOINT: f"{TLS_ENDPOINT} device\n",
            TCP_ENDPOINT: f"{TCP_ENDPOINT} device\n",
        }
        self.serial_properties = {TLS_ENDPOINT: "OTHER-FIXTURE", TCP_ENDPOINT: HARDWARE}
        self.assert_route(TCP_ENDPOINT, "mdns-tcp")
        self.assertEqual(self.reads, [TLS_ENDPOINT, TCP_ENDPOINT])

    def test_mdns_mismatch_without_alternative_does_not_resolve(self) -> None:
        self.services = f"{INSTANCE} {TLS} {TLS_ENDPOINT}\n"
        self.connect_results[TLS_ENDPOINT] = f"{MDNS_SERIAL} device\n"
        self.serial_properties[MDNS_SERIAL] = "OTHER-FIXTURE"
        self.assertIsNone(self.client.resolve_serial(HARDWARE))
        self.assertIsNone(self.client.adb_transport)
        self.assertIsNone(self.client.resolve_serial(HARDWARE, allow_connect=False))

    def test_mdns_pairing_and_other_device_services_do_not_trigger_connect(self) -> None:
        self.services = (
            f"{INSTANCE} _adb-tls-pairing._tcp {TLS_ENDPOINT}\n"
            f"adb-{HARDWARE}9-abc123 {TLS} {TCP_ENDPOINT}\n"
        )
        self.assertIsNone(self.client.resolve_serial(HARDWARE))
        self.reachable.assert_not_called()

    def test_mdns_connect_preserves_unauthorized_result(self) -> None:
        self.services = f"{INSTANCE} {TLS} {TLS_ENDPOINT}\n"
        self.connect_results[TLS_ENDPOINT] = f"{TLS_ENDPOINT} unauthorized\n"
        device = self.client.resolve_serial(HARDWARE)
        self.assertEqual(device, AdbDevice(TLS_ENDPOINT, "unauthorized", {}))
        self.assertEqual(self.client.adb_transport, "mdns-tls")
        self.assertEqual(self.reads, [])

    def test_configured_endpoints_skip_unreachable_and_verify_reachable(self) -> None:
        unreachable = "offline.invalid:5555"
        bad = "192.0.2.33:5555"
        self.reachable.side_effect = lambda endpoint: endpoint != unreachable
        self.connect_results = {bad: f"{bad} device\n", TCP_ENDPOINT: f"{TCP_ENDPOINT} device\n"}
        self.serial_properties = {bad: "OTHER-FIXTURE", TCP_ENDPOINT: HARDWARE}
        self.assert_route(TCP_ENDPOINT, "tcp", tcp_endpoints=(unreachable, bad, TCP_ENDPOINT))
        self.assertEqual(self.reachable.call_args_list, [
            mock.call(unreachable), mock.call(bad), mock.call(TCP_ENDPOINT),
        ])
        self.assertEqual(self.reads, [bad, TCP_ENDPOINT])

    def test_configured_mismatch_is_refused_when_connected_and_after_connect(self) -> None:
        self.serial_properties[TCP_ENDPOINT] = "OTHER-FIXTURE"
        self.connect_results[TCP_ENDPOINT] = f"{TCP_ENDPOINT} device\n"
        self.assertIsNone(self.client.resolve_serial(HARDWARE, tcp_endpoints=(TCP_ENDPOINT,)))
        self.assertIsNone(self.client.resolve_serial(HARDWARE, tcp_endpoints=(TCP_ENDPOINT,)))
        self.reachable.assert_called_once_with(TCP_ENDPOINT)

    def test_explicit_tcp_connects_without_requiring_a_hardware_selector(self) -> None:
        self.connect_results[TCP_ENDPOINT] = f"{TCP_ENDPOINT} device\n"
        self.assertEqual(self.client.resolve_serial(TCP_ENDPOINT).serial, TCP_ENDPOINT)
        self.assertEqual(self.client.adb_transport, "tcp")
        self.reachable.assert_called_once_with(TCP_ENDPOINT)
        self.assertEqual(self.reads, [])

    def test_tcp_connect_recognizes_normalized_ipv6_serial(self) -> None:
        expanded = "[2001:0db8:0:0:0:0:0:1]:5555"
        normalized = "[2001:db8::1]:5555"
        self.connect_results[expanded] = f"{normalized} device\n"
        self.serial_properties[normalized] = HARDWARE
        self.assert_route(normalized, "tcp", tcp_endpoints=(expanded,))

    def test_explicit_mdns_still_selects_exact_name(self) -> None:
        self.devices = f"{MDNS_SERIAL} device\n"
        self.assertEqual(self.client.resolve_serial(MDNS_SERIAL).serial, MDNS_SERIAL)
        self.assertEqual(self.client.adb_transport, "mdns-tls")
        self.reachable.assert_not_called()

    def test_fleet_exact_cache_lookup_precedes_wireless_scan_and_connect(self) -> None:
        host = RemoteHost("fixture", "tcp:192.0.2.41:5037")
        self.fleet_hosts.return_value = [host]
        self.fleet_exact.return_value = (host, AdbDevice(HARDWARE, "device", {}))
        self.assert_route(HARDWARE, "usb")
        self.assertEqual(self.client.server_socket, host.socket)
        self.fleet_exact.assert_called_once_with(HARDWARE, [host], expected_version=41)
        self.fleet_devices.assert_not_called()
        self.reachable.assert_not_called()

    def test_fleet_matches_remote_mdns_and_verifies_tcp_on_its_server(self) -> None:
        host = RemoteHost("fixture", "tcp:192.0.2.41:5037")
        wrong_host = RemoteHost("other-fixture", "tcp:192.0.2.42:5037")

        def shell_text(probe, serial, argv, *, timeout):
            self.assertIn(serial, {MDNS_SERIAL, TCP_ENDPOINT})
            self.assertEqual(argv, ["getprop", "ro.serialno"])
            self.assertEqual(timeout, 2)
            if probe.server_socket == host.socket:
                return HARDWARE
            self.assertEqual(probe.server_socket, wrong_host.socket)
            return "OTHER-FIXTURE"

        self.fleet_hosts.return_value = [wrong_host, host]
        for serial, kind in ((MDNS_SERIAL, "mdns-tls"), (TCP_ENDPOINT, "tcp")):
            with self.subTest(transport=kind):
                self.client.server_socket = None
                self.fleet_devices.return_value = [
                    (wrong_host, AdbDevice(TCP_ENDPOINT, "device", {})),
                    (host, AdbDevice(serial, "device", {})),
                ]
                with mock.patch.object(AdbClient, "shell_text", autospec=True, side_effect=shell_text) as prop:
                    self.assert_route(serial, kind)
                self.assertEqual(prop.call_count, 2)
                self.assertEqual(self.client.server_socket, host.socket)
                self.assertEqual(self.client.remote_host_id, host.id)
        self.reachable.assert_not_called()

    def test_unauthorized_usb_does_not_mask_authorized_wireless(self) -> None:
        self.devices = f"{HARDWARE} unauthorized\n{MDNS_SERIAL} device\n"
        self.serial_properties[MDNS_SERIAL] = HARDWARE
        self.assert_route(MDNS_SERIAL, "mdns-tls")

    def test_preserves_matching_unauthorized_routes(self) -> None:
        self.services = f"{INSTANCE} {TLS} {TLS_ENDPOINT}\n"
        for selector, serial, transport, endpoints in (
            (HARDWARE, HARDWARE, "usb", ()),
            (HARDWARE, MDNS_SERIAL, "mdns-tls", ()),
            (HARDWARE, TLS_ENDPOINT, "mdns-tls", ()),
            (HARDWARE, TCP_ENDPOINT, "tcp", (TCP_ENDPOINT,)),
            (TCP_ENDPOINT, TCP_ENDPOINT, "tcp", ()),
        ):
            with self.subTest(selector=selector, serial=serial):
                self.devices = f"{serial} unauthorized\n"
                # Only the TLS endpoint is advertised for the third case.
                self.reachable.return_value = False
                result = self.client.resolve_serial(selector, tcp_endpoints=endpoints)
                self.assertEqual((result.serial, result.state), (serial, "unauthorized"))
                self.assertEqual(self.client.adb_transport, transport)
        self.assertEqual(self.reads, [])

    def test_remote_unauthorized_is_preserved_but_does_not_preempt_local_connect(self) -> None:
        host = RemoteHost("fixture", "tcp:192.0.2.41:5037")
        self.fleet_hosts.return_value = [host]
        remote_device = AdbDevice(MDNS_SERIAL, "unauthorized", {})
        self.fleet_devices.return_value = [(host, remote_device)]
        self.assertEqual(self.client.resolve_serial(HARDWARE), remote_device)
        self.assertEqual(self.client.server_socket, host.socket)
        self.client.server_socket = None
        self.fleet_exact.return_value = (host, AdbDevice(HARDWARE, "unauthorized", {}))
        self.connect_results[TCP_ENDPOINT] = f"{TCP_ENDPOINT} device\n"
        self.serial_properties[TCP_ENDPOINT] = HARDWARE
        self.assert_route(TCP_ENDPOINT, "tcp", tcp_endpoints=(TCP_ENDPOINT,))
        self.assertIsNone(self.client.server_socket)

    def test_explicit_server_and_allow_connect_false_never_auto_connect(self) -> None:
        self.services = f"{INSTANCE} {TLS} {TLS_ENDPOINT}\n"
        self.assertIsNone(self.client.resolve_serial(
            HARDWARE, allow_connect=False, tcp_endpoints=(TCP_ENDPOINT,),
        ))
        self.client.explicit_server_socket = True
        self.assertIsNone(self.client.resolve_serial(HARDWARE, tcp_endpoints=(TCP_ENDPOINT,)))
        self.assertIsNone(self.client.resolve_serial(TCP_ENDPOINT))
        self.reachable.assert_not_called()
        self.assertNotIn(["mdns", "services"], [call.args[0] for call in self.run.call_args_list])

    def test_mdns_timeout_still_allows_configured_fallback(self) -> None:
        self.connect_results[TCP_ENDPOINT] = f"{TCP_ENDPOINT} device\n"
        self.serial_properties[TCP_ENDPOINT] = HARDWARE

        def run(argv, **kwargs):
            if argv == ["mdns", "services"]:
                raise subprocess.TimeoutExpired("adb", 2)
            return self.adb(argv, **kwargs)

        self.run.side_effect = run
        self.assert_route(TCP_ENDPOINT, "tcp", tcp_endpoints=(TCP_ENDPOINT,))


class InputIsolationTests(unittest.TestCase):
    def test_preflight_cannot_consume_parent_secret_stdin(self) -> None:
        program = """
import json, sys
from providers.adb import AdbClient
client = AdbClient(sys.executable)
child = ['-c', 'import sys; print(len(sys.stdin.buffer.read()))']
preflight = client.run(child)
secret = sys.stdin.buffer.read()
delivery = client.run(child, text=False, input_data=secret)
print(json.dumps([int(preflight.stdout), len(secret), int(delivery.stdout)]))
"""
        result = subprocess.run(
            [sys.executable, "-c", program],
            cwd=Path(__file__).resolve().parents[3],
            input=b"1234\n", capture_output=True, check=True,
        )
        self.assertEqual(json.loads(result.stdout), [0, 5, 5])


if __name__ == "__main__":
    unittest.main()
