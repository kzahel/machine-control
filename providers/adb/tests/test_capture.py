from __future__ import annotations

import struct
import subprocess
import unittest
from unittest import mock
import zlib

from providers.adb import (
    CaptureError,
    capture_screen,
    parse_resolved_component,
    run_bounded_shell,
)
from providers.adb.capture import decode_raw_capture, parse_raw_header
from providers.adb.client import bounded_shell_argv


def raw(width: int, height: int, pixel: bytes, *, header: int = 16, fmt: int = 1) -> bytes:
    prefix = struct.pack("<III", width, height, fmt)
    if header == 16:
        prefix += struct.pack("<I", 0)
    return prefix + pixel * (width * height)


def png_pixels(png: bytes) -> tuple[int, int, bytes]:
    self_width, self_height = struct.unpack_from(">II", png, 16)
    position, data = 8, b""
    while position < len(png):
        (length,) = struct.unpack_from(">I", png, position)
        kind = png[position + 4 : position + 8]
        if kind == b"IDAT":
            data += png[position + 8 : position + 8 + length]
        position += 12 + length
    rows = zlib.decompress(data)
    stride = self_width * 4 + 1
    pixels = b"".join(
        rows[row * stride + 1 : (row + 1) * stride] for row in range(self_height)
    )
    return self_width, self_height, pixels


class RawCaptureTests(unittest.TestCase):
    def test_detects_black_and_encodes_png(self) -> None:
        capture = decode_raw_capture(raw(3, 2, b"\x00\x00\x00\xff"))
        self.assertTrue(capture.all_black)
        self.assertEqual((capture.width, capture.height), (3, 2))
        width, height, pixels = png_pixels(capture.png)
        self.assertEqual((width, height), (3, 2))
        self.assertEqual(pixels, b"\x00\x00\x00\xff" * 6)

    def test_dither_is_black_but_visible_content_is_not(self) -> None:
        dither = bytearray(raw(100, 100, b"\x00\x00\x00\xff", header=12))
        dither[12 + 4 * 5 + 2] = 1
        dither[12 + 4 * 50 + 1] = 16
        self.assertTrue(decode_raw_capture(bytes(dither)).all_black)
        lit = bytearray(dither)
        lit[12 + 4 * 70 + 0] = 17
        capture = decode_raw_capture(bytes(lit))
        self.assertFalse(capture.all_black)
        self.assertAlmostEqual(capture.lit_fraction, 1 / 10000)

    def test_bgra_and_rgbx_are_converted(self) -> None:
        bgra = decode_raw_capture(raw(1, 1, b"\x01\x02\x03\x04", fmt=5))
        self.assertEqual(png_pixels(bgra.png)[2], b"\x03\x02\x01\x04")
        rgbx = decode_raw_capture(raw(1, 1, b"\x01\x02\x03\x00", fmt=2))
        self.assertEqual(png_pixels(rgbx.png)[2], b"\x01\x02\x03\xff")

    def test_rejects_mismatched_or_unsupported_frames(self) -> None:
        with self.assertRaises(CaptureError):
            parse_raw_header(raw(2, 2, b"\x00\x00\x00\xff")[:-1])
        with self.assertRaises(CaptureError):
            parse_raw_header(raw(2, 2, b"\x00\x00", fmt=4))

    def test_falls_back_to_device_png_without_analysis(self) -> None:
        png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(
            ">IIBBBBB", 5, 4, 8, 6, 0, 0, 0
        )
        client = mock.Mock()
        client.run.side_effect = [
            subprocess.CompletedProcess([], 0, b"garbage", b""),
            subprocess.CompletedProcess([], 0, png, b""),
        ]
        capture = capture_screen(client, "SERIAL", display_id="42")
        self.assertIsNone(capture.all_black)
        self.assertEqual((capture.width, capture.height), (5, 4))
        self.assertEqual(
            client.run.call_args_list[1].args[0],
            ["exec-out", "screencap", "-p", "-d", "42"],
        )

    def test_empty_capture_is_an_error(self) -> None:
        client = mock.Mock()
        client.run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
        with self.assertRaisesRegex(CaptureError, "asleep"):
            capture_screen(client, "SERIAL")

    def test_remote_capture_uses_gzip_raw_and_extended_timeout(self) -> None:
        frame = raw(4, 3, b"\x20\x40\x60\xff")
        compressor = zlib.compressobj(level=1, wbits=16 + zlib.MAX_WBITS)
        gz = compressor.compress(frame) + compressor.flush()
        client = mock.Mock(server_socket="tcp:100.64.0.10:5037")
        client.run.return_value = subprocess.CompletedProcess([], 0, gz, b"")

        capture = capture_screen(client, "SERIAL", display_id="42")
        self.assertEqual(capture.route, "screencap-raw-gzip")
        self.assertFalse(capture.all_black)
        self.assertEqual((capture.width, capture.height), (4, 3))
        call = client.run.call_args
        self.assertEqual(call.args[0], ["exec-out", "screencap -d 42 | gzip -1"])
        self.assertEqual(call.kwargs["timeout"], 120.0)

    def test_tcp_serial_falls_back_to_device_png_when_gzip_fails(self) -> None:
        png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(
            ">IIBBBBB", 5, 4, 8, 6, 0, 0, 0
        )
        client = mock.Mock(server_socket=None)
        client.run.side_effect = [
            subprocess.CompletedProcess([], 127, b"", b"gzip: not found"),
            subprocess.CompletedProcess([], 0, png, b""),
        ]

        capture = capture_screen(client, "192.168.1.50:5555")
        self.assertEqual(capture.route, "screencap-png")
        self.assertEqual(
            client.run.call_args_list[0].args[0],
            ["exec-out", "screencap | gzip -1"],
        )
        self.assertEqual(
            client.run.call_args_list[1].args[0],
            ["exec-out", "screencap", "-p"],
        )

    def test_timeout_becomes_capture_error(self) -> None:
        client = mock.Mock(server_socket="tcp:100.64.0.10:5037")
        client.run.side_effect = subprocess.TimeoutExpired(["adb"], 120)
        with self.assertRaisesRegex(CaptureError, "timed out"):
            capture_screen(client, "SERIAL")


class LaunchAndShellTests(unittest.TestCase):
    def test_parses_resolved_component(self) -> None:
        self.assertEqual(
            parse_resolved_component(
                "priority=0 preferredOrder=0\ncom.example/android.app.NativeActivity\n"
            ),
            "com.example/android.app.NativeActivity",
        )
        self.assertIsNone(parse_resolved_component("No activity found\n"))

    def test_bounded_shell_quotes_one_script(self) -> None:
        self.assertEqual(
            bounded_shell_argv(["echo", "a;", "sleep", "9"], 1.5),
            ["timeout", "-k", "2", "1.5", "sh", "-c", "'echo a; sleep 9'"],
        )
        with self.assertRaises(ValueError):
            bounded_shell_argv(["true"], 0)

    def test_controller_deadline_maps_to_124(self) -> None:
        client = mock.Mock()
        client.shell.side_effect = subprocess.TimeoutExpired(["adb"], 1)
        result = run_bounded_shell(client, "SERIAL", ["sleep", "60"], 1)
        self.assertEqual(result.returncode, 124)


if __name__ == "__main__":
    unittest.main()
