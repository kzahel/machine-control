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
  the secrets file, then ``pico-hid.local``;
* relay: registry ``hardware.relay_url``, then ``relay_url`` from the secrets
  file; device ID ``device_id``, then ``hostname``, then ``pico-hid-1``;
  client token ``relay_client_token``, ``client_token``, then ``token``.

Transports (``--transport``): ``auto`` (firmware default) sends to USB when
the dongle is mounted on a USB host, otherwise to the BLE host connected on
the active slot; ``usb`` or ``ble`` force one. Absolute pointer commands
(``abs``, ``drag``, ``click --x/--y``) exist only on USB. ``ble`` subcommands
manage the six named BLE host slots (pair, select, disconnect, forget).

Routes (``--via``): ``lan`` talks to the dongle's HTTP API directly; ``relay``
goes through ``<relay_url>/d/<device_id>/...``; ``auto`` (default) tries the
LAN first with a short connect timeout and falls back to the relay only when
the LAN request was certainly not delivered (name resolution, connect, or
connect timeout failures; or any network failure of a GET). HTTP errors from
the dongle such as 400/401/429 never trigger a fallback.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import socket
import ssl
import stat
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

DEFAULT_SECRETS = "~/.secrets/wireless-hid-dongle.json"
DEFAULT_REGISTRIES = (
    str(Path(__file__).resolve().parents[4] / "dotfiles" / "testbeds" / "registry.json"),
    "~/code/dotfiles/testbeds/registry.json",
)
DEFAULT_HOST = "pico-hid.local"
DEFAULT_PORT = 80
DEFAULT_RELAY_DEVICE_ID = "pico-hid-1"
LAN_CONNECT_TIMEOUT = 2.5
VIA_CHOICES = ("auto", "lan", "relay")
TRANSPORT_CHOICES = ("auto", "usb", "ble")
BLE_SLOT_COUNT = 6
BLE_PAIR_TIMEOUT_DEFAULT = 60
BLE_PAIR_TIMEOUT_MAX = 300
# Must match the firmware: 1-31 of A-Z a-z 0-9 space . _ -, not all digits.
BLE_NAME_RE = re.compile(r"^[A-Za-z0-9 ._-]{1,31}$")
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
RELAY_PREFIX_RE = re.compile(r"^(/[A-Za-z0-9._~-]+)*$")
TOKEN_RE = re.compile(r"^[\x21-\x7e]{16,512}$")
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


def parse_ble_slot(value: str | int) -> int:
    """Return a BLE slot index 0..5 or raise ValueError."""
    try:
        slot = int(str(value).strip(), 10)
    except ValueError:
        raise ValueError(f"BLE slot must be an integer 0-{BLE_SLOT_COUNT - 1}, got {value!r}") from None
    if not 0 <= slot < BLE_SLOT_COUNT:
        raise ValueError(f"BLE slot {slot} out of range 0-{BLE_SLOT_COUNT - 1}")
    return slot


def validate_ble_name(name: str) -> str:
    if not BLE_NAME_RE.fullmatch(name) or name.isdigit():
        raise ValueError(f"invalid BLE slot name {name!r}: use 1-31 of A-Z a-z 0-9 space . _ -, "
                         "not all digits")
    return name


def ble_slot_selector(value: str) -> dict:
    """``{"slot": n}`` for an integer argument, otherwise ``{"name": value}``."""
    text = value.strip()
    if re.fullmatch(r"[+-]?\d+", text):
        return {"slot": parse_ble_slot(text)}
    return {"name": validate_ble_name(text)}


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


# --------------------------------------------------------------------------
# Relay settings (shared with build-and-flash.py)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class RelayUrl:
    base_url: str      # scheme://host[:port][/prefix], no trailing slash
    host: str
    port: int
    use_tls: bool
    path_prefix: str   # "" or "/prefix"


