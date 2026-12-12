#!/usr/bin/env python3
"""CLI client for Pico Hands, the Pico 2 W wireless USB + BLE HID dongle.

Pico Hands (``providers/usb-hid``) gives agents physical-layer keyboard,
mouse, touchscreen, gamepad, and remote-control input over the LAN or an
outbound relay. The
command names (``hidctl``, ``bin/machine-control hid``), registry platform
(``usb-hid``), and environment variables are unchanged from earlier releases.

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
manage the sixteen named BLE host slots (pair, select, disconnect, forget).
``led`` queries or sets the onboard LED mode (``auto``, ``off``, ``on``).
``usb on|off`` attaches or software-detaches the USB HID device (``auto``
then routes to BLE). ``batch`` sends an ordered, atomically validated
sequence of steps in one request; ``keepawake`` enables a subtle idle nudge.
``touch`` drives a single-touch HID touchscreen (tap, down/move/up, swipe)
and ``gamepad`` a standard HID gamepad (press, state, release), on USB or
BLE.

Routes (``--via``): ``lan`` talks to the dongle's HTTP API directly; ``relay``
goes through ``<relay_url>/d/<device_id>/...``; ``auto`` (default) tries the
LAN first with a short connect timeout and falls back to the relay only when
the LAN request was certainly not delivered (name resolution, connect, or
connect timeout failures; or any network failure of a GET). HTTP errors from
the dongle such as 400/401/429 never trigger a fallback.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import math
import os
import re
import socket
import ssl
import stat
import struct
import subprocess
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
LED_MODES = ("auto", "off", "on")
BLE_PROFILE_CHOICES = ("standard", "desktop", "full")
BLE_SLOT_COUNT = 16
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

# USB HID Consumer page (0x0C) usages. The firmware accepts the same names
# ({"key": "vol_up"}) and keeps an identical table (checked by tests).
CONSUMER_USAGES = {
    "power": 0x0030,
    "sleep": 0x0032,
    "menu": 0x0040,
    "menu_pick": 0x0041,
    "menu_up": 0x0042,
    "menu_down": 0x0043,
    "menu_left": 0x0044,
    "menu_right": 0x0045,
    "captions": 0x0061,
    "brightness_up": 0x006F,
    "brightness_down": 0x0070,
    "next": 0x00B5,
    "prev": 0x00B6,
    "stop": 0x00B7,
    "play_pause": 0x00CD,
    "mute": 0x00E2,
    "vol_up": 0x00E9,
    "vol_down": 0x00EA,
    "search": 0x0221,
    "home": 0x0223,
    "back": 0x0224,
}
# The firmware's report descriptor declares usages 0x000..0x3FF.
CONSUMER_USAGE_MAX = 0x03FF

BUTTONS = {"left": 1, "right": 2, "middle": 4, "back": 8, "forward": 16}
DRAG_BUTTONS = ("left", "right", "middle")

# POST /batch limits (must match firmware/main.c).
BATCH_MAX_STEPS = 64
BATCH_WAIT_MAX_MS = 5000
BATCH_TOTAL_WAIT_MAX_MS = 30000
BATCH_TEXT_MAX = 512
# Largest serialized step object the firmware copies out (BATCH_STEP_MAX - 1).
BATCH_STEP_MAX_BYTES = 1023
# Request body cap: the relay's default MAX_BODY_BYTES; the firmware accepts
# slightly more over the LAN.
BATCH_MAX_BYTES = 9216
# Usable HID event ring slots (firmware HID_QUEUE_CAP - 1). A batch whose
# expansion needs more can never be accepted, even on an idle dongle.
BATCH_QUEUE_SLOTS = 511
BATCH_OPS = ("key", "type", "mouse_move", "mouse_click", "mouse_abs", "mouse_scroll", "consumer", "wait",
             "touch_tap", "touch_down", "touch_move", "touch_up", "touch_swipe",
             "gamepad_state", "gamepad_press", "gamepad_release")

# Touchscreen digitizer and gamepad limits (must match firmware/main.c and
# firmware/hid_report_desc.h).
TOUCH_HOLD_DEFAULT_MS = 40
HOLD_MAX_MS = 5000
SWIPE_DURATION_MIN_MS = 20
SWIPE_DURATION_MAX_MS = 5000
SWIPE_DURATION_DEFAULT_MS = 250
SWIPE_STEPS_MIN = 2
SWIPE_STEPS_MAX = 40
SWIPE_STEPS_DEFAULT = 12
GAMEPAD_HOLD_DEFAULT_MS = 100
GAMEPAD_AXIS_MAX = 127
GAMEPAD_HAT_CENTER = 8
# HID button number (1..16) per name, in the Linux/Android evdev gamepad
# order (BTN_A, BTN_B, BTN_C, BTN_X, BTN_Y, BTN_Z, BTN_TL, BTN_TR, BTN_TL2,
# BTN_TR2, BTN_SELECT, BTN_START, BTN_MODE, BTN_THUMBL, BTN_THUMBR), so the
# names land on the matching buttons on Android, ChromeOS and Linux.
GAMEPAD_BUTTON_NUMBERS = {
    "a": 1, "b": 2, "c": 3, "x": 4, "y": 5, "z": 6,
    "lb": 7, "l1": 7, "rb": 8, "r1": 8,
    "lt": 9, "l2": 9, "rt": 10, "r2": 10,
    "select": 11, "back": 11, "start": 12, "menu": 12,
    "home": 13, "guide": 13, "l3": 14, "r3": 15,
    **{f"btn{n}": n for n in range(1, 17)},
}
# Hat switch values: 0..7 clockwise from up, 8 = centered.
GAMEPAD_HATS = {
    "up": 0, "n": 0, "up_right": 1, "ne": 1, "right": 2, "e": 2, "down_right": 3, "se": 3,
    "down": 4, "s": 4, "down_left": 5, "sw": 5, "left": 6, "w": 6, "up_left": 7, "nw": 7,
    "center": 8, "centre": 8, "none": 8,
}
GAMEPAD_DPAD = {"dpad_up": (0, -1), "dpad_down": (0, 1), "dpad_left": (-1, 0), "dpad_right": (1, 0)}
_DPAD_HAT = {(0, -1): 0, (1, -1): 1, (1, 0): 2, (1, 1): 3, (0, 1): 4, (-1, 1): 5, (-1, 0): 6, (-1, -1): 7}

KEEPAWAKE_INTERVAL_MIN = 5
KEEPAWAKE_INTERVAL_MAX = 3600


class HidctlError(Exception):
    """A user-facing error; the message never contains secret values."""


# --------------------------------------------------------------------------
# Parsing helpers
# --------------------------------------------------------------------------
def _combo_parts(combo: str) -> tuple[int, list[int]]:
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
        elif re.fullmatch(r"0x[0-9a-f]{1,2}", part):
            keys.append(int(part, 16))
        else:
            raise ValueError(f"Unknown key or modifier: {raw!r}")
    return mods, keys


def parse_combo(combo: str) -> tuple[int, list[int]]:
    mods, keys = _combo_parts(combo)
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
    """Return a BLE slot index 0..15 or raise ValueError."""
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


def _button_mask(value, where: str, lo: int = 1) -> int:
    if isinstance(value, str):
        if value.lower() not in BUTTONS:
            raise ValueError(f"{where}: unknown button {value!r} (use {', '.join(BUTTONS)} or a mask {lo}-31)")
        return BUTTONS[value.lower()]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{where}: button must be a name or an integer mask")
    if not lo <= value <= 31:
        raise ValueError(f"{where}: button mask {value} out of range ({lo}-31)")
    return value


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _batch_int(step: dict, key: str, lo: int, hi: int, where: str) -> None:
    """Checks an optional integer field in place (absent is fine)."""
    if key in step:
        value = step[key]
        if not _is_int(value) or not lo <= value <= hi:
            raise ValueError(f"{where}: {key} must be an integer {lo}..{hi}, got {value!r}")


def _batch_transport(step: dict, where: str) -> None:
    if "transport" in step and (not isinstance(step["transport"], str)
                                or step["transport"] not in TRANSPORT_CHOICES):
        raise ValueError(f"{where}: transport must be one of {', '.join(TRANSPORT_CHOICES)}")


# Fields each POST /batch op accepts (firmware/main.c batch_step_*), plus
# hidctl-only conveniences that normalize_batch() translates away ("norm").
BATCH_MOVE_MAX = 127 * 64
BATCH_FIELDS = {
    "key": {"key", "keys", "modifiers", "hold_ms", "action"},
    "type": {"text", "delay_ms"},
    "mouse_move": {"dx", "dy", "wheel", "pan", "buttons"},
    "mouse_click": {"button", "count", "hold_ms"},
    "mouse_abs": {"x", "y", "button", "buttons", "click", "norm"},
    "mouse_scroll": {"dy", "dx", "wheel", "pan"},
    "consumer": {"usage", "key", "hold_ms"},
    "wait": {"ms"},
    "touch_tap": {"x", "y", "hold_ms", "norm"},
    "touch_down": {"x", "y", "norm"},
    "touch_move": {"x", "y", "norm"},
    "touch_up": {"x", "y", "norm"},
    "touch_swipe": {"x1", "y1", "x2", "y2", "duration_ms", "steps", "norm"},
    "gamepad_state": {"buttons", "hat", "lx", "ly", "rx", "ry"},
    "gamepad_press": {"buttons", "hat", "hold_ms"},
    "gamepad_release": set(),
}


def _normalize_key_step(step: dict, where: str) -> None:
    if "key" in step and "keys" in step:
        raise ValueError(f"{where}: use key or keys, not both")
    _batch_int(step, "modifiers", 0, 255, where)
    _batch_int(step, "hold_ms", 4, 2000, where)
    action = step.get("action", "tap")
    if action not in ("tap", "down", "up") or not isinstance(action, str):
        raise ValueError(f"{where}: action must be tap, down or up")
    mods = step.get("modifiers", 0)
    keys: list[int] | None = None
    translated = False  # key names were turned into modifiers + keycodes
    if "key" in step:
        key = step["key"]
        if isinstance(key, str):
            try:
                combo_mods, keys = _combo_parts(key)
            except ValueError as exc:
                raise ValueError(f"{where}: {exc}") from None
            mods |= combo_mods
            translated = True
            step.pop("key")
        elif not _is_int(key) or not 0 <= key <= 255:
            raise ValueError(f"{where}: key must be a key combo string or a keycode 0..255")
    elif "keys" in step:
        raw = step["keys"]
        if not isinstance(raw, list):
            raise ValueError(f"{where}: keys must be a list of key names or keycodes")
        if any(isinstance(k, str) for k in raw):
            if not all(isinstance(k, str) for k in raw):
                raise ValueError(f"{where}: keys must be all key names or all keycodes")
            try:
                combo_mods, keys = _combo_parts("+".join(raw))
            except ValueError as exc:
                raise ValueError(f"{where}: {exc}") from None
            mods |= combo_mods
            translated = True
        else:
            if not all(_is_int(k) and 0 <= k <= 255 for k in raw):
                raise ValueError(f"{where}: keys must be keycodes 0..255")
            keys = list(raw)
    if keys is not None:
        if len(keys) > 6:
            raise ValueError(f"{where}: at most 6 keys per step (got {len(keys)})")
        if keys:
            step["keys"] = keys
        else:
            step.pop("keys", None)
    if translated:
        step["modifiers"] = mods
    if action != "up" and "key" not in step and not step.get("keys") and not mods:
        raise ValueError(f"{where}: key step needs key, keys or modifiers")


def _normalize_abs_step(step: dict, where: str, batch_transport) -> None:
    transport = step.get("transport", batch_transport)
    if transport == "ble":
        raise ValueError(f"{where}: mouse_abs needs the absolute pointer, which only exists on USB")
    norm = step.pop("norm", False)
    if not isinstance(norm, bool):
        raise ValueError(f"{where}: norm must be true or false")
    for axis in ("x", "y"):
        if axis not in step:
            continue
        value = step[axis]
        if norm:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
                raise ValueError(f"{where}: {axis} must be a number 0..1 with norm, got {value!r}")
            step[axis] = to_abs_coord(float(value), True)
        elif not _is_int(value) or not 0 <= value <= ABS_MAX:
            raise ValueError(f"{where}: {axis} must be an integer 0..{ABS_MAX} "
                             f"(or a 0..1 fraction with norm), got {value!r}")
    if "button" in step:
        step["button"] = _button_mask(step["button"], where)
    if "buttons" in step:
        step["buttons"] = _button_mask(step["buttons"], where, lo=0)
    if "click" in step and not isinstance(step["click"], bool):
        raise ValueError(f"{where}: click must be true or false")


def _normalize_consumer_step(step: dict, where: str) -> None:
    if "key" in step and "usage" in step:
        raise ValueError(f"{where}: use usage or key, not both")
    _batch_int(step, "hold_ms", 4, 2000, where)
    if "key" in step:
        value = step.pop("key")
        if not isinstance(value, str):
            raise ValueError(f"{where}: key must be a consumer key name")
    elif "usage" in step:
        value = step["usage"]
    else:
        raise ValueError(f"{where}: consumer step needs usage or key")
    if isinstance(value, str):
        try:
            step["usage"] = parse_consumer(value)
        except ValueError as exc:
            raise ValueError(f"{where}: {exc}") from None
    elif not _is_int(value) or not 1 <= value <= CONSUMER_USAGE_MAX:
        raise ValueError(f"{where}: usage must be a name or an integer 1..0x{CONSUMER_USAGE_MAX:04X}")


def touch_coord(value, norm: bool, where: str) -> int:
    """A touchscreen coordinate: raw 0..32767, or a 0..1 fraction with norm."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{where} must be a number, got {value!r}")
    if norm:
        if not 0 <= value <= 1:
            raise ValueError(f"{where} must be a number 0..1 with norm, got {value!r}")
        return to_abs_coord(float(value), True)
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{where} must be an integer 0..{ABS_MAX} (or a 0..1 fraction with norm), "
                             f"got {value!r}")
        value = int(value)
    if not 0 <= value <= ABS_MAX:
        raise ValueError(f"{where} must be an integer 0..{ABS_MAX} (or a 0..1 fraction with norm), got {value!r}")
    return value


