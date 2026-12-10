#!/usr/bin/env python3
"""Initialize or update the local wireless HID dongle secrets file (mode 0600).

The path defaults to $USB_HID_SECRETS_FILE, then
~/.secrets/wireless-hid-dongle.json. Never prints passwords or API tokens.

With --relay-url (or an existing relay_url), the file also gets a device_id
and separate random relay_device_token / relay_client_token values, and
--relay-secrets-out can write or update the matching relay-side secrets file
({"client_token", "devices": {id: token}}, mode 0600) for relay/server.mjs.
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hidctl  # noqa: E402  (shared relay URL/device-id validation)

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
    ap.add_argument("--relay-url", default=None, help="Relay base URL, e.g. https://relay.example.invalid")
    ap.add_argument("--device-id", default=None, help="Relay device ID (default: existing, then hostname)")
    ap.add_argument("--rotate-relay-tokens", action="store_true",
                    help="Generate new relay_device_token and relay_client_token values")
    ap.add_argument("--relay-secrets-out", type=Path, default=None,
                    help="Write/update the relay server's secrets JSON with this device (mode 0600)")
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

    relay_url = args.relay_url if args.relay_url is not None else existing.get("relay_url")
    if relay_url:
        try:
            hidctl.parse_relay_url(relay_url)
        except ValueError as exc:
            print(f"ERROR: --relay-url: {exc}", file=sys.stderr)
            return 1
        device_id = args.device_id or existing.get("device_id") or cfg["hostname"]
        if not hidctl.valid_device_id(device_id):
            print("ERROR: device ID must be 1-64 of A-Z a-z 0-9 . _ - (not . or ..)", file=sys.stderr)
            return 1
        cfg["relay_url"] = relay_url
        cfg["device_id"] = device_id
        for key in ("relay_device_token", "relay_client_token"):
            if args.rotate_relay_tokens or not existing.get(key):
                cfg[key] = secrets.token_hex(32)
    elif args.relay_secrets_out or args.rotate_relay_tokens or args.device_id:
        print("ERROR: relay options need --relay-url (or relay_url in the secrets file).", file=sys.stderr)
        return 1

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
    if cfg.get("relay_url"):
        print(f"  relay    : {cfg['relay_url']} as device '{cfg['device_id']}'")
        print(f"  relay tokens: device set ({len(cfg['relay_device_token'])} chars), "
              f"client set ({len(cfg['relay_client_token'])} chars)")
        if args.relay_secrets_out:
            write_relay_secrets(args.relay_secrets_out, cfg)
    return 0


def write_relay_secrets(path: Path, cfg: dict) -> None:
    """Merge this device into a relay secrets file ({"client_token", "devices"})."""
    path = Path(os.path.expanduser(str(path)))
    relay_cfg: dict = {}
    if path.exists():
        relay_cfg = json.loads(path.read_text(encoding="utf-8"))
    if relay_cfg.get("client_token") and relay_cfg["client_token"] != cfg["relay_client_token"]:
        print(f"  note: replacing the client_token in {path}; other hidctl users need the new value.",
              file=sys.stderr)
    relay_cfg["client_token"] = cfg["relay_client_token"]
    devices = relay_cfg.get("devices") if isinstance(relay_cfg.get("devices"), dict) else {}
    devices[cfg["device_id"]] = cfg["relay_device_token"]
    relay_cfg["devices"] = devices
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(relay_cfg, f, indent=2)
        f.write("\n")
    os.chmod(path, 0o600)
    print(f"Saved relay secrets {path} (mode 0600; {len(devices)} device(s)). Copy it to the relay host securely.")


if __name__ == "__main__":
    raise SystemExit(main())