def parse_relay_url(url: str) -> RelayUrl:
    """Parse ``http(s)://`` or ``ws(s)://`` relay URLs; raise ValueError if unusable."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("relay_url is empty")
    parts = urllib.parse.urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https", "ws", "wss"):
        raise ValueError("relay_url must start with https:// (or http://, wss://, ws://)")
    if parts.username or parts.password:
        raise ValueError("relay_url must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("relay_url must not contain a query or fragment")
    host = parts.hostname or ""
    if not host or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
        raise ValueError("relay_url has no valid host name")
    use_tls = scheme in ("https", "wss")
    try:
        port = parts.port or (443 if use_tls else 80)
    except ValueError:
        raise ValueError("relay_url has an invalid port") from None
    prefix = parts.path.rstrip("/")
    if not RELAY_PREFIX_RE.fullmatch(prefix):
        raise ValueError("relay_url path prefix may contain only A-Z a-z 0-9 . _ ~ - segments")
    http_scheme = "https" if use_tls else "http"
    default_port = 443 if use_tls else 80
    netloc = host if port == default_port else f"{host}:{port}"
    return RelayUrl(f"{http_scheme}://{netloc}{prefix}", host, port, use_tls, prefix)


def _str(cfg: dict, *keys: str) -> str:
    for key in keys:
        val = cfg.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def relay_device_id_from(cfg: dict) -> str:
    return _str(cfg, "device_id", "hostname") or DEFAULT_RELAY_DEVICE_ID


def relay_client_token_from(cfg: dict) -> str:
    return _str(cfg, "relay_client_token", "client_token", "token")


def relay_device_token_from(cfg: dict) -> str:
    return _str(cfg, "relay_device_token", "device_token", "token")


def valid_device_id(device_id: str) -> bool:
    return bool(DEVICE_ID_RE.fullmatch(device_id)) and device_id not in (".", "..")


@dataclass
class Dongle:
    id: str | None
    host: str
    port: int
    secrets_file: Path
    token: str = field(default="", repr=False)
    registry: Path | None = None
    profile: str | None = None
    board: str | None = None
    relay_url: str | None = None
    secrets_source: str = "default"
    relay_device_id: str | None = None
    relay_client_token: str = field(default="", repr=False)

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def relay_base(self) -> str | None:
        if not self.relay_url:
            return None
        try:
            return parse_relay_url(self.relay_url).base_url
        except ValueError:
            return None

    @property
    def relay_configured(self) -> bool:
        return bool(self.relay_base and self.relay_device_id and self.relay_client_token)

    def public_view(self) -> dict:
        """Metadata safe to print: never includes tokens or Wi-Fi credentials."""
        return {
            "id": self.id,
            "host": self.host,
            "port": self.port,
            "base_url": self.base_url,
            "profile": self.profile,
            "board": self.board,
            "relay_url": self.relay_url,
            "relay_device_id": self.relay_device_id,
            "relay_configured": self.relay_configured,
            "relay_token_configured": bool(self.relay_client_token),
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
    relay_url = hardware.get("relay_url") or cfg.get("relay_url") or None
    if relay_url is not None and not isinstance(relay_url, str):
        relay_url = None
    if relay_url:
        try:
            parse_relay_url(relay_url)
        except ValueError as exc:
            raise HidctlError(f"invalid relay_url for dongle: {exc}") from None
    relay_device_id = relay_device_id_from(cfg)
    if relay_url and not valid_device_id(relay_device_id):
        raise HidctlError(f"invalid relay device_id in {secrets_file}; use 1-64 of A-Z a-z 0-9 . _ -")
    return Dongle(
        id=(entry or {}).get("id"),
        host=host,
        port=port,
        secrets_file=secrets_file,
        token=token if isinstance(token, str) else "",
        registry=registry if entry is not None else None,
        profile=mc.get("profile"),
        board=hardware.get("board"),
        relay_url=relay_url,
        secrets_source=source if locator else "default",
        relay_device_id=relay_device_id if relay_url else None,
        relay_client_token=relay_client_token_from(cfg) if relay_url else "",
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
class HttpStatusError(HidctlError):
    """The endpoint answered with a non-2xx HTTP status."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class UnreachableError(HidctlError):
    """The request was certainly not acted on, so another route may retry it."""