def parse_hat(value) -> int:
    """Hat switch value 0..8 from an integer or a direction name."""
    if _is_int(value):
        if not 0 <= value <= GAMEPAD_HAT_CENTER:
            raise ValueError(f"hat must be 0..{GAMEPAD_HAT_CENTER} (8 = center), got {value!r}")
        return value
    if isinstance(value, str):
        text = value.strip().lower().replace("-", "_")
        if re.fullmatch(r"\d+", text):
            return parse_hat(int(text))
        if text in GAMEPAD_HATS:
            return GAMEPAD_HATS[text]
    raise ValueError(f"unknown hat {value!r}: use 0..8 or one of {', '.join(GAMEPAD_HATS)}")


def parse_gamepad_buttons(value) -> tuple[int, int | None]:
    """(button mask, hat or None) from names ("a+b", ["a", "dpad_up"],
    "btn16"), an integer 0..65535 mask, or a "0x..." mask string. dpad_*
    names set the hat. Bare decimal strings are rejected as ambiguous
    (button number or mask); use btnN or 0xMASK."""
    if _is_int(value):
        if not 0 <= value <= 0xFFFF:
            raise ValueError(f"buttons mask must be 0..65535, got {value!r}")
        return value, None
    if isinstance(value, str):
        text = value.strip().lower()
        if re.fullmatch(r"0x[0-9a-f]{1,4}", text):
            return parse_gamepad_buttons(int(text, 16))
        tokens = [t for t in re.split(r"[+,\s]+", text) if t]
    elif isinstance(value, list) and all(isinstance(t, str) for t in value):
        tokens = [t for item in value for t in re.split(r"[+,\s]+", item.strip().lower()) if t]
    else:
        raise ValueError("buttons must be names, a list of names, or a 0..65535 mask")
    mask, dx, dy, dpad = 0, 0, 0, False
    for raw in tokens:
        name = raw.replace("-", "_")
        if name.isdigit():
            raise ValueError(f"ambiguous button {raw!r}: use btn{name} for a button number "
                             "or a 0xMASK string for a mask")
        if name in GAMEPAD_BUTTON_NUMBERS:
            mask |= 1 << (GAMEPAD_BUTTON_NUMBERS[name] - 1)
        elif name in GAMEPAD_DPAD:
            ddx, ddy = GAMEPAD_DPAD[name]
            if (ddx and dx == -ddx) or (ddy and dy == -ddy):
                raise ValueError(f"opposite d-pad directions in {value!r}")
            dx, dy, dpad = dx or ddx, dy or ddy, True
        else:
            names = ", ".join(sorted(set(GAMEPAD_BUTTON_NUMBERS) - {f"btn{n}" for n in range(1, 17)}))
            raise ValueError(f"unknown gamepad button {raw!r}: use {names}, btn1..btn16, or dpad_up/down/left/right")
    return mask, (_DPAD_HAT[(dx, dy)] if dpad else None)


