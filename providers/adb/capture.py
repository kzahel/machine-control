"""Raw ADB screen capture with local PNG encoding and blank-frame detection.

`screencap -p` asks the device to encode a PNG, which makes a cheap local
blank-frame check impossible without a full PNG decoder. Capturing the raw
framebuffer instead lets the controller decide whether every pixel is black,
then encode an ordinary RGBA PNG with the standard library only.
"""

from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import Any, Sequence
import zlib


# android.graphics.PixelFormat / HAL_PIXEL_FORMAT values with four bytes per
# pixel. Other formats fall back to device-side PNG encoding.
RGBA_8888 = 1
RGBX_8888 = 2
BGRA_8888 = 5
FOUR_BYTE_FORMATS = {RGBA_8888, RGBX_8888, BGRA_8888}

# A frame is blank when fewer than BLANK_LIT_FRACTION of its pixels carry a
# color channel above BLANK_LEVEL. Exact zero is too strict: a blanked Quest
# compositor still emits a handful of level-1 dither values.
BLANK_LEVEL = 16
BLANK_LIT_FRACTION = 1e-4
_DARK_BYTES = bytes(range(BLANK_LEVEL + 1))


class CaptureError(RuntimeError):
    """The device returned no usable display image."""


@dataclass(frozen=True)
class Capture:
    png: bytes
    width: int | None
    height: int | None
    pixel_format: int | None
    # None means the route could not analyze pixels (device-encoded PNG).
    all_black: bool | None
    route: str
    # Lit color-channel values per pixel; None when not analyzed.
    lit_fraction: float | None = None


def parse_raw_header(data: bytes) -> tuple[int, int, int, int]:
    """Return width, height, format, and header length of a raw screencap.

    Android 12 and later prepend a 16-byte header (width, height, format,
    dataspace); older releases use 12 bytes. Choose the layout whose declared
    size matches the payload exactly.
    """

    if len(data) < 12:
        raise CaptureError("raw screen capture is too short to contain a header")
    width, height, pixel_format = struct.unpack_from("<III", data, 0)
    if width <= 0 or height <= 0:
        raise CaptureError("raw screen capture reported an empty display")
    if pixel_format not in FOUR_BYTE_FORMATS:
        raise CaptureError(f"unsupported raw screen capture format {pixel_format}")
    pixels = width * height * 4
    for header in (16, 12):
        if len(data) == header + pixels:
            return width, height, pixel_format, header
    raise CaptureError(
        "raw screen capture size does not match its header "
        f"({len(data)} bytes for {width}x{height})"
    )


def lit_fraction(pixels: bytes) -> float:
    """Return lit RGB channel values (above BLANK_LEVEL) per 4-byte pixel.

    Alpha is ignored: an opaque black frame is still black.
    """

    count = len(pixels) // 4
    if count == 0:
        return 0.0
    view = memoryview(pixels)
    lit = sum(
        len(bytes(view[channel::4]).translate(None, _DARK_BYTES))
        for channel in range(3)
    )
    return lit / count


def is_blank(pixels: bytes) -> bool:
    return lit_fraction(pixels) < BLANK_LIT_FRACTION


def encode_png(width: int, height: int, rgba: bytes, *, level: int = 6) -> bytes:
    stride = width * 4
    if len(rgba) != stride * height:
        raise CaptureError("pixel buffer does not match the image dimensions")
    rows = bytearray()
    view = memoryview(rgba)
    for row in range(height):
        rows.append(0)
        rows += view[row * stride : (row + 1) * stride]

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows), level))
        + chunk(b"IEND", b"")
    )


def to_rgba(pixel_format: int, pixels: bytes) -> bytes:
    if pixel_format == RGBA_8888:
        return pixels
    converted = bytearray(pixels)
    if pixel_format == RGBX_8888:
        converted[3::4] = b"\xff" * (len(converted) // 4)
    elif pixel_format == BGRA_8888:
        converted[0::4] = pixels[2::4]
        converted[2::4] = pixels[0::4]
    return bytes(converted)


def decode_raw_capture(data: bytes) -> Capture:
    width, height, pixel_format, header = parse_raw_header(data)
    pixels = data[header:]
    fraction = lit_fraction(pixels)
    return Capture(
        png=encode_png(width, height, to_rgba(pixel_format, pixels)),
        width=width,
        height=height,
        pixel_format=pixel_format,
        all_black=fraction < BLANK_LIT_FRACTION,
        route="screencap-raw",
        lit_fraction=fraction,
    )


def png_dimensions(png: bytes) -> tuple[int | None, int | None]:
    if png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
        return None, None
    width, height = struct.unpack_from(">II", png, 16)
    return width, height


def capture_screen(
    client: Any,
    serial: str,
    *,
    display_id: str | None = None,
    timeout: float | None = 60,
) -> Capture:
    """Capture one display, preferring raw pixels for blank-frame analysis.

    `client` is a providers.adb AdbClient (or compatible test double).
    """

    display: Sequence[str] = ["-d", display_id] if display_id else []
    raw = client.run(
        ["exec-out", "screencap", *display],
        serial=serial,
        check=False,
        text=False,
        timeout=timeout,
    )
    data = bytes(raw.stdout or b"")
    if raw.returncode == 0 and data:
        try:
            return decode_raw_capture(data)
        except CaptureError:
            pass
    encoded = client.run(
        ["exec-out", "screencap", "-p", *display],
        serial=serial,
        check=False,
        text=False,
        timeout=timeout,
    )
    png = bytes(encoded.stdout or b"")
    if encoded.returncode != 0 or not png:
        raise CaptureError(
            "the device returned an empty screen capture; its display is "
            "probably asleep or off"
        )
    width, height = png_dimensions(png)
    if width is None:
        raise CaptureError("the device screen capture is not a PNG image")
    return Capture(
        png=png,
        width=width,
        height=height,
        pixel_format=None,
        all_black=None,
        route="screencap-png",
    )