def _describe(exc: BaseException) -> str:
    if isinstance(exc, socket.gaierror):
        return "name resolution failed"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timed out"
    text = str(getattr(exc, "reason", None) or exc) or exc.__class__.__name__
    return text


def _resolve(host: str, port: int, timeout: float) -> list:
    """getaddrinfo with a deadline (mDNS lookups of absent .local names can take seconds)."""
    result: dict = {}

    def work() -> None:
        try:
            result["addrs"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            result["error"] = exc

    thread = threading.Thread(target=work, name="hidctl-resolve", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise socket.timeout("name resolution timed out")
    if "error" in result:
        raise result["error"]
    return result["addrs"]


def _connect(host: str, port: int, timeout: float) -> socket.socket:
    deadline = time.monotonic() + timeout
    last: OSError | None = None
    for family, kind, proto, _canon, addr in _resolve(host, port, timeout):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sock = socket.socket(family, kind, proto)
        sock.settimeout(remaining)
        try:
            sock.connect(addr)
            return sock
        except OSError as exc:
            last = exc
            sock.close()
    raise last or socket.timeout("connect timed out")


def http_json(url: str, method: str, payload: dict | None, headers: dict | None = None,
              timeout: float = 5.0, connect_timeout: float | None = None) -> dict:
    """One JSON HTTP(S) request. Raises UnreachableError when nothing was delivered,
    HttpStatusError for non-2xx replies, and HidctlError otherwise. Messages never
    include header values."""
    parts = urllib.parse.urlsplit(url)
    https = parts.scheme == "https"
    host = parts.hostname or ""
    port = parts.port or (443 if https else 80)
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    try:
        sock = _connect(host, port, connect_timeout or timeout)
    except OSError as exc:
        raise UnreachableError(f"cannot reach {url}: {_describe(exc)}") from None
    if https:
        try:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        except (ssl.SSLError, OSError) as exc:
            sock.close()
            raise HidctlError(f"TLS connection to {url} failed: {_describe(exc)}") from None
    sock.settimeout(timeout)
    conn_cls = http.client.HTTPSConnection if https else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=timeout)
    conn.sock = sock
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    try:
        conn.request(method, target, body=data, headers=hdrs)
        resp = conn.getresponse()
        status, raw = resp.status, resp.read()
    except (OSError, http.client.HTTPException) as exc:
        if method == "GET":
            raise UnreachableError(f"request to {url} failed: {_describe(exc)}") from None
        raise HidctlError(f"request to {url} failed after connecting: {_describe(exc)} "
                          "(it may have been delivered, so it was not retried)") from None
    finally:
        conn.close()
    text = raw.decode("utf-8", errors="replace").strip()
    if not 200 <= status < 300:
        raise HttpStatusError(status, f"HTTP {status} from {url}: {text}")
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise HidctlError(f"non-JSON response from {url}") from None


def api_call(dongle: Dongle, method: str, path: str, payload: dict | None = None,
             timeout: float = 5.0, connect_timeout: float | None = None) -> dict:
    """Call the dongle's HTTP API directly over the LAN."""
    headers = {"Authorization": f"Bearer {dongle.token}"} if dongle.token else {}
    return http_json(f"{dongle.base_url}{path}", method, payload, headers,
                     timeout=timeout, connect_timeout=connect_timeout)


def relay_request(dongle: Dongle, method: str, path: str, payload: dict | None = None,
                  timeout: float = 5.0, auth: bool = True) -> dict:
    """Call a relay endpoint such as /health or /devices."""
    base = dongle.relay_base
    if not base:
        raise HidctlError("no relay configured (set relay_url in the secrets file or registry)")
    headers = {}
    if auth:
        if not dongle.relay_client_token:
            raise HidctlError("no relay client token configured (relay_client_token)")
        headers["Authorization"] = f"Bearer {dongle.relay_client_token}"
    return http_json(f"{base}{path}", method, payload, headers, timeout=timeout)


def relay_call(dongle: Dongle, method: str, path: str, payload: dict | None = None,
               timeout: float = 5.0) -> dict:
    """Call the dongle's HTTP API through the relay at /d/<device_id><path>."""
    if not dongle.relay_configured:
        raise HidctlError("relay route not configured (need relay_url, device_id and a client token)")
    return relay_request(dongle, method, f"/d/{dongle.relay_device_id}{path}", payload, timeout=timeout)


class Router:
    """Caller that sends each request over the LAN, the relay, or LAN-then-relay."""

    def __init__(self, dongle: Dongle, via: str = "auto", timeout: float = 5.0,
                 connect_timeout: float = LAN_CONNECT_TIMEOUT):
        if via not in VIA_CHOICES:
            raise ValueError(f"via must be one of {', '.join(VIA_CHOICES)}")
        self.dongle = dongle
        self.via = via
        self.timeout = timeout
        self.connect_timeout = min(connect_timeout, timeout)
        self.route_used: str | None = None
        self.lan_error: str | None = None

    def __call__(self, method: str, path: str, payload: dict | None) -> dict:
        if self.via == "relay":
            return self._relay(method, path, payload)
        if self.via == "lan" or not self.dongle.relay_configured:
            self.route_used = "lan"
            return api_call(self.dongle, method, path, payload, timeout=self.timeout)
        if self.lan_error is None:
            try:
                res = api_call(self.dongle, method, path, payload, timeout=self.timeout,
                               connect_timeout=self.connect_timeout)
                self.route_used = "lan"
                return res
            except UnreachableError as exc:
                # Sticky for the rest of this invocation (e.g. a drag sequence).
                self.lan_error = str(exc)
                print(f"note: LAN unreachable ({exc}); using relay {self.dongle.relay_base}",
                      file=sys.stderr)
        return self._relay(method, path, payload)

    def _relay(self, method: str, path: str, payload: dict | None) -> dict:
        self.route_used = "relay"
        return relay_call(self.dongle, method, path, payload, timeout=self.timeout)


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
                release = {"x": last["x"], "y": last["y"], "buttons": 0}
                if "transport" in last:
                    release["transport"] = last["transport"]
                call("POST", "/mouse/abs", release)
            except Exception:
                pass
        raise
    return {"ok": True, "events": sent}


# --------------------------------------------------------------------------
# Doctor
# --------------------------------------------------------------------------
STATUS_FIELDS = ("version", "usb_mounted", "usb_suspended", "rssi", "ip",
                 "kbd_leds", "queue_depth", "events_sent", "uptime_ms",
                 "relay_configured", "relay_connected", "relay_state", "relay_error",
                 "ble_enabled", "ble_connected", "ble_slot", "ble_pairing", "ble_state")

RelayProbe = Callable[[str, bool], dict]


def check_relay(dongle: Dongle, probe: RelayProbe | None) -> dict:
    """Relay configuration and reachability. Never includes tokens."""
    if not dongle.relay_url:
        return {"ok": True, "relay_configured": False}
    result: dict = {
        "relay_configured": dongle.relay_configured,
        "relay_url": dongle.relay_url,
        "device_id": dongle.relay_device_id,
        "client_token_configured": bool(dongle.relay_client_token),
    }
    if not dongle.relay_configured or probe is None:
        result["ok"] = False
        result["problem"] = "relay incomplete (need relay_url, device_id and a client token)"
        return result
    try:
        health = probe("/health", False)
        result["relay_health"] = {
            "ok": bool(health.get("ok")),
            "reachable": True,
            "connected_devices": health.get("connected_devices"),
        }
    except HidctlError as exc:
        result["relay_health"] = {"ok": False, "reachable": False, "error": str(exc)}
        result["ok"] = False
        return result
    try:
        listing = probe("/devices", True)
        devices = listing.get("devices") if isinstance(listing, dict) else None
        devices = devices if isinstance(devices, list) else []
        result["device_connected"] = any(
            isinstance(d, dict) and d.get("id") == dongle.relay_device_id and d.get("connected")
            for d in devices)
    except HidctlError as exc:
        result["device_connected"] = None
        result["devices_error"] = str(exc)
    result["ok"] = bool(result["relay_health"]["ok"] and result.get("device_connected"))
    return result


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


def run_doctor(dongle: Dongle, call: Caller, relay_probe: RelayProbe | None = None) -> dict:
    """Read-only readiness summary. Never includes tokens, SSIDs or Wi-Fi passwords."""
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

    route = getattr(call, "route_used", None)
    if route:
        checks["health"]["route"] = route
    checks["relay"] = check_relay(dongle, relay_probe)

    usb_mounted = checks["status"].get("usb_mounted", checks["health"].get("usb_mounted"))
    ble_connected = checks["status"].get("ble_connected")
    transports = [name for name, up in (("usb", usb_mounted), ("ble", ble_connected)) if up]
    return {
        "ok": all(c.get("ok") for c in checks.values()),
        "ready": bool(checks["status"].get("ok") and transports),
        "transports": transports,
        "ble_slot": checks["status"].get("ble_slot"),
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
    ap.add_argument("--via", choices=VIA_CHOICES, default=os.environ.get("USB_HID_VIA") or "auto",
                    help="Route: auto (LAN, then relay if unreachable), lan, or relay "
                         "(default: $USB_HID_VIA or auto)")
    ap.add_argument("--transport", choices=TRANSPORT_CHOICES,
                    default=os.environ.get("USB_HID_TRANSPORT") or None,
                    help="HID output: auto (USB when mounted, else BLE), usb, or ble "
                         "(default: $USB_HID_TRANSPORT, else the firmware's auto). "
                         "Also accepted after HID subcommands.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    # Lets HID subcommands also take --transport after the subcommand name
    # without overriding the global value when it is absent.
    hid_parent = argparse.ArgumentParser(add_help=False)
    hid_parent.add_argument("--transport", choices=TRANSPORT_CHOICES, default=argparse.SUPPRESS,
                            help="HID output: auto, usb, or ble")

    sub.add_parser("list", help="Print discovered dongles as JSON (no secrets)")
    sub.add_parser("doctor", help="Read-only readiness check (secrets file, /health, /status, relay) as JSON")
    sub.add_parser("devices", help="List devices connected to the relay (GET <relay_url>/devices)")
    sub.add_parser("health", help="Unauthenticated liveness check")
    sub.add_parser("status", help="Authenticated device status")

    p_type = sub.add_parser("type", help="Type US-ASCII text", parents=[hid_parent])
    p_type.add_argument("text")
    p_type.add_argument("--delay-ms", type=int, default=12)

    p_key = sub.add_parser("key", help="Send a key combo such as cmd+space", parents=[hid_parent])
    p_key.add_argument("combo", help="e.g. 'cmd+space', 'ctrl+alt+del', 'enter', 'f12'")
    p_key.add_argument("--action", choices=["tap", "down", "up"], default="tap")
    p_key.add_argument("--hold-ms", type=int, default=20)

    p_cons = sub.add_parser("consumer", help="Tap a Consumer Control usage (media/TV/system)", parents=[hid_parent])
    p_cons.add_argument("usage", help="Name (" + ", ".join(CONSUMER_USAGES) + ") or 0xHEX")
    p_cons.add_argument("--hold-ms", type=int, default=40)

    sub.add_parser("release", help="Clear queue and release all keys/buttons/consumer usages", parents=[hid_parent])

    p_move = sub.add_parser("move", help="Relative mouse move", parents=[hid_parent])
    p_move.add_argument("dx", type=int)
    p_move.add_argument("dy", type=int)

    p_abs = sub.add_parser("abs", help="Absolute pointer move (0..32767 or --norm 0..1)", parents=[hid_parent])
    p_abs.add_argument("x", type=float)
    p_abs.add_argument("y", type=float)
    p_abs.add_argument("--norm", action="store_true", help="Interpret x,y as 0.0..1.0 normalized coordinates")

    p_click = sub.add_parser("click", help="Click, optionally at an absolute position", parents=[hid_parent])
    p_click.add_argument("--button", choices=list(BUTTONS.keys()), default="left")
    p_click.add_argument("--count", type=int, default=1)
    p_click.add_argument("--x", type=float, default=None)
    p_click.add_argument("--y", type=float, default=None)
    p_click.add_argument("--norm", action="store_true")

    p_drag = sub.add_parser("drag", help="Absolute press-move-release drag", parents=[hid_parent])
    p_drag.add_argument("--from-x", type=float, required=True)
    p_drag.add_argument("--from-y", type=float, required=True)
    p_drag.add_argument("--to-x", type=float, required=True)
    p_drag.add_argument("--to-y", type=float, required=True)
    p_drag.add_argument("--norm", action="store_true")
    p_drag.add_argument("--button", choices=DRAG_BUTTONS, default="left")
    p_drag.add_argument("--steps", type=int, default=12)

    p_scroll = sub.add_parser("scroll", help="Scroll wheel / horizontal pan", parents=[hid_parent])
    p_scroll.add_argument("wheel", type=int)
    p_scroll.add_argument("--pan", type=int, default=0)

    p_ble = sub.add_parser("ble", help="BLE host slots: slots, pair, select, disconnect, forget")
    ble_sub = p_ble.add_subparsers(dest="ble_cmd", required=True)
    ble_sub.add_parser("slots", help="List the six BLE host slots and the connection state")
    p_pair = ble_sub.add_parser("pair", help="Clear a slot's bond and advertise for pairing")
    p_pair.add_argument("slot", help=f"Slot 0-{BLE_SLOT_COUNT - 1}")
    p_pair.add_argument("--name", default=None, help="Label for the host, e.g. office-tv")
    p_pair.add_argument("--timeout-s", type=int, default=BLE_PAIR_TIMEOUT_DEFAULT,
                        help=f"Pairing window in seconds (1-{BLE_PAIR_TIMEOUT_MAX}, default "
                             f"{BLE_PAIR_TIMEOUT_DEFAULT})")
    p_select = ble_sub.add_parser("select", help="Switch BLE output to a paired slot")
    p_select.add_argument("slot_or_name")
    ble_sub.add_parser("disconnect", help="Drop the BLE link and stop advertising")
    p_forget = ble_sub.add_parser("forget", help="Delete a slot's bond and name")
    p_forget.add_argument("slot_or_name")

    sub.add_parser("bootsel", help="Reboot the dongle into the BOOTSEL USB bootloader")
    sub.add_parser("reboot", help="Reboot the dongle normally")
    return ap


ABS_COMMANDS = ("abs", "drag")


def _transport(args: argparse.Namespace) -> str | None:
    transport = getattr(args, "transport", None)
    if transport is not None and transport not in TRANSPORT_CHOICES:
        raise ValueError(f"transport must be one of {', '.join(TRANSPORT_CHOICES)}")
    return transport


def _with_transport(args: argparse.Namespace, payload: dict) -> dict:
    """Add "transport" when one was chosen explicitly (flag or $USB_HID_TRANSPORT)."""
    transport = _transport(args)
    if transport is not None:
        payload["transport"] = transport
    return payload


def _require_usb_for_abs(args: argparse.Namespace, what: str) -> None:
    if _transport(args) == "ble":
        raise ValueError(f"{what} needs the absolute pointer, which only exists on USB; "
                         "use --transport usb or auto, or relative 'move' over BLE")


def dispatch_ble(args: argparse.Namespace, call: Caller) -> dict:
    sub = args.ble_cmd
    if sub == "slots":
        return call("GET", "/ble/slots", None)
    if sub == "pair":
        if not 1 <= args.timeout_s <= BLE_PAIR_TIMEOUT_MAX:
            raise ValueError(f"--timeout-s must be 1-{BLE_PAIR_TIMEOUT_MAX}")
        payload: dict = {"slot": parse_ble_slot(args.slot), "timeout_s": args.timeout_s}
        if args.name is not None:
            payload["name"] = validate_ble_name(args.name)
        return call("POST", "/ble/pair", payload)
    if sub == "select":
        return call("POST", "/ble/select", ble_slot_selector(args.slot_or_name))
    if sub == "disconnect":
        return call("POST", "/ble/disconnect", {})
    if sub == "forget":
        return call("POST", "/ble/forget", ble_slot_selector(args.slot_or_name))
    raise ValueError(f"unknown ble command {sub!r}")


def dispatch(args: argparse.Namespace, call: Caller) -> dict:
    cmd = args.cmd
    if cmd == "ble":
        return dispatch_ble(args, call)
    if cmd in ABS_COMMANDS:
        _require_usb_for_abs(args, cmd)
    if cmd == "health":
        return call("GET", "/health", None)
    if cmd == "status":
        return call("GET", "/status", None)
    if cmd == "type":
        return call("POST", "/kbd/type", _with_transport(args, {"text": args.text, "delay_ms": args.delay_ms}))
    if cmd == "key":
        mods, keys = parse_combo(args.combo)
        return call("POST", "/kbd/key", _with_transport(args, {
            "modifiers": mods, "keys": keys, "action": args.action, "hold_ms": args.hold_ms,
        }))
    if cmd == "consumer":
        return call("POST", "/consumer/key", _with_transport(args, {
            "usage": parse_consumer(args.usage), "hold_ms": args.hold_ms,
        }))
    if cmd == "release":
        return call("POST", "/kbd/release", _with_transport(args, {}))
    if cmd == "move":
        return call("POST", "/mouse/move", _with_transport(args, {"dx": args.dx, "dy": args.dy}))
    if cmd == "abs":
        return call("POST", "/mouse/abs", _with_transport(args, {
            "x": to_abs_coord(args.x, args.norm), "y": to_abs_coord(args.y, args.norm),
        }))
    if cmd == "click":
        payload: dict = {"button": BUTTONS[args.button], "count": args.count}
        if (args.x is None) != (args.y is None):
            raise ValueError("click needs both --x and --y, or neither")
        if args.x is not None:
            _require_usb_for_abs(args, "click --x/--y")
            payload["x"] = to_abs_coord(args.x, args.norm)
            payload["y"] = to_abs_coord(args.y, args.norm)
        return call("POST", "/mouse/click", _with_transport(args, payload))
    if cmd == "drag":
        seq = drag_sequence(
            to_abs_coord(args.from_x, args.norm), to_abs_coord(args.from_y, args.norm),
            to_abs_coord(args.to_x, args.norm), to_abs_coord(args.to_y, args.norm),
            BUTTONS[args.button], args.steps,
        )
        return run_drag(call, [_with_transport(args, p) for p in seq])
    if cmd == "scroll":
        return call("POST", "/mouse/scroll", _with_transport(args, {"wheel": args.wheel, "pan": args.pan}))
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

        call = Router(dongle, args.via, timeout=args.timeout)

        def relay_probe(path: str, auth: bool) -> dict:
            return relay_request(dongle, "GET", path, None, timeout=args.timeout, auth=auth)

        if args.cmd == "doctor":
            report = run_doctor(dongle, call, relay_probe)
            print(json.dumps(report, indent=2))
            return 0 if report["ok"] else 1

        if args.cmd == "devices":
            if not dongle.relay_url:
                raise HidctlError("no relay configured (set relay_url in the secrets file or registry)")
            res = relay_request(dongle, "GET", "/devices", None, timeout=args.timeout)
            print(json.dumps(res, indent=2))
            return 0

        if args.via == "relay" and not dongle.relay_configured:
            raise HidctlError("--via relay needs relay_url, device_id and a relay client token")
        if args.via != "relay" and args.cmd != "health" and not dongle.token:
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