def _normalize_touch_step(step: dict, op: str, where: str) -> None:
    norm = step.pop("norm", False)
    if not isinstance(norm, bool):
        raise ValueError(f"{where}: norm must be true or false")
    axes = ("x1", "y1", "x2", "y2") if op == "touch_swipe" else ("x", "y")
    for axis in axes:
        if axis in step:
            try:
                step[axis] = touch_coord(step[axis], norm, axis)
            except ValueError as exc:
                raise ValueError(f"{where}: {exc}") from None
        elif op != "touch_up":
            raise ValueError(f"{where}: {op} needs {' and '.join(axes)}")
    if op == "touch_tap":
        _batch_int(step, "hold_ms", 1, HOLD_MAX_MS, where)
    elif op == "touch_swipe":
        _batch_int(step, "duration_ms", SWIPE_DURATION_MIN_MS, SWIPE_DURATION_MAX_MS, where)
        _batch_int(step, "steps", SWIPE_STEPS_MIN, SWIPE_STEPS_MAX, where)


def _normalize_gamepad_step(step: dict, op: str, where: str) -> None:
    hat = None
    try:
        if "hat" in step:
            hat = parse_hat(step["hat"])
        if "buttons" in step:
            mask, dpad_hat = parse_gamepad_buttons(step["buttons"])
            if dpad_hat is not None:
                if hat is not None:
                    raise ValueError("use dpad_* buttons or hat, not both")
                hat = dpad_hat
            step["buttons"] = mask
    except ValueError as exc:
        raise ValueError(f"{where}: {exc}") from None
    if hat is not None:
        step["hat"] = hat
    for axis in ("lx", "ly", "rx", "ry"):
        _batch_int(step, axis, -GAMEPAD_AXIS_MAX, GAMEPAD_AXIS_MAX, where)
    if op == "gamepad_press":
        _batch_int(step, "hold_ms", 1, HOLD_MAX_MS, where)
        if not step.get("buttons") and step.get("hat", GAMEPAD_HAT_CENTER) == GAMEPAD_HAT_CENTER:
            raise ValueError(f"{where}: gamepad_press needs buttons or a hat direction")


def _normalize_step(raw, where: str, batch_transport) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: step must be an object")
    step = dict(raw)
    op = step.get("op")
    if not isinstance(op, str) or op not in BATCH_OPS:
        raise ValueError(f"{where}: op must be one of {', '.join(BATCH_OPS)}")
    unknown = set(step) - BATCH_FIELDS[op] - {"op", "transport"}
    if unknown:
        raise ValueError(f"{where}: unknown field(s) for {op}: {', '.join(sorted(map(str, unknown)))}")
    _batch_transport(step, where)
    if op == "key":
        _normalize_key_step(step, where)
    elif op == "type":
        text = step.get("text")
        if not isinstance(text, str):
            raise ValueError(f"{where}: type needs a text string")
        if len(text) > BATCH_TEXT_MAX:
            raise ValueError(f"{where}: text longer than {BATCH_TEXT_MAX} characters")
        if any(ord(c) > 0x7E or (ord(c) < 0x20 and c not in "\b\t\n\r") for c in text):
            raise ValueError(f"{where}: text must be printable US-ASCII (plus \\b \\t \\n \\r)")
        _batch_int(step, "delay_ms", 4, 200, where)
    elif op == "mouse_move":
        for key in ("dx", "dy", "wheel", "pan"):
            _batch_int(step, key, -BATCH_MOVE_MAX, BATCH_MOVE_MAX, where)
        if "buttons" in step:
            step["buttons"] = _button_mask(step["buttons"], where, lo=0)
    elif op == "mouse_click":
        if "button" in step:
            step["button"] = _button_mask(step["button"], where)
        _batch_int(step, "count", 1, 3, where)
        _batch_int(step, "hold_ms", 4, 2000, where)
    elif op == "mouse_abs":
        _normalize_abs_step(step, where, batch_transport)
    elif op == "mouse_scroll":
        if "dy" in step and "wheel" in step:
            raise ValueError(f"{where}: use dy or wheel, not both")
        if "dx" in step and "pan" in step:
            raise ValueError(f"{where}: use dx or pan, not both")
        for key in ("dy", "dx", "wheel", "pan"):
            _batch_int(step, key, -127, 127, where)
    elif op == "consumer":
        _normalize_consumer_step(step, where)
    elif op == "wait":
        ms = step.get("ms")
        if not _is_int(ms) or not 0 <= ms <= BATCH_WAIT_MAX_MS:
            raise ValueError(f"{where}: wait ms must be an integer 0-{BATCH_WAIT_MAX_MS}")
    elif op.startswith("touch_"):
        _normalize_touch_step(step, op, where)
    elif op.startswith("gamepad_"):
        _normalize_gamepad_step(step, op, where)
    return step


