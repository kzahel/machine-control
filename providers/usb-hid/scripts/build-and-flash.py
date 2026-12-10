#!/usr/bin/env python3
"""Generate the gitignored config header from a local secrets file, build the
Pico 2 W wireless HID firmware, and flash it via picotool.

The secrets file defaults to $USB_HID_SECRETS_FILE, then
~/.secrets/wireless-hid-dongle.json. Its values are written only to
firmware/build/generated/generated_config.h (mode 0600, gitignored) and are
never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
FIRMWARE_DIR = PROJECT_DIR / "firmware"
BUILD_DIR = FIRMWARE_DIR / "build"
GEN_HEADER = BUILD_DIR / "generated" / "generated_config.h"
UF2_PATH = BUILD_DIR / "pico_wireless_hid.uf2"

DEFAULT_SECRETS = Path(
    os.path.expanduser(os.environ.get("USB_HID_SECRETS_FILE") or "~/.secrets/wireless-hid-dongle.json")
)
DEFAULT_SDK = Path.home() / ".local" / "share" / "pico-sdk"
TOOLCHAIN_GLOB = "arm-gnu-toolchain-14.3.rel1-*-arm-none-eabi"


def find_default_toolchain() -> Path | None:
    """Return the official Arm GNU Toolchain 14.3.rel1 under ~/.local/share, if any."""
    base = Path.home() / ".local" / "share"
    if not base.is_dir():
        return None
    matches = sorted(p for p in base.glob(TOOLCHAIN_GLOB) if p.is_dir())
    return matches[0] if matches else None

COUNTRY_MAP = {
    "WORLDWIDE": "CYW43_COUNTRY_WORLDWIDE",
    "CH": "CYW43_COUNTRY_SWITZERLAND",
    "US": "CYW43_COUNTRY_USA",
    "GB": "CYW43_COUNTRY_UK",
    "UK": "CYW43_COUNTRY_UK",
    "DE": "CYW43_COUNTRY_GERMANY",
    "FR": "CYW43_COUNTRY_FRANCE",
    "AT": "CYW43_COUNTRY_AUSTRIA",
    "IT": "CYW43_COUNTRY_ITALY",
    "PL": "CYW43_COUNTRY_POLAND",
}


def c_escape(s: str) -> str:
    out = []
    for ch in s:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        else:
            out.append(ch)
    return "".join(out)


def parse_u16(val, default: int) -> int:
    if val is None:
        return default
    if isinstance(val, int):
        return val & 0xFFFF
    return int(str(val), 0) & 0xFFFF


def write_generated_header(cfg: dict) -> None:
    hostname = cfg.get("hostname", "pico-hid")
    port = int(cfg.get("port", 80))
    token = cfg.get("token", "")
    country_key = str(cfg.get("country", "WORLDWIDE")).upper()
    country_macro = COUNTRY_MAP.get(country_key, "CYW43_COUNTRY_WORLDWIDE")
    usb_vid = parse_u16(cfg.get("usb_vid"), 0x2E8A)
    usb_pid = parse_u16(cfg.get("usb_pid"), 0x4010)
    usb_manufacturer = cfg.get("usb_manufacturer", "MachineControl")
    usb_product = cfg.get("usb_product", "Wireless HID Dongle")
    networks = [n for n in cfg.get("networks", []) if n.get("ssid")]

    lines = [
        "#pragma once",
        "// Auto-generated locally inside gitignored firmware/build/generated/. Do NOT commit.",
        '#include "pico/cyw43_arch.h"',
        "",
        f'#define HID_HOSTNAME "{c_escape(hostname)}"',
        f"#define HID_HTTP_PORT {port}",
        f'#define HID_API_TOKEN "{c_escape(token)}"',
        f"#define HID_WIFI_COUNTRY {country_macro}",
        f"#define HID_USB_VID 0x{usb_vid:04X}",
        f"#define HID_USB_PID 0x{usb_pid:04X}",
        f'#define HID_USB_MANUFACTURER "{c_escape(usb_manufacturer)}"',
        f'#define HID_USB_PRODUCT "{c_escape(usb_product)}"',
        "",
        "typedef struct {",
        "    const char *ssid;",
        "    const char *password;",
        "} wifi_cred_t;",
        "",
        "static const wifi_cred_t HID_WIFI_NETWORKS[] = {",
    ]
    for net in networks:
        lines.append(f'    {{"{c_escape(net["ssid"])}", "{c_escape(net.get("password", ""))}"}},')
    if not networks:
        lines.append('    {"", ""},')
    lines += [
        "};",
        f"#define HID_WIFI_NETWORK_COUNT {len(networks)}",
        "",
    ]

    GEN_HEADER.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(GEN_HEADER, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.chmod(GEN_HEADER, 0o600)


def trigger_wifi_bootsel(cfg: dict, host_override: str | None) -> bool:
    host = host_override or f"{cfg.get('hostname', 'pico-hid')}.local"
    port = int(cfg.get("port", 80))
    token = cfg.get("token", "")
    url = f"http://{host}:{port}/reboot/bootsel"
    req = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Build and flash Pico 2 W wireless HID firmware")
    ap.add_argument("--secrets", type=Path, default=DEFAULT_SECRETS)
    ap.add_argument("--build-only", action="store_true", help="Build UF2 without flashing")
    ap.add_argument("--dummy-build", action="store_true", help="Build with dummy placeholder config (compile check)")
    ap.add_argument("--clean", action="store_true", help="Remove firmware/build before configuring")
    ap.add_argument("--host", default=None, help="Host/IP if triggering reboot-to-BOOTSEL over Wi-Fi")
    args = ap.parse_args()

    if args.dummy_build:
        cfg = {
            "hostname": "pico-hid",
            "port": 80,
            "country": "WORLDWIDE",
            "token": "dummy-build-token",
            "networks": [{"ssid": "ExampleWiFi", "password": "ExamplePassword"}],
        }
        args.build_only = True
    else:
        if not args.secrets.exists():
            print(f"ERROR: secrets file not found: {args.secrets}", file=sys.stderr)
            print("Run scripts/init-secrets.py first.", file=sys.stderr)
            return 1
        cfg = json.loads(args.secrets.read_text(encoding="utf-8"))
        if not cfg.get("token"):
            print("ERROR: missing 'token' in secrets file.", file=sys.stderr)
            return 1
        populated = [n for n in cfg.get("networks", []) if n.get("ssid") and n.get("password")]
        if not populated:
            print("WARNING: no networks with non-empty passwords found in secrets file.", file=sys.stderr)

    if args.clean and BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)

    write_generated_header(cfg)

    env = os.environ.copy()
    env.setdefault("PICO_SDK_PATH", str(DEFAULT_SDK))
    toolchain = find_default_toolchain()
    if toolchain is not None:
        env.setdefault("PICO_TOOLCHAIN_PATH", str(toolchain))

    if not (BUILD_DIR / "build.ninja").exists():
        subprocess.run(
            ["cmake", "-G", "Ninja", "-B", str(BUILD_DIR), "-S", str(FIRMWARE_DIR), "-DPICO_BOARD=pico2_w"],
            env=env,
            check=True,
        )

    subprocess.run(["cmake", "--build", str(BUILD_DIR)], env=env, check=True)
    print(f"Built: {UF2_PATH} ({UF2_PATH.stat().st_size // 1024} KB)")

    if args.build_only:
        return 0

    # Try picotool directly first (works in BOOTSEL or while USB-serial smoke test is running)
    load_cmd = ["picotool", "load", "-f", "-v", "-x", str(UF2_PATH)]
    res = subprocess.run(load_cmd)
    if res.returncode == 0:
        return 0

    # Fallback: ask running HID firmware over Wi-Fi to reboot into BOOTSEL, then flash
    print("No BOOTSEL/USB-serial Pico found; trying Wi-Fi POST /reboot/bootsel...", file=sys.stderr)
    if trigger_wifi_bootsel(cfg, args.host):
        print("Wi-Fi reboot-to-BOOTSEL accepted; waiting for RP2350 USB bootloader...", file=sys.stderr)
        time.sleep(2.0)
        res = subprocess.run(["picotool", "load", "-v", "-x", str(UF2_PATH)])
        return res.returncode

    print("ERROR: Could not enter BOOTSEL automatically. Unplug, hold BOOTSEL, replug, and re-run.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
