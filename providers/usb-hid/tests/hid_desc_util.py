"""Helpers for HID report descriptor tests (not a test module).

``ble_report_map()`` compiles the real ``hid_report_map[]`` initializer from
firmware/ble_hid.c (with firmware/hid_report_desc.h) using the host C
compiler and returns its bytes; ``parse_descriptor()`` is a small HID
short-item parser that totals report bits per (kind, report id) and checks
collection nesting.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

FIRMWARE = Path(__file__).resolve().parent.parent / "firmware"
CC = shutil.which(os.environ.get("CC", "cc")) or shutil.which("gcc") or shutil.which("clang")

# Report IDs 1..3 (keyboard + LED output, relative mouse, consumer control)
# exactly as shipped in v0.5.0: 161 bytes. 0.6.0 must only append to them.
LEGACY_BLE_MAP_LEN = 161
LEGACY_BLE_MAP_SHA256 = "d42869f13b69a3c6f040d859dbe6333d3326eae983bee0e7b4ebd8926e91cf37"

REPORT_IDS = {"REPORT_ID_KEYBOARD": 1, "REPORT_ID_MOUSE": 2, "REPORT_ID_CONSUMER": 3,
              "REPORT_ID_TOUCH": 4, "REPORT_ID_GAMEPAD": 5}


def ble_report_map_source() -> str:
    text = (FIRMWARE / "ble_hid.c").read_text(encoding="utf-8")
    return re.search(r"hid_report_map\[\]\s*=\s*\{(.*?)\n\};", text, re.S).group(1)


def compile_bytes(initializer: str) -> list[int]:
    """Compile `static const uint8_t m[] = {initializer};` and return m."""
    if CC is None:
        raise RuntimeError("no host C compiler")
    defines = "\n".join(f"#define {k} {v}" for k, v in REPORT_IDS.items())
    src = (f'#include <stdio.h>\n#include <stdint.h>\n#include "hid_report_desc.h"\n{defines}\n'
           f"static const uint8_t m[] = {{{initializer}\n}};\n"
           'int main(void) { for (size_t i = 0; i < sizeof(m); i++) printf("%u ", m[i]); return 0; }\n')
    # Windows Defender / the loader can briefly lock a freshly executed helper
    # binary right as the temp dir exits.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        c_file, exe = Path(tmp) / "map.c", Path(tmp) / "map"
        c_file.write_text(src, encoding="utf-8")
        res = subprocess.run([CC, "-std=c11", "-Wall", "-Wextra", "-Werror", f"-I{FIRMWARE}", "-o", str(exe),
                              str(c_file)], capture_output=True, text=True)
        if res.returncode != 0:
            raise AssertionError(f"descriptor compile failed:\n{res.stderr}")
        out = subprocess.run([str(exe)], capture_output=True, text=True, check=True).stdout
    return [int(x) for x in out.split()]


def ble_report_map() -> list[int]:
    return compile_bytes(ble_report_map_source())


def parse_descriptor(desc: list[int]) -> dict:
    """Bits per ("in"|"out"|"feat", report id), plus collection checks.

    Returns {"bits": {...}, "collections": max depth, "usage_pages": [...],
    "app_usages": [(page, usage), ...]}; raises AssertionError on a
    truncated item or unbalanced collections."""
    bits: dict = {}
    size = count = rid = 0
    page = 0
    pending_usage = None
    depth = max_depth = 0
    app_usages = []
    pages = []
    i = 0
    while i < len(desc):
        prefix = desc[i]
        n = (0, 1, 2, 4)[prefix & 0x03]
        if i + 1 + n > len(desc):
            raise AssertionError(f"truncated item at byte {i}")
        data = int.from_bytes(bytes(desc[i + 1:i + 1 + n]), "little") if n else 0
        tag = prefix & 0xFC
        if tag == 0x04:      # Usage Page
            page = data
            pages.append(data)
        elif tag == 0x08:    # Usage
            pending_usage = data
        elif tag == 0x74:    # Report Size
            size = data
        elif tag == 0x94:    # Report Count
            count = data
        elif tag == 0x84:    # Report ID
            rid = data
        elif tag in (0x80, 0x90, 0xB0):  # Input, Output, Feature
            kind = {0x80: "in", 0x90: "out", 0xB0: "feat"}[tag]
            bits[(kind, rid)] = bits.get((kind, rid), 0) + size * count
        elif tag == 0xA0:    # Collection
            if data == 0x01:
                app_usages.append((page, pending_usage))
            depth += 1
            max_depth = max(max_depth, depth)
        elif tag == 0xC0:    # End Collection
            depth -= 1
            if depth < 0:
                raise AssertionError(f"End Collection without Collection at byte {i}")
        i += 1 + n
    if depth != 0:
        raise AssertionError(f"{depth} unclosed collection(s)")
    return {"bits": bits, "collections": max_depth, "usage_pages": pages, "app_usages": app_usages}