def _move_events(step: dict, keys: tuple[str, ...]) -> int:
    """mouse_move expansion: one report per <=127-unit slice of the largest
    axis, at least one (firmware batch_step_mouse_move)."""
    largest = max((abs(step.get(k, 0)) for k in keys), default=0)
    return min(64, max(1, -(-largest // 127)))


def batch_step_events(step: dict) -> int:
    """Firmware HID events (queue slots) one normalized batch step expands
    to, exactly as firmware/main.c's batch_step_* emit them."""
    op = step["op"]
    if op == "key":
        return 2 if step.get("action", "tap") == "tap" else 1
    if op == "type":
        return 2 * len(step["text"])
    if op == "mouse_move":
        return _move_events(step, ("dx", "dy", "wheel", "pan"))
    if op == "mouse_click":
        return 2 * step.get("count", 1)
    if op == "mouse_abs":
        return 3 if step.get("click") else 1
    if op == "wait":
        return 1 if step["ms"] > 0 else 0
    if op == "consumer":
        return 2
    if op == "touch_tap":
        return 2
    if op == "touch_swipe":
        return step.get("steps", SWIPE_STEPS_DEFAULT) + 2
    if op == "gamepad_press":
        return 2
    if op in ("mouse_scroll", "touch_down", "touch_move", "touch_up", "gamepad_state", "gamepad_release"):
        return 1
    raise ValueError(f"unknown op {op!r}")


def batch_event_count(body: dict) -> int:
    """Total firmware HID events a normalized POST /batch body enqueues (the
    firmware's "events" reply)."""
    return sum(batch_step_events(step) for step in body["steps"])


def normalize_batch(data, transport: str | None = None) -> dict:
    """Validate a batch and translate hidctl conveniences into the firmware's
    POST /batch body. Raises ValueError without sending anything.

    Accepts ``{"transport": ..., "steps": [...]}`` or a bare list of steps.
    Conveniences: ``key`` as a combo string ("cmd+space"), button names,
    consumer names or 0xHEX strings, ``mouse_abs`` / ``touch_*``
    ``"norm": true``, and gamepad button, d-pad and hat names.
    An explicit batch-level ``transport`` wins over ``transport``."""
    if isinstance(data, list):
        data = {"steps": data}
    if not isinstance(data, dict):
        raise ValueError("batch must be a JSON object with \"steps\" or a list of steps")
    unknown = set(data) - {"steps", "transport"}
    if unknown:
        raise ValueError(f"unknown batch field(s): {', '.join(sorted(unknown))}")
    steps = data.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("batch needs a non-empty \"steps\" list")
    if len(steps) > BATCH_MAX_STEPS:
        raise ValueError(f"batch has {len(steps)} steps (max {BATCH_MAX_STEPS})")
    out: dict = {}
    batch_transport = data["transport"] if "transport" in data else transport
    if "transport" in data or batch_transport is not None:
        if not isinstance(batch_transport, str) or batch_transport not in TRANSPORT_CHOICES:
            raise ValueError(f"batch transport must be one of {', '.join(TRANSPORT_CHOICES)}")
        out["transport"] = batch_transport
    total_wait = 0
    norm_steps = []
    for i, raw in enumerate(steps):
        step = _normalize_step(raw, f"steps[{i}]", batch_transport)
        if step["op"] == "wait":
            total_wait += step["ms"]
            if total_wait > BATCH_TOTAL_WAIT_MAX_MS:
                raise ValueError(f"batch waits total more than {BATCH_TOTAL_WAIT_MAX_MS} ms")
        # Same compact encoding call() sends, so this is the firmware's view.
        step_size = len(json.dumps(step, separators=(",", ":")).encode("utf-8"))
        if step_size > BATCH_STEP_MAX_BYTES:
            raise ValueError(f"steps[{i}]: step is {step_size} bytes serialized "
                             f"(max {BATCH_STEP_MAX_BYTES}); split it")
        norm_steps.append(step)
    out["steps"] = norm_steps
    size = len(json.dumps(out, separators=(",", ":")).encode("utf-8"))
    if size > BATCH_MAX_BYTES:
        raise ValueError(f"batch body is {size} bytes (max {BATCH_MAX_BYTES}); split it")
    events = batch_event_count(out)
    if events > BATCH_QUEUE_SLOTS:
        raise ValueError(f"batch expands to {events} HID events, more than the dongle's "
                         f"{BATCH_QUEUE_SLOTS} queue slots; split it")
    return out


def load_batch_source(json_text: str | None, file: str | None, stdin=None):
    """Read batch JSON from --json, --file (``-`` = stdin), or stdin."""
    if json_text is not None and file is not None:
        raise ValueError("use --json or --file, not both")
    if json_text is not None:
        text, where = json_text, "--json"
    elif file is not None and file != "-":
        try:
            text = _expand(file).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"cannot read batch file {file}: {exc.__class__.__name__}") from None
        where = file
    else:
        stream = stdin if stdin is not None else sys.stdin
        if stream.isatty():
            raise ValueError("batch needs --json, --file, or JSON on stdin")
        text, where = stream.read(), "stdin"
    try:
        return json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid batch JSON from {where}: {exc.msg} at line {exc.lineno}") from None
    except _DuplicateKey as exc:
        raise ValueError(f"invalid batch JSON from {where}: duplicate key {exc.args[0]!r}") from None


class _DuplicateKey(Exception):
    pass


def _reject_duplicate_keys(pairs):
    """json object_pairs_hook: a repeated key is ambiguous (Python keeps the
    last value, the firmware reads the first), so reject it."""
    out = {}
    for key, value in pairs:
        if key in out:
            raise _DuplicateKey(key)
        out[key] = value
    return out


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

    def __init__(self, status: int, message: str, error: str | None = None):
        super().__init__(message)
        self.status = status
        self.error = error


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
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8") if payload is not None else None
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
        error = None
        try:
            body = json.loads(text)
            if isinstance(body, dict) and isinstance(body.get("error"), str):
                error = body["error"]
        except json.JSONDecodeError:
            pass
        raise HttpStatusError(status, f"HTTP {status} from {url}: {text}", error)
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

    @property
    def prefers_relay(self) -> bool:
        return self.via == "relay" or (
            self.via == "auto" and not self.dongle.token and self.dongle.relay_configured
        )

    def __call__(self, method: str, path: str, payload: dict | None, *, timeout: float | None = None) -> dict:
        timeout = self.timeout if timeout is None else min(timeout, self.timeout)
        if self.prefers_relay:
            return self._relay(method, path, payload, timeout)
        if self.via == "lan" or not self.dongle.relay_configured:
            self.route_used = "lan"
            return api_call(self.dongle, method, path, payload, timeout=timeout)
        if self.lan_error is None:
            try:
                res = api_call(self.dongle, method, path, payload, timeout=timeout,
                               connect_timeout=min(self.connect_timeout, timeout))
                self.route_used = "lan"
                return res
            except UnreachableError as exc:
                # Sticky for the rest of this invocation (e.g. a drag sequence).
                self.lan_error = str(exc)
                print(f"note: LAN unreachable ({exc}); using relay {self.dongle.relay_base}",
                      file=sys.stderr)
        return self._relay(method, path, payload, timeout)

    def _relay(self, method: str, path: str, payload: dict | None, timeout: float) -> dict:
        self.route_used = "relay"
        return relay_call(self.dongle, method, path, payload, timeout=timeout)


Caller = Callable[[str, str, "dict | None"], dict]

OTA_CHUNK_BYTES = 4096
OTA_SLOT_BYTES = 0x1FC000
UF2_FLASH_BASE = 0x10000000
UF2_RP2350_ARM_S = 0xE48BFF59


def uf2_to_bin(uf2: bytes) -> bytes:
    """Extract a contiguous, XIP-linked RP2350 ARM Secure image from UF2."""
    if not uf2 or len(uf2) % 512:
        raise ValueError("UF2 file must contain complete 512-byte blocks")
    pages: dict[int, bytes] = {}
    expected_blocks = None
    for pos in range(0, len(uf2), 512):
        block = uf2[pos:pos + 512]
        magic, magic2, flags, address, size, index, count, family = struct.unpack_from("<8I", block)
        if (magic, magic2, struct.unpack_from("<I", block, 508)[0]) != (0x0A324655, 0x9E5D5157, 0x0AB16F30):
            raise ValueError("invalid UF2 magic")
        # Pico SDK can prefix an absolute erratum E10 block. It is outside
        # the application image and must never be sent to the OTA target.
        if (pos == 0 and family == 0xE48BFF57 and index == 0 and count == 2 and size == 256
                and address in (0x103FFF00, 0x10FFFF00) and block[32:288] == b"\xef" * 256
                and (flags == 0x2000 or (flags == 0xA000 and block[288:292] == b"\x04\xe3\x57\x99"))):
            continue
        if family != UF2_RP2350_ARM_S or flags != 0x2000:
            raise ValueError("UF2 requires the rp2350-arm-s family")
        if count > OTA_SLOT_BYTES // 256:
            raise ValueError("UF2 image exceeds a Pico Hands OTA slot")
        if expected_blocks is None:
            expected_blocks = count
        if size != 256 or count != expected_blocks or index >= count or index in pages:
            raise ValueError("invalid or duplicate RP2350 UF2 block")
        if address != UF2_FLASH_BASE + index * 256:
            raise ValueError("UF2 image has gaps or is not linked at the XIP base")
        pages[index] = block[32:288]
    if not pages or len(pages) != expected_blocks:
        raise ValueError("UF2 image has missing blocks")
    return b"".join(pages[index] for index in range(len(pages)))


def read_ota_image(path: Path) -> bytes:
    suffix = path.suffix.lower()
    if suffix not in (".bin", ".uf2"):
        raise ValueError("OTA image must be a .bin or .uf2 file")
    limit = OTA_SLOT_BYTES if suffix == ".bin" else 2 * OTA_SLOT_BYTES + 512
    try:
        with path.open("rb") as image_file:
            image = image_file.read(limit + 1)
    except OSError as exc:
        raise HidctlError(f"cannot read OTA image {path}: {exc.strerror}") from None
    if len(image) > limit:
        raise ValueError("image exceeds a Pico Hands OTA slot")
    if suffix == ".uf2":
        image = uf2_to_bin(image)
    if len(image) < 256:
        raise ValueError("OTA image must be at least 256 bytes")
    return image


def ota_post(call: Caller, path: str, payload: dict, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        try:
            reply = call("POST", path, payload)
        except HttpStatusError as exc:
            remaining = deadline - time.monotonic()
            if exc.status != 409 or exc.error != "ota write busy" or remaining <= 0:
                raise
            time.sleep(min(0.05, remaining))
            continue
        if reply.get("ok") is not True:
            raise HidctlError(f"unexpected reply to {path}")
        return reply


def wait_for_ota(call: Caller, target: int, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    started_on_lan = isinstance(call, Router) and call.route_used == "lan"

    def poll(path: str) -> dict:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {}
        if isinstance(call, Router):
            return call("GET", path, None, timeout=remaining)
        return call("GET", path, None)

    while time.monotonic() < deadline:
        if started_on_lan:
            # LAN can temporarily fail during the reboot. Recheck it even
            # if one poll fell back to the relay.
            call.lan_error = None
        try:
            device = poll("/status")
            ota = poll("/ota/status")
            if (device.get("ok") is True and ota.get("ok") is True
                    and device.get("ota_active_partition") == target
                    and ota.get("active_partition") == target
                    and device.get("ota_pending_buy") is False and ota.get("pending_buy") is False):
                return {"confirmed": True, "active_partition": target, "version": device.get("version")}
        except UnreachableError:
            pass
        except HttpStatusError as exc:
            if exc.status not in (502, 503, 504):
                raise
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.5, remaining))
    raise HidctlError(f"OTA partition {target} did not confirm within {timeout:g} s")


OTA_BUILD_SCRIPT = Path(__file__).resolve().parent / "build-and-flash.py"
OTA_DEFAULT_UF2 = Path(__file__).resolve().parent.parent / "firmware" / "build" / "pico_wireless_hid.uf2"


def run_ota_build(secrets_file: Path, *, clean: bool = False) -> Path:
    """Build pico_wireless_hid.uf2 via build-and-flash.py --build-only.

    Compiler output is sent to stderr so hidctl stdout remains valid JSON.
    """
    cmd = [sys.executable, str(OTA_BUILD_SCRIPT), "--build-only", "--secrets", str(secrets_file)]
    if clean:
        cmd.append("--clean")
    res = subprocess.run(cmd, stdout=sys.stderr, check=False)
    if res.returncode != 0:
        raise HidctlError(f"firmware build failed (exit {res.returncode})")
    if not OTA_DEFAULT_UF2.is_file():
        raise HidctlError(f"expected built firmware image not found: {OTA_DEFAULT_UF2}")
    return OTA_DEFAULT_UF2


def _ota_preflight(call: Caller) -> tuple[int, int]:
    status = call("GET", "/ota/status", None)
    if status.get("partition_table") is not True:
        raise HidctlError("no OTA partition table; provision the dongle in USB BOOTSEL first")
    target, capacity = status.get("target_partition"), status.get("target_size")
    if not _is_int(target) or target not in (0, 1) or not _is_int(capacity) or capacity <= 0:
        raise HidctlError("dongle has no safe inactive OTA partition")
    if status.get("pending_buy") or status.get("state") == "rebooting":
        raise HidctlError("another OTA boot is in progress")
    return target, capacity


def _ota_upload_and_commit(call: Caller, image: bytes, target: int, capacity: int, *,
                           chunk_bytes: int, wait: bool, timeout_s: float, dry_run: bool) -> dict:
    if len(image) > capacity:
        raise HidctlError(f"image has {len(image)} bytes; OTA target holds {capacity}")
    digest = hashlib.sha256(image).hexdigest()
    if dry_run:
        return {"ok": True, "dry_run": True, "size": len(image), "sha256": digest,
                "target_partition": target, "chunk_bytes": chunk_bytes}

    ota_post(call, "/ota/begin", {"size": len(image), "sha256": digest}, timeout_s)
    for offset in range(0, len(image), chunk_bytes):
        chunk = image[offset:offset + chunk_bytes]
        data = base64.b64encode(chunk).decode("ascii")
        ota_post(call, "/ota/chunk", {"offset": offset, "data": data}, timeout_s)
        received = offset + len(chunk)
        if received == len(image) or received // 65536 != offset // 65536:
            print(f"OTA upload: {received}/{len(image)} bytes", file=sys.stderr)

    reply = ota_post(call, "/ota/commit", {}, timeout_s)
    if reply.get("rebooting") != "ota" or reply.get("target_partition") != target:
        raise HidctlError("unexpected OTA commit reply")
    if wait:
        reply.update(wait_for_ota(call, target, timeout_s))
    return reply


def dispatch_ota(args: argparse.Namespace, call: Caller) -> dict:
    if args.ota_cmd == "status":
        return call("GET", "/ota/status", None)
    if args.ota_cmd == "abort":
        return call("POST", "/ota/abort", {})
    if not 1 <= args.chunk_bytes <= OTA_CHUNK_BYTES:
        raise ValueError(f"--chunk-bytes must be 1-{OTA_CHUNK_BYTES}")
    if not math.isfinite(args.timeout_s) or args.timeout_s <= 0:
        raise ValueError("--timeout-s must be finite and positive")

    if args.ota_cmd == "build-and-flash":
        target, capacity = _ota_preflight(call)
        secrets_file = (
            call.dongle.secrets_file
            if isinstance(call, Router)
            else Path(os.path.expanduser(args.secrets or os.environ.get("USB_HID_SECRETS_FILE") or DEFAULT_SECRETS))
        )
        uf2_path = run_ota_build(secrets_file, clean=args.clean)
        image = read_ota_image(uf2_path)
        reply = _ota_upload_and_commit(
            call, image, target, capacity,
            chunk_bytes=args.chunk_bytes, wait=not args.no_wait,
            timeout_s=args.timeout_s, dry_run=args.dry_run,
        )
        reply["built"] = True
        reply["image"] = str(uf2_path)
        return reply

    image = read_ota_image(args.path)
    target, capacity = _ota_preflight(call)
    return _ota_upload_and_commit(
        call, image, target, capacity,
        chunk_bytes=args.chunk_bytes, wait=args.wait,
        timeout_s=args.timeout_s, dry_run=args.dry_run,
    )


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
STATUS_FIELDS = ("version", "usb_mounted", "usb_suspended", "usb_enabled", "rssi", "ip",
                 "kbd_leds", "queue_depth", "events_sent", "uptime_ms",
                 "relay_configured", "relay_connected", "relay_state", "relay_error",
                 "ble_enabled", "ble_connected", "ble_slot", "ble_pairing", "ble_state",
                 "ble_adv_mode", "ble_profile", "ble_cccd_mask", "ble_last_send_status",
                 "ble_connect_count", "ble_last_connected_ms",
                 "ble_last_disconnect_reason",
                 "keepawake_enabled", "keepawake_interval_s", "keepawake_transport", "keepawake_nudges",
                 "touch_down", "gamepad_active", "ota_partition_table", "ota_active_partition",
                 "ota_pending_buy", "ota_ready", "led_mode", "led_on")

# Common HCI disconnect reasons (Bluetooth Core Vol 1 Part F).
HCI_REASONS = {
    0x05: "authentication failure",
    0x08: "connection timeout (host out of range or asleep)",
    0x13: "remote user terminated (host disconnected)",
    0x14: "remote device terminated: low resources",
    0x15: "remote device terminated: power off",
    0x16: "connection terminated by Pico Hands (select/pair/forget/verify)",
    0x1A: "unsupported remote feature",
    0x22: "LL response timeout",
    0x3B: "unacceptable connection parameters",
    0x3D: "MIC failure (bond keys mismatch; re-pair the slot)",
    0x3E: "connection failed to be established",
}

M6_VERSION = (0, 5, 0)
M7_VERSION = (0, 6, 0)


def _version_tuple(text) -> tuple | None:
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(text or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def doctor_diagnostics(status: dict) -> list[str]:
    """Plain-language guidance from a /status summary (never secrets)."""
    notes: list[str] = []
    version = _version_tuple(status.get("version"))
    if version is not None and version < M6_VERSION:
        notes.append(f"firmware {status.get('version')} predates 0.5.0: usb on|off, batch, keepawake, "
                     "named consumer keys, and BLE health telemetry need a reflash")
    if version is not None and version < M7_VERSION:
        notes.append(f"firmware {status.get('version')} predates 0.6.0: touch and gamepad need a reflash")
    if status.get("ota_pending_buy"):
        notes.append("OTA trial boot is awaiting Wi-Fi confirmation")
    elif status.get("ota_partition_table") is False:
        notes.append("OTA requires one-time A/B partition provisioning in USB BOOTSEL")
    elif status.get("ota_ready") is False:
        notes.append("OTA is unavailable; run 'hid ota status' for details")
    usb_enabled = status.get("usb_enabled")
    if usb_enabled is False:
        notes.append("USB HID is software-detached (hid usb off); 'auto' routes to BLE. "
                     "Run 'hid usb on' to re-attach")
    elif status.get("usb_mounted") is False and usb_enabled is not False:
        notes.append("USB is not mounted: check the cable/host port, or the host may be powered off")
    if status.get("usb_suspended"):
        notes.append("USB host is suspended (asleep); the next report sends a remote wakeup")
    if status.get("ble_enabled"):
        adv = status.get("ble_adv_mode")
        reason = status.get("ble_last_disconnect_reason") or 0
        if not status.get("ble_connected"):
            if status.get("ble_pairing"):
                notes.append(f"BLE slot {status.get('ble_slot')} is in pairing mode; pair it from the host's "
                             "Bluetooth settings")
            elif adv in ("directed", "undirected"):
                notes.append(f"BLE slot {status.get('ble_slot')} is advertising ({adv}) but its host is not "
                             "connected: wake the host and make sure Bluetooth is on")
            elif adv == "off" and status.get("ble_state") == "idle":
                notes.append("BLE is idle (no paired slot selected, or 'hid ble disconnect'); "
                             "use 'hid ble select' or 'hid ble pair'")
        if reason:
            name = HCI_REASONS.get(reason, "see Bluetooth Core error codes")
            notes.append(f"last BLE disconnect reason 0x{reason:02X}: {name}")
        send_err = status.get("ble_last_send_status")
        if send_err:
            notes.append(f"last BLE HID report send failed with BTstack status 0x{int(send_err):02X}")
        if status.get("ble_connect_count") == 0 and not status.get("ble_connected"):
            notes.append("no verified BLE connection since boot")
    if status.get("touch_down"):
        notes.append("a touch contact is held down; 'hid touch up' or 'hid release' lifts it")
    if status.get("gamepad_active"):
        notes.append("the gamepad holds buttons or stick input; 'hid gamepad release' returns it to neutral")
    if status.get("keepawake_enabled"):
        notes.append(f"keep-awake is on: ±1 px nudge after {status.get('keepawake_interval_s')} s without input "
                     f"(transport {status.get('keepawake_transport')}); 'hid keepawake off' disables it")
    return notes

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


def check_secrets_file(path: Path, *, via_relay: bool = False) -> dict:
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
        result["relay_token_configured"] = bool(relay_client_token_from(cfg))
        networks = cfg.get("networks") if isinstance(cfg.get("networks"), list) else []
        result["networks"] = sum(1 for n in networks if isinstance(n, dict) and n.get("ssid"))
        if via_relay and not result["relay_token_configured"]:
            problems.append("no relay client token")
        if not via_relay and not result["token_configured"]:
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
    via_relay = isinstance(call, Router) and call.prefers_relay
    checks["secrets_file"] = check_secrets_file(dongle.secrets_file, via_relay=via_relay)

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
    route = getattr(call, "route_used", None)
    if route:
        checks["health"]["route"] = route

    if not checks["health"]["reachable"]:
        checks["status"] = {"ok": False, "skipped": "dongle unreachable"}
    elif not (dongle.relay_configured if via_relay else dongle.token):
        checks["status"] = {"ok": False, "skipped": "no token configured"}
    else:
        try:
            status = call("GET", "/status", None)
            summary = {k: status[k] for k in STATUS_FIELDS if k in status}
            summary["wifi_connected"] = bool(status.get("ssid"))
            checks["status"] = {"ok": bool(status.get("ok")), "authenticated": True, **summary}
        except HidctlError as exc:
            checks["status"] = {"ok": False, "authenticated": False, "error": str(exc)}

    checks["relay"] = check_relay(dongle, relay_probe)

    st = checks["status"]
    usb_mounted = st.get("usb_mounted", checks["health"].get("usb_mounted"))
    ble_connected = st.get("ble_connected")
    transports = [name for name, up in (("usb", usb_mounted), ("ble", ble_connected)) if up]
    report = {
        "ok": all(c.get("ok") for c in checks.values()),
        "ready": bool(st.get("ok") and transports),
        "transports": transports,
        "ble_slot": st.get("ble_slot"),
        "usb_enabled": st.get("usb_enabled"),
        "led_mode": st.get("led_mode"),
        "led_on": st.get("led_on"),
        "keepawake": ({"enabled": st.get("keepawake_enabled"), "interval_s": st.get("keepawake_interval_s"),
                       "transport": st.get("keepawake_transport")}
                      if "keepawake_enabled" in st else None),
        "ble": ({k: st.get(k) for k in ("ble_state", "ble_adv_mode", "ble_connect_count",
                                         "ble_last_connected_ms", "ble_last_disconnect_reason")}
                if "ble_adv_mode" in st else None),
        "ota": {"ready": st.get("ota_ready", False), "partition_table": st.get("ota_partition_table"),
                "active_partition": st.get("ota_active_partition"), "pending_buy": st.get("ota_pending_buy")},
        "diagnostics": doctor_diagnostics(st) if st.get("ok") else [],
        "dongle": dongle.public_view(),
        "checks": checks,
    }
    reason = st.get("ble_last_disconnect_reason")
    if report["ble"] is not None and reason:
        report["ble"]["last_disconnect_reason_name"] = HCI_REASONS.get(reason)
    return report


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Pico Hands: control the Pico 2 W wireless USB + BLE HID dongle")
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
    sub.add_parser("doctor", help="Read-only readiness check (secrets file, /health, /status, relay, "
                                  "USB/BLE/keep-awake diagnostics) as JSON")
    sub.add_parser("devices", help="List devices connected to the relay (GET <relay_url>/devices)")
    sub.add_parser("health", help="Unauthenticated liveness check")
    sub.add_parser("status", help="Authenticated device status")

    p_type = sub.add_parser(
        "type",
        help="Send ASCII as US QWERTY keystrokes",
        description="Send ASCII as US QWERTY keystrokes. The target's active keyboard layout interprets them.",
        parents=[hid_parent],
    )
    p_type.add_argument("text", help="ASCII text to map to US QWERTY key positions")
    p_type.add_argument("--delay-ms", type=int, default=12)

    p_key = sub.add_parser("key", help="Send a key combo such as cmd+space", parents=[hid_parent])
    p_key.add_argument("combo", help="e.g. 'cmd+space', 'ctrl+alt+del', 'enter', 'f12'")
    p_key.add_argument("--action", choices=["tap", "down", "up"], default="tap")
    p_key.add_argument("--hold-ms", type=int, default=20)

    p_cons = sub.add_parser("consumer", help="Tap a Consumer Control usage (media/TV/remote/system)",
                            parents=[hid_parent])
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

    p_ble = sub.add_parser("ble", help="BLE host slots: slots, pair, select, profile, disconnect, forget")
    ble_sub = p_ble.add_subparsers(dest="ble_cmd", required=True)
    ble_sub.add_parser("slots", help="List the sixteen BLE host slots and the connection state")
    p_pair = ble_sub.add_parser("pair", help="Clear a slot's bond and advertise for pairing")
    p_pair.add_argument("slot", help=f"Slot 0-{BLE_SLOT_COUNT - 1}")
    p_pair.add_argument("--name", default=None, help="Label for the host, e.g. office-tv")
    p_pair.add_argument("--timeout-s", type=int, default=BLE_PAIR_TIMEOUT_DEFAULT,
                        help=f"Pairing window in seconds (1-{BLE_PAIR_TIMEOUT_MAX}, default "
                             f"{BLE_PAIR_TIMEOUT_DEFAULT})")
    p_pair.add_argument("--profile", choices=BLE_PROFILE_CHOICES, default=None,
                        help="BLE HID profile: standard (default, iOS-safe: kbd+mouse+consumer+touch, 249 B), "
                             "desktop (kbd+mouse+consumer only, 161 B; ChromeOS/Linux hid-generic relative mouse), "
                             "or full (adds gamepad, 317 B; non-iOS hosts)")
    p_select = ble_sub.add_parser("select", help="Switch BLE output to a paired slot")
    p_select.add_argument("slot_or_name")
    p_prof = ble_sub.add_parser("profile", help="Set a slot's BLE HID profile (standard, desktop, or full); "
                                                "paired hosts cache the report map until re-paired")
    p_prof.add_argument("slot_or_name")
    p_prof.add_argument("profile", choices=BLE_PROFILE_CHOICES)
    ble_sub.add_parser("disconnect", help="Drop the BLE link and stop advertising")
    p_forget = ble_sub.add_parser("forget", help="Delete a slot's bond and name")
    p_forget.add_argument("slot_or_name")

    p_usb = sub.add_parser("usb", help="Attach (on) or software-detach (off) the USB HID device")
    p_usb.add_argument("state", choices=("on", "off"))

    p_led = sub.add_parser("led", help="Query or set onboard LED mode (auto, off, on; persisted in flash)")
    p_led.add_argument("mode", nargs="?", choices=LED_MODES, default=None,
                       help="LED mode: auto (status blink), off (stealth), or on (solid); omit to query")

    p_batch = sub.add_parser(
        "batch", parents=[hid_parent],
        help="Send an atomic sequence of steps in one request (--json, --file, or stdin)",
        description="Steps: key (key combo or keycodes, hold_ms, action), type (text, delay_ms), "
                    "mouse_move (dx, dy, wheel, pan), mouse_click (button, count, hold_ms), "
                    "mouse_abs (x, y, norm, click, button), mouse_scroll (dy, dx), "
                    "consumer (key or usage, hold_ms), wait (ms 0-5000, total <= 30000), "
                    "touch_tap (x, y, hold_ms, norm), touch_down/touch_move (x, y, norm), "
                    "touch_up (x?, y?, norm), touch_swipe (x1, y1, x2, y2, duration_ms, steps, norm), "
                    "gamepad_state (buttons, hat, lx, ly, rx, ry), gamepad_press (buttons, hat, hold_ms), "
                    "gamepad_release. "
                    f"Each step may set transport. At most {BATCH_MAX_STEPS} steps and "
                    f"{BATCH_MAX_BYTES} bytes; the dongle validates the whole batch before "
                    "enqueueing any of it.")
    p_batch.add_argument("--json", dest="batch_json", default=None, help="Batch JSON text")
    p_batch.add_argument("--file", dest="batch_file", default=None, help="Batch JSON file ('-' for stdin)")
    p_batch.add_argument("--dry-run", action="store_true", help="Print the normalized request body; send nothing")

    p_awake = sub.add_parser("keepawake", parents=[hid_parent],
                             help="Enable/disable a subtle ±1 px mouse nudge after idle time")
    p_awake.add_argument("state", choices=("on", "off"))
    p_awake.add_argument("--interval-s", type=int, default=None,
                         help=f"Idle seconds before a nudge ({KEEPAWAKE_INTERVAL_MIN}-{KEEPAWAKE_INTERVAL_MAX}; "
                              "firmware default 60, otherwise unchanged)")

    p_touch = sub.add_parser("touch", help="Single-touch HID touchscreen: tap, down, move, up, swipe "
                                           "(0..32767 or --norm 0..1; USB or BLE)")
    touch_sub = p_touch.add_subparsers(dest="touch_cmd", required=True)

    def touch_parser(name: str, help_text: str) -> argparse.ArgumentParser:
        p = touch_sub.add_parser(name, help=help_text, parents=[hid_parent])
        p.add_argument("--norm", action="store_true", help="Interpret coordinates as 0.0..1.0 fractions")
        return p

    p_tap = touch_parser("tap", "Touch down, hold, and lift at X Y")
    p_tap.add_argument("x", type=float)
    p_tap.add_argument("y", type=float)
    p_tap.add_argument("--hold-ms", type=int, default=None,
                       help=f"Contact time (1-{HOLD_MAX_MS}, firmware default {TOUCH_HOLD_DEFAULT_MS})")
    for name, help_text in (("down", "Put the contact down at X Y"),
                            ("move", "Move the held contact to X Y")):
        p = touch_parser(name, help_text)
        p.add_argument("x", type=float)
        p.add_argument("y", type=float)
    p_up = touch_parser("up", "Lift the contact (at X Y, default its last position)")
    p_up.add_argument("xy", nargs="*", type=float, metavar="X Y")
    p_swipe = touch_parser("swipe", "Touch down at X1 Y1, move to X2 Y2, and lift")
    for axis in ("x1", "y1", "x2", "y2"):
        p_swipe.add_argument(axis, type=float)
    p_swipe.add_argument("--duration-ms", type=int, default=None,
                         help=f"Down-to-last-move time ({SWIPE_DURATION_MIN_MS}-{SWIPE_DURATION_MAX_MS}, "
                              f"firmware default {SWIPE_DURATION_DEFAULT_MS})")
    p_swipe.add_argument("--steps", type=int, default=None,
                         help=f"Interpolated moves ({SWIPE_STEPS_MIN}-{SWIPE_STEPS_MAX}, "
                              f"firmware default {SWIPE_STEPS_DEFAULT})")

    p_gp = sub.add_parser("gamepad", help="Standard HID gamepad: press, state, release (USB or BLE)")
    gp_sub = p_gp.add_subparsers(dest="gamepad_cmd", required=True)
    p_press = gp_sub.add_parser("press", parents=[hid_parent],
                                help="Press, hold, and release buttons and/or a d-pad direction")
    p_press.add_argument("buttons", nargs="+", metavar="BUTTON",
                         help="a b x y lb/l1 rb/r1 lt/l2 rt/r2 select/back start/menu home/guide l3 r3 "
                              "btn1..btn16 dpad_up dpad_down dpad_left dpad_right")
    p_press.add_argument("--hold-ms", type=int, default=None,
                         help=f"Hold time (1-{HOLD_MAX_MS}, firmware default {GAMEPAD_HOLD_DEFAULT_MS})")
    p_state = gp_sub.add_parser("state", parents=[hid_parent],
                                help="Set the whole gamepad state (omitted fields are neutral)")
    p_state.add_argument("--buttons", default=None, help="Button names joined by + or , (e.g. a+lb), or 0xMASK")
    p_state.add_argument("--hat", default=None, help="0-8 or up, up_right, right, ..., up_left, center")
    for axis, what in (("lx", "Left stick X"), ("ly", "Left stick Y (negative = up)"),
                       ("rx", "Right stick X"), ("ry", "Right stick Y (negative = up)")):
        p_state.add_argument(f"--{axis}", type=int, default=None, help=f"{what}, -127..127")
    gp_sub.add_parser("release", parents=[hid_parent], help="Return the gamepad to neutral")

    p_ota = sub.add_parser("ota", help="A/B firmware updates over Wi-Fi or relay")
    ota_sub = p_ota.add_subparsers(dest="ota_cmd", required=True)
    ota_sub.add_parser("status", help="Show OTA partitions and progress")
    ota_sub.add_parser("abort", help="Discard the staged update")
    p_ota_flash = ota_sub.add_parser("flash", help="Upload a .uf2 or .bin and boot it as a trial")
    p_ota_flash.add_argument("path", type=Path)
    p_ota_flash.add_argument("--chunk-bytes", type=int, default=OTA_CHUNK_BYTES)
    p_ota_flash.add_argument("--wait", action="store_true", help="Wait for the new partition to confirm")
    p_ota_flash.add_argument("--timeout-s", type=float, default=30,
                             help="Seconds to wait for confirmation or a busy flash write")
    p_ota_flash.add_argument("--dry-run", action="store_true", help="Check the image and target with a read-only request")

    p_ota_bf = ota_sub.add_parser("build-and-flash",
                                  help="Build firmware from source and flash it over Wi-Fi or relay OTA")
    p_ota_bf.add_argument("--clean", action="store_true", help="Clean firmware/build before configuring")
    p_ota_bf.add_argument("--chunk-bytes", type=int, default=OTA_CHUNK_BYTES)
    p_ota_bf.add_argument("--no-wait", action="store_true",
                          help="Return after /ota/commit without waiting for confirmation")
    p_ota_bf.add_argument("--timeout-s", type=float, default=45,
                          help="Seconds to wait for confirmation or a busy flash write (default 45)")
    p_ota_bf.add_argument("--dry-run", action="store_true",
                          help="Build the image and check it against the target without uploading")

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
        if args.profile is not None:
            payload["profile"] = args.profile
        return call("POST", "/ble/pair", payload)
    if sub == "select":
        return call("POST", "/ble/select", ble_slot_selector(args.slot_or_name))
    if sub == "profile":
        payload = ble_slot_selector(args.slot_or_name)
        payload["profile"] = args.profile
        resp = call("POST", "/ble/profile", payload)
        if resp.get("re_pair_required"):
            print("note: slot is already paired; hosts cache the HID Report Map until forgotten "
                  "and re-paired", file=sys.stderr)
        return resp
    if sub == "disconnect":
        return call("POST", "/ble/disconnect", {})
    if sub == "forget":
        return call("POST", "/ble/forget", ble_slot_selector(args.slot_or_name))
    raise ValueError(f"unknown ble command {sub!r}")


def _single_step(args: argparse.Namespace, step: dict) -> dict:
    """Validate one touch/gamepad request exactly like that batch op and
    return its POST body."""
    op = step["op"]
    body = _normalize_step(step, op, _transport(args))
    body.pop("op")
    return _with_transport(args, body)


def _optional(**fields) -> dict:
    return {k: v for k, v in fields.items() if v is not None}


def dispatch_touch(args: argparse.Namespace, call: Caller) -> dict:
    sub = args.touch_cmd
    norm = {"norm": True} if args.norm else {}
    if sub == "tap":
        step = {"op": "touch_tap", "x": args.x, "y": args.y, **_optional(hold_ms=args.hold_ms), **norm}
    elif sub in ("down", "move"):
        step = {"op": f"touch_{sub}", "x": args.x, "y": args.y, **norm}
    elif sub == "up":
        if len(args.xy) not in (0, 2):
            raise ValueError("touch up takes X Y or no coordinates")
        step = {"op": "touch_up", **({"x": args.xy[0], "y": args.xy[1]} if args.xy else {}), **norm}
    elif sub == "swipe":
        step = {"op": "touch_swipe", "x1": args.x1, "y1": args.y1, "x2": args.x2, "y2": args.y2,
                **_optional(duration_ms=args.duration_ms, steps=args.steps), **norm}
    else:
        raise ValueError(f"unknown touch command {sub!r}")
    return call("POST", f"/touch/{sub}", _single_step(args, step))


def dispatch_gamepad(args: argparse.Namespace, call: Caller) -> dict:
    sub = args.gamepad_cmd
    if sub == "press":
        step = {"op": "gamepad_press", "buttons": list(args.buttons), **_optional(hold_ms=args.hold_ms)}
    elif sub == "state":
        step = {"op": "gamepad_state", **_optional(buttons=args.buttons, hat=args.hat, lx=args.lx, ly=args.ly,
                                                    rx=args.rx, ry=args.ry)}
    elif sub == "release":
        step = {"op": "gamepad_release"}
    else:
        raise ValueError(f"unknown gamepad command {sub!r}")
    return call("POST", f"/gamepad/{sub}", _single_step(args, step))


def dispatch(args: argparse.Namespace, call: Caller) -> dict:
    cmd = args.cmd
    if cmd == "ble":
        return dispatch_ble(args, call)
    if cmd == "ota":
        return dispatch_ota(args, call)
    if cmd == "touch":
        return dispatch_touch(args, call)
    if cmd == "gamepad":
        return dispatch_gamepad(args, call)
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
    if cmd == "usb":
        return call("POST", "/usb/enable", {"enabled": args.state == "on"})
    if cmd == "led":
        if args.mode is None:
            return call("GET", "/led", None)
        return call("POST", "/led", {"mode": args.mode})
    if cmd == "batch":
        body = normalize_batch(load_batch_source(args.batch_json, args.batch_file), _transport(args))
        if args.dry_run:
            return {"ok": True, "dry_run": True, "events": batch_event_count(body),
                    "request": {"method": "POST", "path": "/batch", "body": body}}
        return call("POST", "/batch", body)
    if cmd == "keepawake":
        payload: dict = {"enabled": args.state == "on"}
        if args.interval_s is not None:
            if not KEEPAWAKE_INTERVAL_MIN <= args.interval_s <= KEEPAWAKE_INTERVAL_MAX:
                raise ValueError(f"--interval-s must be {KEEPAWAKE_INTERVAL_MIN}-{KEEPAWAKE_INTERVAL_MAX}")
            payload["interval_s"] = args.interval_s
        return call("POST", "/keepawake", _with_transport(args, payload))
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
        if args.cmd == "batch" and args.dry_run:
            res = dispatch(args, lambda *_: {})
            print(json.dumps(res, indent=2))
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
        if not call.prefers_relay and args.cmd != "health" and not dongle.token:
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
