"""Host-side tests for firmware/relay_client.c (WebSocket upgrade, RFC 6455
framing, request/reply JSON, reconnect state machine).

The real relay_client.c is compiled with the host C compiler against stub
lwIP/Pico headers (tests/firmware_host/) plus the Pico SDK's Mbed TLS SHA-1
and base64 sources, then driven through ctypes. The tests are skipped when no
C compiler or Pico SDK is available. No network or hardware is used.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROVIDER = HERE.parent
HARNESS = HERE / "firmware_host"
FIRMWARE = PROVIDER / "firmware"
SDK = Path(os.environ.get("PICO_SDK_PATH") or Path.home() / ".local" / "share" / "pico-sdk")
MBEDTLS = SDK / "lib" / "mbedtls"
CC = shutil.which(os.environ.get("CC", "cc")) or shutil.which("gcc") or shutil.which("clang")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
DEVICE_TOKEN = "device-token-0123456789abcdef"

_build_dir: tempfile.TemporaryDirectory | None = None
_lib_path: Path | None = None
_lib_counter = 0


def setUpModule() -> None:
    global _build_dir, _lib_path
    if os.name == "nt":
        raise unittest.SkipTest("host harness builds a POSIX shared library")
    if CC is None:
        raise unittest.SkipTest("no host C compiler")
    if not (MBEDTLS / "library" / "sha1.c").is_file():
        raise unittest.SkipTest(f"Pico SDK Mbed TLS not found under {SDK}")
    _build_dir = tempfile.TemporaryDirectory()
    _lib_path = Path(_build_dir.name) / "relay_harness.so"
    sources = [
        HARNESS / "harness.c",
        FIRMWARE / "relay_client.c",
        *(MBEDTLS / "library" / f for f in ("sha1.c", "base64.c", "platform_util.c",
                                             "constant_time.c", "platform.c")),
    ]
    cmd = [
        CC, "-shared", "-fPIC", "-O1", "-g", "-std=gnu11", "-Wall", "-Wextra",
        "-Wno-unused-parameter", "-Wno-unused-function",
        f"-I{HARNESS / 'stubs'}", f"-I{HARNESS}", f"-I{FIRMWARE}",
        f"-I{MBEDTLS / 'include'}", f"-I{MBEDTLS / 'library'}",
        '-DMBEDTLS_CONFIG_FILE="host_mbedtls_config.h"',
        "-o", str(_lib_path), *map(str, sources),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise AssertionError(f"harness build failed:\n{res.stderr}")
    own_warnings = [line for line in res.stderr.splitlines()
                    if "relay_client.c" in line and "warning" in line]
    if own_warnings:
        raise AssertionError("relay_client.c warnings:\n" + "\n".join(own_warnings))


def tearDownModule() -> None:
    if _build_dir is not None:
        _build_dir.cleanup()


def load_fresh_lib() -> ctypes.CDLL:
    """Load a private copy so relay_client.c's static state starts clean."""
    global _lib_counter
    _lib_counter += 1
    copy = _lib_path.with_name(f"relay_harness_{_lib_counter}.so")
    shutil.copyfile(_lib_path, copy)
    lib = ctypes.CDLL(str(copy))
    for name in ("t_state", "t_last_error", "t_sni", "t_last_method", "t_last_path", "t_last_body"):
        getattr(lib, name).restype = ctypes.c_char_p
    lib.t_feed.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t]
    lib.t_take_out.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    lib.t_take_out.restype = ctypes.c_size_t
    lib.t_tls_ca_len.restype = ctypes.c_size_t
    lib.t_advance_ms.argtypes = [ctypes.c_uint32]
    lib.t_set_custom_resp.argtypes = [ctypes.c_int, ctypes.c_char_p]
    return lib


