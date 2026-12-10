#!/usr/bin/env python3
"""Initialize or update the local wireless HID dongle secrets file (mode 0600).

The path defaults to $USB_HID_SECRETS_FILE, then
~/.secrets/wireless-hid-dongle.json. Never prints passwords or API tokens.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

SECRETS_PATH = Path(
    os.path.expanduser(os.environ.get("USB_HID_SECRETS_FILE") or "~/.secrets/wireless-hid-dongle.json")
)


def fetch_from_macos_keychain(ssid: str) -> str | None:
    for cmd in (
        ["security", "find-generic-password", "-wa", ssid, "/Library/Keychains/System.keychain"],
        ["security", "find-generic-password", "-wa", ssid],
    ):
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.rstrip("\r\n")
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="Create or update the wireless HID dongle secrets file")
    ap.add_argument("--path", type=Path, default=SECRETS_PATH)
    ap.add_argument("--hostname", default=None, help="mDNS hostname (default: pico-hid)")
    ap.add_argument("--country", default=None, help="Wi-Fi country code, e.g. US, GB, DE, CH (default: WORLDWIDE)")
    ap.add_argument("--ssid", action="append", help="SSID to add/update (repeatable)")
    ap.add_argument("--from-keychain", action="store_true", help="Look up Wi-Fi passwords in macOS Keychain")
    ap.add_argument("--template", action="store_true", help="Write skeleton file without prompting")
    ap.add_argument("--rotate-token", action="store_true", help="Generate a new random API token")
    args = ap.parse_args()

    existing: dict = {}
    if args.path.exists():
        existing = json.loads(args.path.read_text(encoding="utf-8"))

    cfg = dict(existing)
    cfg.update({
        "hostname": args.hostname or existing.get("hostname", "pico-hid"),
        "port": int(existing.get("port", 80)),
        "country": args.country or existing.get("country", "WORLDWIDE"),
        "token": secrets.token_hex(32) if (args.rotate_token or not existing.get("token")) else existing["token"],
        "networks": list(existing.get("networks", [])),
    })

    by_ssid = {n["ssid"]: n.get("password", "") for n in cfg["networks"] if n.get("ssid")}
    ordered_ssids = list(args.ssid) if args.ssid else list(by_ssid.keys())
    if not ordered_ssids:
        print("ERROR: no Wi-Fi networks configured; pass --ssid NAME (repeatable, in priority order).",
              file=sys.stderr)
        return 1

    updated_networks = []
    for ssid in ordered_ssids:
        pwd = by_ssid.get(ssid, "")
        if not args.template:
            if args.from_keychain:
                print(f"Looking up '{ssid}' in macOS Keychain (approve prompt if shown)...", file=sys.stderr)
                kc = fetch_from_macos_keychain(ssid)
                if kc is not None:
                    pwd = kc
                    print(f"  OK: retrieved password for '{ssid}' from Keychain.", file=sys.stderr)
                else:
                    print(f"  Keychain lookup did not return a password for '{ssid}'.", file=sys.stderr)
            if not pwd:
                entered = getpass.getpass(f"Wi-Fi password for '{ssid}' (leave blank to keep/skip): ")
                if entered:
                    pwd = entered
        updated_networks.append({"ssid": ssid, "password": pwd})

    cfg["networks"] = updated_networks

    args.path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(args.path.parent, 0o700)

    fd = os.open(args.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    os.chmod(args.path, 0o600)

    populated = sum(1 for n in cfg["networks"] if n.get("password"))
    print(f"Saved {args.path} (mode 0600).")
    print(f"  hostname : {cfg['hostname']}.local")
    print(f"  country  : {cfg['country']}")
    print(f"  token    : set ({len(cfg['token'])} chars)")
    print(f"  networks : {', '.join(n['ssid'] for n in cfg['networks'])} ({populated}/{len(cfg['networks'])} have passwords)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
