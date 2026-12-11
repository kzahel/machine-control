#!/usr/bin/env python3
"""Generate the gitignored config header from a local secrets file, build the
Pico 2 W wireless HID firmware, and flash it via picotool.

The secrets file defaults to $USB_HID_SECRETS_FILE, then
~/.secrets/wireless-hid-dongle.json. Its values are written only to
firmware/build/generated/generated_config.h (mode 0600, gitignored) and are
never printed.

Optional relay fields (see relay/README.md): ``relay_url`` (https://host[:port]
[/prefix]), ``device_id`` (default: ``hostname``, then ``pico-hid-1``),
``relay_device_token`` (or ``device_token``, default ``token``),
``relay_client_token`` (or ``client_token``, default ``token``; used only by
hidctl and the BOOTSEL fallback), and ``relay_ca_pem`` / ``relay_ca_file`` to
replace the pinned ISRG roots.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hidctl  # noqa: E402  (shared relay URL/token helpers)

PROJECT_DIR = Path(__file__).resolve().parent.parent
FIRMWARE_DIR = PROJECT_DIR / "firmware"
BUILD_DIR = FIRMWARE_DIR / "build"
GEN_HEADER = BUILD_DIR / "generated" / "generated_config.h"
UF2_PATH = BUILD_DIR / "pico_wireless_hid.uf2"
BIN_PATH = BUILD_DIR / "pico_wireless_hid.bin"
PARTITION_JSON = FIRMWARE_DIR / "partition_table.json"
PARTITION_UF2 = BUILD_DIR / "partition_table.uf2"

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


DUMMY_CONFIG = {
    "hostname": "pico-hid",
    "port": 80,
    "country": "WORLDWIDE",
    "token": "dummy-build-token",
    "networks": [{"ssid": "ExampleWiFi", "password": "ExamplePassword"}],
    # Exercise the wss:// relay client (TLS + WebSocket) in compile checks.
    "relay_url": "https://relay.example.invalid",
    "device_id": "pico-hid-1",
    "relay_device_token": "dummy-relay-device-token-0123456789",
}


class ConfigError(Exception):
    """Invalid secrets-file configuration; the message never contains secret values."""


def relay_header_settings(cfg: dict) -> dict | None:
    """Return relay macro values for the firmware, or None when no relay_url is set."""
    url = cfg.get("relay_url")
    if not url:
        return None
    try:
        parsed = hidctl.parse_relay_url(url)
    except ValueError as exc:
        raise ConfigError(f"relay_url: {exc}") from None
    device_id = hidctl.relay_device_id_from(cfg)
    if not hidctl.valid_device_id(device_id):
        raise ConfigError("device_id must be 1-64 of A-Z a-z 0-9 . _ - (not . or ..)")
    device_token = hidctl.relay_device_token_from(cfg)
    if not hidctl.TOKEN_RE.fullmatch(device_token or ""):
        raise ConfigError("relay device token must be 16-512 printable ASCII characters without spaces")
    ca_pem = cfg.get("relay_ca_pem") or ""
    ca_file = cfg.get("relay_ca_file")
    if not ca_pem and ca_file:
        try:
            ca_pem = Path(os.path.expanduser(str(ca_file))).read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read relay_ca_file: {exc.__class__.__name__}") from None
    if ca_pem and "-----BEGIN CERTIFICATE-----" not in ca_pem:
        raise ConfigError("relay CA override must contain PEM certificates")
    return {
        "host": parsed.host,
        "port": parsed.port,
        "use_tls": parsed.use_tls,
        "path_prefix": parsed.path_prefix,
        "device_id": device_id,
        "device_token": device_token,
        "ca_pem": ca_pem,
    }


def write_generated_header(cfg: dict, path: Path | None = None) -> dict | None:
    """Write generated_config.h (mode 0600). Returns the relay settings, if any."""
    path = path or GEN_HEADER
    relay = relay_header_settings(cfg)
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
        "// Outbound relay client (empty host/id/token disables it)",
    ]
    if relay:
        lines += [
            f'#define HID_RELAY_HOST "{c_escape(relay["host"])}"',
            f"#define HID_RELAY_PORT {relay['port']}",
            f"#define HID_RELAY_USE_TLS {1 if relay['use_tls'] else 0}",
            f'#define HID_RELAY_PATH_PREFIX "{c_escape(relay["path_prefix"])}"',
            f'#define HID_RELAY_DEVICE_ID "{c_escape(relay["device_id"])}"',
            f'#define HID_RELAY_DEVICE_TOKEN "{c_escape(relay["device_token"])}"',
        ]
        if relay["ca_pem"]:
            lines.append(f'#define HID_RELAY_CA_PEM "{c_escape(relay["ca_pem"])}"')
    else:
        lines += [
            '#define HID_RELAY_HOST ""',
            "#define HID_RELAY_PORT 443",
            "#define HID_RELAY_USE_TLS 1",
            '#define HID_RELAY_PATH_PREFIX ""',
            '#define HID_RELAY_DEVICE_ID ""',
            '#define HID_RELAY_DEVICE_TOKEN ""',
        ]
    lines.append("")

    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.chmod(path, 0o600)
    return relay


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


def trigger_relay_bootsel(cfg: dict, timeout: float = 8.0) -> bool:
    """POST /reboot/bootsel through the relay when relay_url and a client token are configured."""
    url = cfg.get("relay_url")
    token = hidctl.relay_client_token_from(cfg)
    if not url or not token:
        return False
    try:
        base = hidctl.parse_relay_url(url).base_url
    except ValueError:
        return False
    device_id = hidctl.relay_device_id_from(cfg)
    try:
        hidctl.http_json(f"{base}/d/{device_id}/reboot/bootsel", "POST", {},
                         {"Authorization": f"Bearer {token}"}, timeout=timeout)
        return True
    except hidctl.HidctlError as exc:
        print(f"Relay reboot-to-BOOTSEL failed: {exc}", file=sys.stderr)
        return False


def report_size() -> None:
    """Print text/data/bss of the ELF via arm-none-eabi-size, when available."""
    elf = BUILD_DIR / "pico_wireless_hid.elf"
    tool = shutil.which("arm-none-eabi-size")
    toolchain = find_default_toolchain()
    if toolchain is not None and (toolchain / "bin" / "arm-none-eabi-size").exists():
        tool = str(toolchain / "bin" / "arm-none-eabi-size")
    if tool and elf.exists():
        subprocess.run([tool, str(elf)], check=False)


def provision_ota_commands() -> list[list[str]]:
    """Build the partition artifact and return the physical BOOTSEL commands."""
    created = subprocess.run(["picotool", "partition", "create", str(PARTITION_JSON), str(PARTITION_UF2)],
                             check=True, capture_output=True, text=True)
    if "warning" in (created.stdout + created.stderr).lower():
        raise ConfigError(f"picotool partition validation reported a warning:\n{created.stdout}{created.stderr}")
    info = subprocess.check_output(["picotool", "info", "-a", str(PARTITION_UF2)], text=True)
    print(info, end="")
    if not re.search(r"hash:\s+verified", info):
        raise ConfigError("partition table hash did not verify")

    slot_a = json.loads(PARTITION_JSON.read_text(encoding="utf-8"))["partitions"][0]
    size = BIN_PATH.stat().st_size
    if not 256 <= size <= slot_a["size"] * 4096:
        raise ConfigError("firmware image does not fit Slot A")
    address = hidctl.UF2_FLASH_BASE + slot_a["start"] * 4096
    # The table can be new to the current ROM bootloader session. Use the
    # verified layout's physical address and a raw binary (no E10 UF2 block).
    bootsel = ["--pid", "0x000f"]
    return [
        ["picotool", "load", "--ignore-partitions", "-v", str(PARTITION_UF2), *bootsel],
        ["picotool", "load", "--ignore-partitions", "-v", str(BIN_PATH), "-o", hex(address), *bootsel],
        ["picotool", "reboot", "-a", *bootsel],
    ]


def main() -> int:
    ap = argparse.ArgumentParser(description="Build and flash Pico Hands (Pico 2 W wireless USB + BLE HID) firmware")
    ap.add_argument("--secrets", type=Path, default=DEFAULT_SECRETS)
    ap.add_argument("--build-only", action="store_true", help="Build UF2 without flashing")
    ap.add_argument("--provision-ota", action="store_true",
                    help="Create the RP2350 A/B table and provision Slot A with physical USB BOOTSEL")
    ap.add_argument("--ota", action="store_true",
                    help="After building, upload over Wi-Fi/relay OTA via hidctl ota flash (waits for confirmation)")
    ap.add_argument("--via", choices=hidctl.VIA_CHOICES, default=None,
                    help="Route for --ota: auto, lan, or relay")
    ap.add_argument("--dongle", default=None, help="Registry dongle id/alias for --ota")
    ap.add_argument("--no-wait", action="store_true", help="With --ota, do not wait for trial confirmation")
    ap.add_argument("--timeout-s", type=float, default=45, help="With --ota, confirmation timeout in seconds")
    ap.add_argument("--dry-run", action="store_true", help="Build and print USB flash commands (or run --ota dry-run)")
    ap.add_argument("--dummy-build", action="store_true", help="Build with dummy placeholder config (compile check)")
    ap.add_argument("--clean", action="store_true", help="Remove firmware/build before configuring")
    ap.add_argument("--host", default=None, help="Host/IP for Wi-Fi BOOTSEL or --ota")
    args = ap.parse_args()

    if args.ota and (args.provision_ota or args.dummy_build):
        print("ERROR: --ota cannot be combined with --provision-ota or --dummy-build.", file=sys.stderr)
        return 1

    if args.dummy_build:
        cfg = dict(DUMMY_CONFIG)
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

    try:
        relay = write_generated_header(cfg)
    except ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    if relay:
        scheme = "wss" if relay["use_tls"] else "ws"
        print(f"Relay client: enabled ({scheme}://{relay['host']}:{relay['port']}"
              f"{relay['path_prefix']}/ws/device/{relay['device_id']}"
              f"{', custom CA' if relay['ca_pem'] else ''})")
    else:
        print("Relay client: disabled (no relay_url)")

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
    report_size()

    load_cmd = ["picotool", "load", "-f", "-v", "-x", str(UF2_PATH)]
    if args.provision_ota:
        try:
            commands = provision_ota_commands()
            if args.dry_run:
                for cmd in commands:
                    print(shlex.join(cmd))
            elif not args.build_only:
                print("Provisioning Slot A on the RP2350 already in USB BOOTSEL.", flush=True)
                for cmd in commands:
                    subprocess.run(cmd, check=True)
        except (OSError, subprocess.CalledProcessError, ConfigError) as exc:
            print(f"ERROR: OTA provisioning failed: {exc}", file=sys.stderr)
            if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
                print(exc.stderr, file=sys.stderr, end="")
            return 1
        return 0
    if args.ota:
        if args.build_only:
            return 0
        cmd = [sys.executable, str(PROJECT_DIR / "scripts" / "hidctl.py"), "--secrets", str(args.secrets)]
        if args.via:
            cmd += ["--via", args.via]
        if args.dongle:
            cmd += ["--dongle", args.dongle]
        if args.host:
            cmd += ["--host", args.host]
        cmd += ["ota", "flash", str(UF2_PATH), "--timeout-s", str(args.timeout_s)]
        if args.dry_run:
            cmd.append("--dry-run")
        elif not args.no_wait:
            cmd.append("--wait")
        return subprocess.run(cmd, check=False).returncode
    if args.dry_run:
        print(shlex.join(load_cmd))
        return 0
    if args.build_only:
        return 0

    # Try picotool directly first (works in BOOTSEL or while USB-serial smoke test is running)
    res = subprocess.run(load_cmd)
    if res.returncode == 0:
        return 0

    # Fallback: ask running HID firmware over Wi-Fi to reboot into BOOTSEL, then flash
    print("No BOOTSEL/USB-serial Pico found; trying Wi-Fi POST /reboot/bootsel...", file=sys.stderr)
    accepted = trigger_wifi_bootsel(cfg, args.host)
    if not accepted and cfg.get("relay_url"):
        print("LAN request failed; trying POST /reboot/bootsel via the relay...", file=sys.stderr)
        accepted = trigger_relay_bootsel(cfg)
    if accepted:
        print("Reboot-to-BOOTSEL accepted; waiting for RP2350 USB bootloader...", file=sys.stderr)
        time.sleep(2.0)
        res = subprocess.run(["picotool", "load", "-v", "-x", str(UF2_PATH)])
        return res.returncode

    print("ERROR: Could not enter BOOTSEL automatically. Unplug, hold BOOTSEL, replug, and re-run.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
