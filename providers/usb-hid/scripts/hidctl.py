#!/usr/bin/env python3
"""CLI client for the Pico 2 W Wireless USB HID Dongle.

Dongles are resolved from a private testbed registry (entries whose
``machine_control.platform`` is ``usb-hid``) plus a local secrets file that
holds the Bearer token. Tokens and Wi-Fi passwords are never printed.

Resolution order:

* registry: ``--registry``, ``$USB_HID_REGISTRY``, then the first existing
  default dotfiles registry path;
* dongle: ``--dongle``, ``$USB_HID_DONGLE``, then the only registered dongle;
* secrets file: ``--secrets``, ``$USB_HID_SECRETS_FILE``, the registry entry's
  ``USB_HID_SECRETS_FILE`` locator, then ``~/.secrets/wireless-hid-dongle.json``;
* host: ``--host``, registry ``hardware.mdns_host``, ``<hostname>.local`` from
  the secrets file, then ``pico-hid.local``.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

DEFAULT_SECRETS = "~/.secrets/wireless-hid-dongle.json"
DEFAULT_REGISTRIES = (
    str(Path(__file__).resolve().parents[4] / "dotfiles" / "testbeds" / "registry.json"),
    "~/code/dotfiles/testbeds/registry.json",
)
DEFAULT_HOST = "pico-hid.local"
DEFAULT_PORT = 80
PLATFORM = "usb-hid"
ABS_MAX = 32767

MODIFIERS = {
    "lctrl": 0x01, "ctrl": 0x01, "control": 0x01,
    "lshift": 0x02, "shift": 0x02,
    "lalt": 0x04, "alt": 0x04, "opt": 0x04, "option": 0x04,
    "lgui": 0x08, "gui": 0x08, "cmd": 0x08, "command": 0x08, "super": 0x08, "win": 0x08, "meta": 0x08,
    "rctrl": 0x10, "rshift": 0x20, "ralt": 0x40, "rgui": 0x80,
}

KEYCODES = {
    **{chr(ord("a") + i): 0x04 + i for i in range(26)},
    "1": 0x1E, "2": 0x1F, "3": 0x20, "4": 0x21, "5": 0x22,
    "6": 0x23, "7": 0x24, "8": 0x25, "9": 0x26, "0": 0x27,
    "enter": 0x28, "return": 0x28,
    "esc": 0x29, "escape": 0x29,
    "backspace": 0x2A, "bs": 0x2A,
    "tab": 0x2B,
    "space": 0x2C,
    "-": 0x2D, "minus": 0x2D,
    "=": 0x2E, "equal": 0x2E,
    "[": 0x2F, "]": 0x30, "\\": 0x31, ";": 0x33, "'": 0x34, "`": 0x35,
    ",": 0x36, ".": 0x37, "/": 0x38,
    "capslock": 0x39,
    **{f"f{i}": 0x39 + i for i in range(1, 13)},
    "printscreen": 0x46, "scrolllock": 0x47, "pause": 0x48,
    "insert": 0x49, "home": 0x4A, "pageup": 0x4B, "pgup": 0x4B,
    "delete": 0x4C, "del": 0x4C, "end": 0x4D, "pagedown": 0x4E, "pgdn": 0x4E,
    "right": 0x4F, "left": 0x50, "down": 0x51, "up": 0x52,
}

# USB HID Consumer page (0x0C) usages.
CONSUMER_USAGES = {
    "power": 0x0030,
    "menu": 0x0040,
    "menu_pick": 0x0041,
    "menu_up": 0x0042,
    "menu_down": 0x0043,
    "menu_left": 0x0044,
    "menu_right": 0x0045,
    "next": 0x00B5,
    "prev": 0x00B6,
    "play_pause": 0x00CD,
    "mute": 0x00E2,
    "vol_up": 0x00E9,
    "vol_down": 0x00EA,
    "home": 0x0223,
    "back": 0x0224,
}
# The firmware's report descriptor declares usages 0x000..0x3FF.
CONSUMER_USAGE_MAX = 0x03FF

BUTTONS = {"left": 1, "right": 2, "middle": 4, "back": 8, "forward": 16}
DRAG_BUTTONS = ("left", "right", "middle")


class HidctlError(Exception):
    """A user-facing error; the message never contains secret values."""


# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------
def parse_combo(combo: str) -> tuple[int, list[int]]:
    mods = 0
    keys: list[int] = []
    for raw in combo.split("+"):
        part = raw.strip().lower()
        if not part:
            continue
        if part in MODIFIERS:
            mods |= MODIFIERS[part]
        elif part in KEYCODES:
            keys.append(KEYCODES[part])
        elif part.startswith("0x"):
            keys.append(int(part, 16) & 0xFF)
        else:
            raise ValueError(f"Unknown key or modifier: {raw!r}")
    return mods, keys[:6]


def parse_consumer(value: str) -> int:
    """Return a Consumer Control usage for a friendly name, 0xHEX, or decimal."""
    text = value.strip().lower().replace("-", "_")
    if text in CONSUMER_USAGES:
        return CONSUMER_USAGES[text]
    try:
        usage = int(text, 16) if text.startswith("0x") else int(text, 10)
    except ValueError:
        names = ", ".join(sorted(CONSUMER_USAGES))
        raise ValueError(f"Unknown consumer usage {value!r}; use 0xHEX or one of: {names}") from None
    if not 1 <= usage <= CONSUMER_USAGE_MAX:
        raise ValueError(f"Consumer usage {value!r} outside 0x0001..0x{CONSUMER_USAGE_MAX:04X}")
    return usage


def to_abs_coord(val: float, norm: bool) -> int:
    if norm:
        return max(0, min(ABS_MAX, int(round(val * ABS_MAX))))
    return max(0, min(ABS_MAX, int(round(val))))


def drag_sequence(x1: int, y1: int, x2: int, y2: int, button_mask: int, steps: int) -> list[dict]:
    """Return /mouse/abs payloads for a press-move-release drag in absolute units."""
    if steps < 1:
        raise ValueError("steps must be >= 1")
    seq = [
        {"x": x1, "y": y1, "buttons": 0},
        {"x": x1, "y": y1, "buttons": button_mask},
    ]
    for i in range(1, steps + 1):
        t = i / steps
        seq.append({
            "x": int(round(x1 + (x2 - x1) * t)),
            "y": int(round(y1 + (y2 - y1) * t)),
            "buttons": button_mask,
        })
    seq.append({"x": x2, "y": y2, "buttons": 0})
    return seq


# --------------------------------------------------------------------------
# Registry / secrets discovery
# --------------------------------------------------------------------------
def _expand(path: str | os.PathLike) -> Path:
    return Path(os.path.expanduser(str(path)))


def find_registry(explicit: str | None = None, env: dict | None = None) -> Path | None:
    env = os.environ if env is None else env
    if explicit:
        return _expand(explicit)
    if env.get("USB_HID_REGISTRY"):
        return _expand(env["USB_HID_REGISTRY"])
    for candidate in DEFAULT_REGISTRIES:
        path = _expand(candidate)
        if path.is_file():
            return path
    return None


def load_registry_dongles(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HidctlError(f"registry not found: {path}") from None
    except (OSError, json.JSONDecodeError) as exc:
        raise HidctlError(f"cannot read registry {path}: {exc.__class__.__name__}") from None
    entries = data.get("testbeds", []) if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return []
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        mc = entry.get("machine_control")
        if isinstance(mc, dict) and mc.get("platform") == PLATFORM:
            out.append(entry)
    return out


def _entry_names(entry: dict) -> set[str]:
    mc = entry.get("machine_control") or {}
    envmap = mc.get("environment") or {}
    names = {entry.get("id"), mc.get("alias"), envmap.get("USB_HID_DONGLE")}
    return {n for n in names if isinstance(n, str) and n}


def _entry_secrets_locator(entry: dict) -> tuple[str | None, str | None]:
    """Return (locator, source) from machine_control.environment, then credentials[]."""
    mc = entry.get("machine_control") or {}
    locator = (mc.get("environment") or {}).get("USB_HID_SECRETS_FILE")
    if isinstance(locator, str) and locator:
        return locator, "registry:machine_control.environment"
    for cred in entry.get("credentials") or []:
        if (isinstance(cred, dict) and cred.get("environment") == "USB_HID_SECRETS_FILE"
                and isinstance(cred.get("file"), str) and cred["file"]):
            return cred["file"], "registry:credentials"
    return None, None


def read_secrets(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HidctlError(f"cannot read secrets file {path}: {exc.__class__.__name__}") from None
    return data if isinstance(data, dict) else {}


@dataclass
class Dongle:
    id: str | None
    host: str
    port: int
    secrets_file: Path
    token: str = ""
    registry: Path | None = None
    profile: str | None = None
    board: str | None = None
    relay_url: str | None = None
    secrets_source: str = "default"

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def public_view(self) -> dict:
        """Metadata safe to print: never includes the token or Wi-Fi credentials."""
        return {
            "id": self.id,
            "host": self.host,
            "port": self.port,
            "base_url": self.base_url,
            "profile": self.profile,
            "board": self.board,
            "relay_url": self.relay_url,
            "registry": str(self.registry) if self.registry else None,
            "secrets_file": str(self.secrets_file),
            "secrets_source": self.secrets_source,
            "secrets_file_exists": self.secrets_file.is_file(),
            "token_configured": bool(self.token),
        }


def _build_dongle(entry: dict | None, registry: Path | None, secrets_override: str | None,
                  host_override: str | None, port_override: int | None, env: dict) -> Dongle:
    locator, source = None, "default"
    if secrets_override:
        locator, source = secrets_override, "cli"
    elif env.get("USB_HID_SECRETS_FILE"):
        locator, source = env["USB_HID_SECRETS_FILE"], "env:USB_HID_SECRETS_FILE"
    elif entry is not None:
        locator, source = _entry_secrets_locator(entry)
        source = source or "default"
    secrets_file = _expand(locator or DEFAULT_SECRETS)
    cfg = read_secrets(secrets_file)

    hardware = (entry or {}).get("hardware") or {}
    mc = (entry or {}).get("machine_control") or {}
    host = host_override or hardware.get("mdns_host")
    if not host:
        host = f"{cfg['hostname']}.local" if cfg.get("hostname") else DEFAULT_HOST
    try:
        port = int(port_override or cfg.get("port") or DEFAULT_PORT)
    except (TypeError, ValueError):
        raise HidctlError(f"invalid port in secrets file {secrets_file}") from None
    token = cfg.get("token") or ""
    return Dongle(
        id=(entry or {}).get("id"),
        host=host,
        port=port,
        secrets_file=secrets_file,
        token=token if isinstance(token, str) else "",
        registry=registry if entry is not None else None,
        profile=mc.get("profile"),
        board=hardware.get("board"),
        relay_url=hardware.get("relay_url"),
        secrets_source=source if locator else "default",
    )


def discover_dongles(registry: str | None = None, secrets: str | None = None,
                     env: dict | None = None) -> list[Dongle]:
    """Return every registered dongle, or the secrets-file default when none is registered."""
    env = os.environ if env is None else env
    reg = find_registry(registry, env)
    entries = load_registry_dongles(reg) if reg is not None else []
    if not entries:
        return [_build_dongle(None, None, secrets, None, None, env)]
    return [_build_dongle(e, reg, secrets, None, None, env) for e in entries]


def resolve_dongle(dongle_id: str | None = None, registry: str | None = None, secrets: str | None = None,
                   host: str | None = None, port: int | None = None, env: dict | None = None) -> Dongle:
    env = os.environ if env is None else env
    dongle_id = dongle_id or env.get("USB_HID_DONGLE") or None
    reg = find_registry(registry, env)
    entries = load_registry_dongles(reg) if reg is not None else []

    entry = None
    if dongle_id:
        matches = [e for e in entries if dongle_id in _entry_names(e)]
        if len(matches) > 1:
            raise HidctlError(f"dongle {dongle_id!r} is ambiguous in registry {reg}")
        if matches:
            entry = matches[0]
        elif entries:
            known = ", ".join(sorted(e.get("id", "?") for e in entries))
            raise HidctlError(f"dongle {dongle_id!r} not found in registry {reg} (known: {known})")
        else:
            print(f"warning: no usb-hid registry entries found; using local defaults for {dongle_id!r}",
                  file=sys.stderr)
    elif len(entries) == 1:
        entry = entries[0]
    elif len(entries) > 1:
        known = ", ".join(sorted(e.get("id", "?") for e in entries))
        raise HidctlError(f"multiple dongles registered ({known}); pass --dongle or set USB_HID_DONGLE")

    dongle = _build_dongle(entry, reg, secrets, host, port, env)
    if entry is None and dongle_id:
        dongle.id = dongle_id
    return dongle


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def api_call(dongle: Dongle, method: str, path: str, payload: dict | None = None,
             timeout: float = 5.0) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {}
    if dongle.token:
        headers["Authorization"] = f"Bearer {dongle.token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{dongle.base_url}{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace").strip()
        raise HidctlError(f"HTTP {exc.code} from {dongle.base_url}{path}: {body}") from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise HidctlError(f"cannot reach {dongle.base_url}{path}: {reason}") from None
    except json.JSONDecodeError:
        raise HidctlError(f"non-JSON response from {dongle.base_url}{path}") from None


Caller = Callable[[str, str, "dict | None"], dict]


def run_drag(call: Caller, seq: list[dict]) -> dict:
    """Send a drag sequence; on any failure, attempt a best-effort button release."""
    sent = 0
    try:
        for payload in seq:
            call("POST", "/mouse/abs", payload)
            sent += 1
    except BaseException:
        if 0 < sent < len(seq):
            try:
                last = seq[sent - 1]
                call("POST", "/mouse/abs", {"x": last["x"], "y": last["y"], "buttons": 0})
            except Exception:
                pass
        raise
    return {"ok": True, "events": sent}


# --------------------------------------------------------------------------
# Doctor
# --------------------------------------------------------------------------
STATUS_FIELDS = ("version", "usb_mounted", "usb_suspended", "rssi", "ip",
                 "kbd_leds", "queue_depth", "events_sent", "uptime_ms")


def check_secrets_file(path: Path) -> dict:
    """Inspect the secrets file's presence, permissions and shape without returning any value."""
    result: dict = {"path": str(path), "exists": path.is_file()}
    if not result["exists"]:
        result.update(ok=False, problem="missing")
        return result
    st = path.stat()
    result["mode"] = f"{stat.S_IMODE(st.st_mode):04o}"
    if os.name == "nt":
        result["private"] = None  # POSIX mode bits are not meaningful on Windows
    else:
        result["private"] = not (st.st_mode & (stat.S_IRWXG | stat.S_IRWXO))
        result["owner_matches"] = st.st_uid == os.getuid()
    problems = []
    try:
        cfg = read_secrets(path)
    except HidctlError:
        cfg = None
        problems.append("unreadable or invalid JSON")
    if cfg is not None:
        token = cfg.get("token")
        result["token_configured"] = isinstance(token, str) and bool(token)
        networks = cfg.get("networks") if isinstance(cfg.get("networks"), list) else []
        result["networks"] = sum(1 for n in networks if isinstance(n, dict) and n.get("ssid"))
        if not result["token_configured"]:
            problems.append("no token")
    if result.get("private") is False:
        problems.append("readable by group/other; chmod 600")
    if result.get("owner_matches") is False:
        problems.append("not owned by current user")
    result["ok"] = not problems
    if problems:
        result["problem"] = "; ".join(problems)
    return result