def server_frame(opcode: int, payload: bytes, fin: bool = True, len_mode: str | None = None,
                 mask: bool = False) -> bytes:
    """Build a server->client frame (unmasked unless mask=True)."""
    b0 = (0x80 if fin else 0) | opcode
    n = len(payload)
    mbit = 0x80 if mask else 0
    if len_mode == "64" or n > 0xFFFF:
        hdr = bytes([b0, mbit | 127]) + struct.pack(">Q", n)
    elif len_mode == "16" or n >= 126:
        hdr = bytes([b0, mbit | 126]) + struct.pack(">H", n)
    else:
        hdr = bytes([b0, mbit | n])
    if mask:
        key = b"\x01\x02\x03\x04"
        payload = bytes(c ^ key[i % 4] for i, c in enumerate(payload))
        hdr += key
    return hdr + payload


def parse_client_frames(data: bytes) -> list[tuple[bool, int, bytes]]:
    """Parse client->server frames; every frame must be masked (RFC 6455 5.3)."""
    frames = []
    i = 0
    while i < len(data):
        b0, b1 = data[i], data[i + 1]
        i += 2
        assert b1 & 0x80, "client frame is not masked"
        n = b1 & 0x7F
        if n == 126:
            n = struct.unpack(">H", data[i:i + 2])[0]
            i += 2
        elif n == 127:
            n = struct.unpack(">Q", data[i:i + 8])[0]
            i += 8
        key = data[i:i + 4]
        i += 4
        payload = bytes(c ^ key[j % 4] for j, c in enumerate(data[i:i + n]))
        i += n
        frames.append((bool(b0 & 0x80), b0 & 0x0F, payload))
    return frames


class RelayHarness:
    def __init__(self, lib: ctypes.CDLL):
        self.lib = lib

    def take(self) -> bytes:
        buf = ctypes.create_string_buffer(1 << 16)
        n = self.lib.t_take_out(buf, len(buf))
        return buf.raw[:n]

    def feed(self, data: bytes, chunk: int = 0) -> None:
        self.lib.t_feed(data, len(data), chunk)

    def state(self) -> str:
        return self.lib.t_state().decode()

    def connect_tcp(self) -> None:
        self.lib.t_task(1)  # DNS (immediate answer)
        self.lib.t_task(1)  # TCP/TLS connect started
        assert self.state() == "connecting", self.state()
        assert self.lib.t_fire_connected(0) == 0  # handshake complete

    def upgrade_request(self) -> tuple[str, dict[str, str]]:
        raw = self.take().decode()
        head, _, rest = raw.partition("\r\n\r\n")
        assert rest == "", "unexpected bytes after the upgrade request"
        lines = head.split("\r\n")
        headers = {}
        for line in lines[1:]:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()
        return lines[0], headers

    def complete_upgrade(self, accept: str | None = None, extra: bytes = b"", chunk: int = 0) -> dict:
        _line, headers = self.upgrade_request()
        if accept is None:
            accept = base64.b64encode(
                hashlib.sha1((headers["sec-websocket-key"] + WS_GUID).encode()).digest()).decode()
        resp = ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode()
        self.feed(resp + extra, chunk)
        return headers

    def connect(self) -> None:
        self.connect_tcp()
        self.complete_upgrade()
        assert self.state() == "connected", self.state()

    def request(self, obj: dict | str, chunk: int = 0) -> list[dict]:
        text = obj if isinstance(obj, str) else json.dumps(obj, separators=(",", ":"))
        self.feed(server_frame(0x1, text.encode()), chunk)
        return [json.loads(p) for fin, op, p in parse_client_frames(self.take()) if op == 0x1]


class RelayClientHostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.lib = load_fresh_lib()
        self.h = RelayHarness(self.lib)

    # -- connection setup -------------------------------------------------
    def test_enabled_and_idle_without_wifi(self) -> None:
        self.assertEqual(self.lib.t_enabled(), 1)
        self.lib.t_task(0)
        self.assertEqual(self.h.state(), "idle")
        self.assertEqual(self.lib.t_connect_count(), 0)

    def test_tls_sni_and_pinned_ca(self) -> None:
        self.h.connect_tcp()
        self.assertEqual(self.lib.t_tls_new_count(), 1)
        self.assertEqual(self.lib.t_sni().decode(), "relay.example.test")
        self.assertEqual(self.lib.t_connect_port(), 8443)
        # Pinned ISRG Root X1 + X2 PEM, passed with its NUL terminator.
        self.assertGreater(self.lib.t_tls_ca_len(), 2500)

    def test_upgrade_request(self) -> None:
        self.h.connect_tcp()
        self.assertEqual(self.h.state(), "upgrading")
        line, headers = self.h.upgrade_request()
        self.assertEqual(line, "GET /pfx/ws/device/pico-test HTTP/1.1")
        self.assertEqual(headers["host"], "relay.example.test:8443")
        self.assertEqual(headers["upgrade"], "websocket")
        self.assertEqual(headers["connection"], "Upgrade")
        self.assertEqual(headers["sec-websocket-version"], "13")
        self.assertEqual(headers["authorization"], f"Bearer {DEVICE_TOKEN}")
        self.assertEqual(len(base64.b64decode(headers["sec-websocket-key"])), 16)

    def test_successful_upgrade_with_split_segments(self) -> None:
        self.h.connect_tcp()
        self.h.complete_upgrade(chunk=7)
        self.assertEqual(self.h.state(), "connected")
        self.assertEqual(self.lib.t_connected(), 1)

    def test_bad_accept_fails_and_backs_off(self) -> None:
        self.h.connect_tcp()
        self.h.complete_upgrade(accept="AAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        self.assertEqual(self.lib.t_connected(), 0)
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "backoff")
        self.assertIn("Sec-WebSocket-Accept", self.lib.t_last_error().decode())
        self.assertEqual(self.lib.t_closed_count(), 1)

    def test_401_upgrade_is_reported(self) -> None:
        self.h.connect_tcp()
        self.h.take()
        self.h.feed(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "backoff")
        self.assertIn("401", self.lib.t_last_error().decode())

    def test_frame_in_same_segment_as_upgrade_response(self) -> None:
        self.h.connect_tcp()
        req = json.dumps({"id": "a1", "method": "GET", "path": "/status"}).encode()
        self.h.complete_upgrade(extra=server_frame(0x1, req))
        replies = [json.loads(p) for _f, op, p in parse_client_frames(self.h.take()) if op == 1]
        self.assertEqual(replies, [{"id": "a1", "status": 200,
                                    "body": {"ok": True, "path": "/status", "body_len": 0}}])

    # -- request handling -------------------------------------------------
    def test_post_object_body_passed_raw(self) -> None:
        self.h.connect()
        replies = self.h.request({"id": "1f", "method": "POST", "path": "/kbd/type",
                                  "body": {"text": "hi \"there\"", "delay_ms": 8}})
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["id"], "1f")
        self.assertEqual(replies[0]["status"], 200)
        self.assertEqual(self.lib.t_last_method().decode(), "POST")
        self.assertEqual(self.lib.t_last_path().decode(), "/kbd/type")
        self.assertEqual(json.loads(self.lib.t_last_body()), {"text": "hi \"there\"", "delay_ms": 8})
        self.assertEqual(self.lib.t_last_auth(), 1)

    def test_get_without_body(self) -> None:
        self.h.connect()
        replies = self.h.request({"id": "20", "method": "GET", "path": "/status"})
        self.assertEqual(replies[0]["body"]["body_len"], 0)
        self.assertEqual(self.lib.t_last_body(), b"")

    def test_string_body_is_decoded(self) -> None:
        self.h.connect()
        self.h.request({"id": "s", "method": "POST", "path": "/kbd/type", "body": "plain\ntext é"})
        self.assertEqual(self.lib.t_last_body().decode(), "plain\ntext é")
        self.h.request('{"id":"u","method":"POST","path":"/x","body":"\\u0041\\u00e9\\""}')
        self.assertEqual(self.lib.t_last_body().decode(), "Aé\"")

    def test_ota_raw_body_keeps_duplicates_and_rejects_nul(self) -> None:
        self.h.connect()
        body = '{"offset":0,"offset":1,"data":"' + "A" * 5464 + '"}'
        self.h.request({"id": "ota", "method": "POST", "path": "/ota/chunk", "body": body})
        self.assertEqual(self.lib.t_last_body().decode(), body)
        count = self.lib.t_dispatch_count()
        replies = self.h.request({"id": "nul", "method": "POST", "path": "/ota/abort", "body": "{}\0junk"})
        self.assertEqual(replies, [{"id": "nul", "status": 400, "body": {"ok": False, "error": "NUL byte in body"}}])
        self.assertEqual(self.lib.t_dispatch_count(), count)

    def test_led_raw_body_keeps_duplicates_and_string_wrapped_json(self) -> None:
        self.h.connect()
        dup = '{"mode":"off","mode":"on"}'
        self.h.request({"id": "led1", "method": "POST", "path": "/led", "body": dup})
        self.assertEqual(self.lib.t_last_path().decode(), "/led")
        self.assertEqual(self.lib.t_last_body().decode(), dup)
        wrapped = '"{\\"mode\\":\\"off\\"}"'
        self.h.request({"id": "led2", "method": "POST", "path": "/led", "body": wrapped})
        self.assertEqual(self.lib.t_last_body().decode(), wrapped)
        count = self.lib.t_dispatch_count()
        replies = self.h.request({"id": "led-nul", "method": "POST", "path": "/led", "body": '{"mode":"off"}\0'})
        self.assertEqual(replies, [{"id": "led-nul", "status": 400, "body": {"ok": False, "error": "NUL byte in body"}}])
        self.assertEqual(self.lib.t_dispatch_count(), count)

    def test_status_and_id_echo(self) -> None:
        self.h.connect()
        replies = self.h.request('{"id":"q\\"x","method":"GET","path":"/missing"}')
        self.assertEqual(replies, [{"id": "q\"x", "status": 404,
                                    "body": {"ok": False, "error": "not found"}}])

    def test_nested_id_key_in_body_does_not_confuse_parser(self) -> None:
        self.h.connect()
        replies = self.h.request('{"body":{"id":"inner","path":"/nope"},"id":"outer",'
                                 '"method":"POST","path":"/kbd/key"}')
        self.assertEqual(replies[0]["id"], "outer")
        self.assertEqual(self.lib.t_last_path().decode(), "/kbd/key")

    def test_malformed_request_with_id_gets_400(self) -> None:
        self.h.connect()
        replies = self.h.request('{"id":"m1","method":"GET"}')
        self.assertEqual(replies[0]["status"], 400)
        count = self.lib.t_dispatch_count()
        self.assertEqual(self.h.request("not json"), [])
        self.assertEqual(self.lib.t_dispatch_count(), count)
        self.assertEqual(self.h.state(), "connected")

    def test_16bit_length_and_pbuf_chain(self) -> None:
        self.h.connect()
        text = "x" * 400
        replies = self.h.request({"id": "big", "method": "POST", "path": "/kbd/type",
                                  "body": {"text": text}}, chunk=13)
        self.assertEqual(replies[0]["id"], "big")
        self.assertEqual(json.loads(self.lib.t_last_body())["text"], text)

    def test_64bit_length_small_payload(self) -> None:
        self.h.connect()
        payload = json.dumps({"id": "l64", "method": "GET", "path": "/status"}).encode()
        self.h.feed(server_frame(0x1, payload, len_mode="64"))
        frames = parse_client_frames(self.h.take())
        self.assertEqual(json.loads(frames[0][2])["id"], "l64")

    def test_fragmented_message_with_interleaved_ping(self) -> None:
        self.h.connect()
        msg = json.dumps({"id": "frag", "method": "GET", "path": "/status"}).encode()
        data = (server_frame(0x1, msg[:10], fin=False) + server_frame(0x9, b"pp")
                + server_frame(0x0, msg[10:20], fin=False) + server_frame(0x0, msg[20:]))
        self.h.feed(data, chunk=5)
        frames = parse_client_frames(self.h.take())
        self.assertEqual(frames[0], (True, 0xA, b"pp"))
        self.assertEqual(json.loads(frames[1][2])["id"], "frag")

    def test_8kb_batch_body_passes_intact(self) -> None:
        self.h.connect()
        steps = [{"op": "type", "text": "z" * 100, "delay_ms": 4} for _ in range(64)]
        body = {"transport": "auto", "steps": steps}
        raw = json.dumps(body, separators=(",", ":"))
        self.assertGreaterEqual(len(raw), 8192)
        replies = self.h.request({"id": "batch", "method": "POST", "path": "/batch", "body": body}, chunk=1460)
        self.assertEqual(replies[0]["status"], 200)
        self.assertEqual(replies[0]["body"]["body_len"], len(raw))
        self.assertEqual(json.loads(self.lib.t_last_body()), body)

    def test_oversized_message_replies_413_and_stays_connected(self) -> None:
        self.h.connect()
        replies = self.h.request({"id": "huge", "method": "POST", "path": "/kbd/type",
                                  "body": {"text": "y" * 11000}})
        self.assertEqual(replies, [{"id": "huge", "status": 413,
                                    "body": {"ok": False, "error": "request too large"}}])
        self.assertEqual(self.lib.t_dispatch_count(), 0)
        replies = self.h.request({"id": "after", "method": "GET", "path": "/status"})
        self.assertEqual(replies[0]["id"], "after")

    def test_reply_frames_are_masked_with_varying_keys(self) -> None:
        self.h.connect()
        self.h.feed(server_frame(0x1, b'{"id":"1","method":"GET","path":"/status"}')
                    + server_frame(0x1, b'{"id":"2","method":"GET","path":"/status"}'))
        raw = self.h.take()
        frames = parse_client_frames(raw)  # asserts the MASK bit
        self.assertEqual([json.loads(p)["id"] for _f, _o, p in frames], ["1", "2"])
        first_key = raw[2:6]
        second_start = 2 + 4 + len(frames[0][2]) + (2 if len(frames[0][2]) >= 126 else 0)
        self.assertNotEqual(first_key, raw[second_start + 2:second_start + 6])

    def test_queued_output_flushes_when_sndbuf_frees(self) -> None:
        self.h.connect()
        self.lib.t_set_sndbuf(0)
        self.h.feed(server_frame(0x1, b'{"id":"w","method":"GET","path":"/status"}'))
        self.assertEqual(self.h.take(), b"")
        self.lib.t_set_sndbuf(8192)
        self.lib.t_poll()
        frames = parse_client_frames(self.h.take())
        self.assertEqual(json.loads(frames[0][2])["id"], "w")

    # -- control frames and lifecycle --------------------------------------
    def test_ping_gets_masked_pong_echo(self) -> None:
        self.h.connect()
        self.h.feed(server_frame(0x9, b"hello"))
        self.assertEqual(parse_client_frames(self.h.take()), [(True, 0xA, b"hello")])
        self.h.feed(server_frame(0x9, b""))
        self.assertEqual(parse_client_frames(self.h.take()), [(True, 0xA, b"")])
        self.h.feed(server_frame(0xA, b"ignored"))
        self.assertEqual(self.h.take(), b"")

    def test_close_frame_echoes_and_reconnects_with_backoff(self) -> None:
        self.h.connect()
        self.h.feed(server_frame(0x8, struct.pack(">H", 4000) + b"replaced"))
        self.assertEqual(parse_client_frames(self.h.take()), [(True, 0x8, struct.pack(">H", 4000))])
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "backoff")
        self.assertEqual(self.lib.t_connected(), 0)
        self.lib.t_advance_ms(1500)
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "backoff")  # minimum backoff is 2 s
        self.lib.t_advance_ms(1100)
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "idle")
        self.h.connect()
        self.assertEqual(self.lib.t_connect_count(), 2)

    def test_backoff_grows_and_caps(self) -> None:
        delays = []
        self.lib.t_set_dns_mode(2)  # DNS fails immediately
        for _ in range(7):
            self.lib.t_task(1)
            self.assertEqual(self.h.state(), "backoff")
            waited = 0
            while self.h.state() == "backoff":
                self.lib.t_advance_ms(100)
                waited += 100
                self.lib.t_task(1)
            delays.append(waited)
        self.assertTrue(2000 <= delays[0] <= 2600, delays)
        self.assertTrue(delays[1] >= 4000, delays)
        self.assertTrue(all(d <= 30100 for d in delays), delays)
        self.assertGreaterEqual(delays[-1], 29900)

    def test_async_dns_and_timeout(self) -> None:
        self.lib.t_set_dns_mode(1)
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "resolving")
        self.lib.t_dns_answer(1)
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "connecting")
        self.lib.t_advance_ms(20100)
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "backoff")
        self.assertIn("timeout", self.lib.t_last_error().decode())

    def test_idle_timeout_reconnects(self) -> None:
        self.h.connect()
        self.lib.t_advance_ms(60000)
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "connected")
        self.lib.t_advance_ms(6000)
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "backoff")
        self.assertEqual(self.lib.t_last_error().decode(), "idle timeout")

    def test_masked_server_frame_is_protocol_error(self) -> None:
        self.h.connect()
        self.h.feed(server_frame(0x1, b'{"id":"x"}', mask=True))
        self.assertEqual(self.lib.t_connected(), 0)
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "backoff")

    def test_remote_close_and_tcp_error(self) -> None:
        self.h.connect()
        self.lib.t_remote_close()
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "backoff")
        self.lib.t_advance_ms(3000)
        self.lib.t_task(1)
        self.h.connect()
        self.lib.t_error(-13)
        self.lib.t_task(1)
        self.assertEqual(self.h.state(), "backoff")

    def test_wifi_drop_tears_down(self) -> None:
        self.h.connect()
        self.lib.t_task(0)
        self.assertEqual(self.lib.t_connected(), 0)
        self.assertNotEqual(self.h.state(), "connected")

    def test_16_max_length_ble_slots_reply_fits_relay_buffer(self) -> None:
        self.h.connect()
        slots = [
            {"slot": i, "name": f"slot-{i:02d}-" + ("z" * 23), "paired": True, "active": i == 15,
             "addr": f"c{i % 10}:aa:bb:cc:dd:{i:02x}"}
            for i in range(16)
        ]
        self.assertTrue(all(len(s["name"]) == 31 for s in slots))
        payload = json.dumps({
            "ok": True, "enabled": True, "active_slot": 15, "connected": False,
            "pairing": True, "pairing_remaining_s": 300, "state": "advertising",
            "error": "firmware image overlaps slot flash sector",
            "adv_mode": "undirected", "last_connected_ms": 4294967295,
            "last_disconnect_reason": 255, "connect_count": 4294967295, "slots": slots,
        }, separators=(",", ":")) + "\n"
        self.assertGreater(len(payload), 1536)
        self.lib.t_set_custom_resp(200, payload.encode())
        req = json.dumps({"id": "slots-16", "method": "GET", "path": "/ble/slots"}).encode()
        self.h.feed(server_frame(0x1, req))
        frames = parse_client_frames(self.h.take())
        self.assertEqual(len(frames), 1)
        fin, op, raw = frames[0]
        self.assertEqual((fin, op), (True, 0x1))
        reply = json.loads(raw.decode())
        self.assertEqual((reply["id"], reply["status"]), ("slots-16", 200))
        self.assertEqual(len(reply["body"]["slots"]), 16)
        self.assertEqual(reply["body"]["slots"][15]["name"], slots[15]["name"])


if __name__ == "__main__":
    unittest.main()