def run_doctor(dongle: Dongle, call: Caller) -> dict:
    """Read-only readiness summary. Never includes the token, SSIDs or Wi-Fi passwords."""
    checks: dict = {}
    if dongle.registry is not None:
        checks["registry"] = {"ok": True, "path": str(dongle.registry), "id": dongle.id}
    else:
        checks["registry"] = {"ok": True, "path": None, "note": "no usb-hid registry entry; using local defaults"}
    checks["secrets_file"] = check_secrets_file(dongle.secrets_file)

    try:
        health = call("GET", "/health", None)
        checks["health"] = {
            "ok": bool(health.get("ok")),
            "reachable": True,
            "version": health.get("version"),
            "usb_mounted": health.get("usb_mounted"),
        }
    except HidctlError as exc:
        checks["health"] = {"ok": False, "reachable": False, "error": str(exc)}

    if not checks["health"]["reachable"]:
        checks["status"] = {"ok": False, "skipped": "dongle unreachable"}
    elif not dongle.token:
        checks["status"] = {"ok": False, "skipped": "no token configured"}
    else:
        try:
            status = call("GET", "/status", None)
            summary = {k: status[k] for k in STATUS_FIELDS if k in status}
            summary["wifi_connected"] = bool(status.get("ssid"))
            checks["status"] = {"ok": bool(status.get("ok")), "authenticated": True, **summary}
        except HidctlError as exc:
            checks["status"] = {"ok": False, "authenticated": False, "error": str(exc)}

    usb_mounted = checks["status"].get("usb_mounted", checks["health"].get("usb_mounted"))
    return {
        "ok": all(c.get("ok") for c in checks.values()),
        "ready": bool(checks["status"].get("ok") and usb_mounted),
        "dongle": dongle.public_view(),
        "checks": checks,
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Control a Wireless USB HID Dongle (Pico 2 W)")
    ap.add_argument("--dongle", default=None, help="Registry dongle id/alias (default: $USB_HID_DONGLE)")
    ap.add_argument("--registry", default=None, help="Testbed registry JSON (default: $USB_HID_REGISTRY)")
    ap.add_argument("--secrets", default=None, help="Secrets JSON (default: $USB_HID_SECRETS_FILE)")
    ap.add_argument("--host", default=None, help="Hostname or IP override")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--timeout", type=float, default=5.0)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="Print discovered dongles as JSON (no secrets)")
    sub.add_parser("doctor", help="Read-only readiness check (secrets file, /health, /status) as JSON")
    sub.add_parser("health", help="Unauthenticated liveness check")
    sub.add_parser("status", help="Authenticated device status")

    p_type = sub.add_parser("type", help="Type US-ASCII text")
    p_type.add_argument("text")
    p_type.add_argument("--delay-ms", type=int, default=12)

    p_key = sub.add_parser("key", help="Send a key combo such as cmd+space")
    p_key.add_argument("combo", help="e.g. 'cmd+space', 'ctrl+alt+del', 'enter', 'f12'")
    p_key.add_argument("--action", choices=["tap", "down", "up"], default="tap")
    p_key.add_argument("--hold-ms", type=int, default=20)

    p_cons = sub.add_parser("consumer", help="Tap a Consumer Control usage (media/TV/system)")
    p_cons.add_argument("usage", help="Name (" + ", ".join(CONSUMER_USAGES) + ") or 0xHEX")
    p_cons.add_argument("--hold-ms", type=int, default=40)

    sub.add_parser("release", help="Clear queue and release all keys/buttons/consumer usages")

    p_move = sub.add_parser("move", help="Relative mouse move")
    p_move.add_argument("dx", type=int)
    p_move.add_argument("dy", type=int)

    p_abs = sub.add_parser("abs", help="Absolute pointer move (0..32767 or --norm 0..1)")
    p_abs.add_argument("x", type=float)
    p_abs.add_argument("y", type=float)
    p_abs.add_argument("--norm", action="store_true", help="Interpret x,y as 0.0..1.0 normalized coordinates")

    p_click = sub.add_parser("click", help="Click, optionally at an absolute position")
    p_click.add_argument("--button", choices=list(BUTTONS.keys()), default="left")
    p_click.add_argument("--count", type=int, default=1)
    p_click.add_argument("--x", type=float, default=None)
    p_click.add_argument("--y", type=float, default=None)
    p_click.add_argument("--norm", action="store_true")

    p_drag = sub.add_parser("drag", help="Absolute press-move-release drag")
    p_drag.add_argument("--from-x", type=float, required=True)
    p_drag.add_argument("--from-y", type=float, required=True)
    p_drag.add_argument("--to-x", type=float, required=True)
    p_drag.add_argument("--to-y", type=float, required=True)
    p_drag.add_argument("--norm", action="store_true")
    p_drag.add_argument("--button", choices=DRAG_BUTTONS, default="left")
    p_drag.add_argument("--steps", type=int, default=12)

    p_scroll = sub.add_parser("scroll", help="Scroll wheel / horizontal pan")
    p_scroll.add_argument("wheel", type=int)
    p_scroll.add_argument("--pan", type=int, default=0)

    sub.add_parser("bootsel", help="Reboot the dongle into the BOOTSEL USB bootloader")
    sub.add_parser("reboot", help="Reboot the dongle normally")
    return ap


def dispatch(args: argparse.Namespace, call: Caller) -> dict:
    cmd = args.cmd
    if cmd == "health":
        return call("GET", "/health", None)
    if cmd == "status":
        return call("GET", "/status", None)
    if cmd == "type":
        return call("POST", "/kbd/type", {"text": args.text, "delay_ms": args.delay_ms})
    if cmd == "key":
        mods, keys = parse_combo(args.combo)
        return call("POST", "/kbd/key", {
            "modifiers": mods, "keys": keys, "action": args.action, "hold_ms": args.hold_ms,
        })
    if cmd == "consumer":
        return call("POST", "/consumer/key", {"usage": parse_consumer(args.usage), "hold_ms": args.hold_ms})
    if cmd == "release":
        return call("POST", "/kbd/release", {})
    if cmd == "move":
        return call("POST", "/mouse/move", {"dx": args.dx, "dy": args.dy})
    if cmd == "abs":
        return call("POST", "/mouse/abs", {
            "x": to_abs_coord(args.x, args.norm), "y": to_abs_coord(args.y, args.norm),
        })
    if cmd == "click":
        payload: dict = {"button": BUTTONS[args.button], "count": args.count}
        if (args.x is None) != (args.y is None):
            raise ValueError("click needs both --x and --y, or neither")
        if args.x is not None:
            payload["x"] = to_abs_coord(args.x, args.norm)
            payload["y"] = to_abs_coord(args.y, args.norm)
        return call("POST", "/mouse/click", payload)
    if cmd == "drag":
        seq = drag_sequence(
            to_abs_coord(args.from_x, args.norm), to_abs_coord(args.from_y, args.norm),
            to_abs_coord(args.to_x, args.norm), to_abs_coord(args.to_y, args.norm),
            BUTTONS[args.button], args.steps,
        )
        return run_drag(call, seq)
    if cmd == "scroll":
        return call("POST", "/mouse/scroll", {"wheel": args.wheel, "pan": args.pan})
    if cmd == "bootsel":
        return call("POST", "/reboot/bootsel", {})
    if cmd == "reboot":
        return call("POST", "/reboot", {})
    raise ValueError(f"unknown command {cmd!r}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "list":
            dongles = discover_dongles(args.registry, args.secrets)
            print(json.dumps([d.public_view() for d in dongles], indent=2))
            return 0

        try:
            dongle = resolve_dongle(args.dongle, args.registry, args.secrets, args.host, args.port)
        except HidctlError as exc:
            if args.cmd == "doctor":
                print(json.dumps({"ok": False, "ready": False, "error": str(exc)}, indent=2))
                return 1
            raise

        def call(method: str, path: str, payload: dict | None) -> dict:
            return api_call(dongle, method, path, payload, timeout=args.timeout)

        if args.cmd == "doctor":
            report = run_doctor(dongle, call)
            print(json.dumps(report, indent=2))
            return 0 if report["ok"] else 1

        if args.cmd != "health" and not dongle.token:
            print(f"warning: no token in {dongle.secrets_file}; authenticated calls will fail",
                  file=sys.stderr)

        res = dispatch(args, call)
    except (HidctlError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
