"""Read-only, capability-probed Quest performance and thermal snapshot.

Every probe is independent and best effort. A missing sysfs node, a refused
`dumpsys` service, an absent log tag, or an ADB timeout becomes an
`available: false` entry with a short reason rather than a command failure.
Nothing here changes device state.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
import shlex
import subprocess
from typing import Any, Callable


METRICS_SCHEMA = "quest-testbed.metrics.v1"
PROBE_TIMEOUT_SECONDS = 15
KGSL_ROOT = "/sys/class/kgsl/kgsl-3d0"
KGSL_FILES = (
    "gpuclk",
    "max_gpuclk",
    "gpu_busy_percentage",
    "temp",
    "thermal_pwrlevel",
)
# android.os.Temperature types summarized by the text report.
THERMAL_TYPES = {
    0: "cpu",
    1: "gpu",
    2: "battery",
    3: "skin",
    4: "usb_port",
    9: "npu",
}
VRAPI_FIELDS = (
    "FPS",
    "Prd",
    "Tear",
    "Stale",
    "App",
    "CPU&GPU",
    "GPU%",
    "CPU%",
    "Temp",
    "Free",
    "LCnt",
)
VRAPI_LINE = re.compile(
    r"^(?P<time>\d\d-\d\d \d\d:\d\d:\d\d\.\d+)\s+\d+\s+\d+\s+\w\s+VrApi\s*:\s*"
    r"(?P<message>FPS=.*)$"
)


def unavailable(reason: str) -> dict[str, Any]:
    return {"available": False, "reason": reason}


def parse_thermal(text: str) -> dict[str, Any]:
    status_match = re.search(r"^\s*Thermal Status:\s*(-?\d+)", text, re.MULTILINE)
    temperatures: dict[str, dict[str, Any]] = {}
    pattern = re.compile(
        r"Temperature\{mValue=(?P<value>-?[\d.]+), mType=(?P<type>-?\d+), "
        r"mName=(?P<name>[^,]+), mStatus=(?P<status>-?\d+)\}"
    )
    # Cached values list every sensor; later "current from HAL" entries
    # replace their cached counterparts by name.
    for match in pattern.finditer(text):
        temperatures[match.group("name")] = {
            "name": match.group("name"),
            "type": int(match.group("type")),
            "celsius": round(float(match.group("value")), 2),
            "status": int(match.group("status")),
        }
    if status_match is None and not temperatures:
        return unavailable("dumpsys thermalservice reported no thermal data")
    maxima: dict[str, float] = {}
    for item in temperatures.values():
        label = THERMAL_TYPES.get(item["type"])
        if label is None:
            continue
        maxima[label] = max(maxima.get(label, item["celsius"]), item["celsius"])
    return {
        "available": True,
        "status": int(status_match.group(1)) if status_match else None,
        "max_celsius_by_type": maxima,
        "temperatures": sorted(temperatures.values(), key=lambda item: item["name"]),
    }


def parse_marked_values(text: str) -> dict[str, str | None]:
    """Parse `name=value` lines emitted by the sysfs probe script."""

    values: dict[str, str | None] = {}
    for line in text.replace("\r", "").splitlines():
        name, separator, value = line.partition("=")
        if separator:
            values[name.strip()] = value.strip() or None
    return values


def leading_number(value: str | None) -> float | None:
    if value is None:
        return None
    match = re.match(r"\s*(-?\d+(?:\.\d+)?)", value)
    return float(match.group(1)) if match else None


def parse_gpu(values: dict[str, str | None]) -> dict[str, Any]:
    if not any(values.get(name) for name in KGSL_FILES):
        return unavailable(f"{KGSL_ROOT} is not readable")

    def mhz(name: str) -> int | None:
        number = leading_number(values.get(name))
        return round(number / 1_000_000) if number is not None else None

    busy = leading_number(values.get("gpu_busy_percentage"))
    temp = leading_number(values.get("temp"))
    level = leading_number(values.get("thermal_pwrlevel"))
    return {
        "available": True,
        "clock_mhz": mhz("gpuclk"),
        "max_clock_mhz": mhz("max_gpuclk"),
        "busy_percent": int(busy) if busy is not None else None,
        # KGSL reports millidegrees Celsius.
        "temp_celsius": round(temp / 1000, 1) if temp is not None else None,
        "thermal_pwrlevel": int(level) if level is not None else None,
        "missing": [name for name in KGSL_FILES if values.get(name) is None],
    }


def parse_cpu(values: dict[str, str | None]) -> dict[str, Any]:
    cores: list[dict[str, Any]] = []
    for name in sorted(values, key=lambda item: int(re.sub(r"\D", "", item) or 0)):
        if not re.fullmatch(r"cpu\d+", name):
            continue
        current, _, maximum = (values[name] or "").partition(" ")
        current_khz = leading_number(current)
        maximum_khz = leading_number(maximum)
        cores.append(
            {
                "cpu": int(name[3:]),
                "cur_mhz": round(current_khz / 1000) if current_khz else None,
                "max_mhz": round(maximum_khz / 1000) if maximum_khz else None,
            }
        )
    if not any(core["cur_mhz"] for core in cores):
        return unavailable("cpufreq scaling_cur_freq is not readable")
    return {"available": True, "cores": cores}


def parse_vrapi(text: str, *, limit: int = 5) -> dict[str, Any]:
    lines = []
    for raw in text.replace("\r", "").splitlines():
        match = VRAPI_LINE.match(raw.strip())
        if match:
            lines.append(match)
    if not lines:
        return unavailable(
            "no VrApi performance lines are buffered; an immersive app must be "
            "running and logging"
        )
    recent = lines[-limit:]
    latest = recent[-1].group("message")
    fields = {}
    for key in VRAPI_FIELDS:
        match = re.search(
            rf"(?:^|,){re.escape(key)}=((?:\([^)]*\)|[^,(])*)", latest
        )
        if match:
            fields[key] = match.group(1)
    return {
        "available": True,
        "latest_time": recent[-1].group("time"),
        "latest": fields,
        "recent": [
            f"{match.group('time')} {match.group('message')}" for match in recent
        ],
    }


def probe(
    action: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    try:
        return action()
    except subprocess.TimeoutExpired:
        return unavailable("probe timed out")
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return unavailable(f"probe failed: {type(error).__name__}")


def collect_metrics(
    client: Any,
    serial: str,
    *,
    vr_power: Callable[[], dict[str, Any]],
    parse_battery: Callable[[str], dict[str, Any]],
    parse_wake_state: Callable[[str], str],
    vrapi_lines: int = 5,
) -> dict[str, Any]:
    def text(argv: list[str]) -> str:
        return client.shell_text(
            serial, argv, check=False, timeout=PROBE_TIMEOUT_SECONDS
        )

    def power() -> dict[str, Any]:
        return {
            "available": True,
            "wakefulness": parse_wake_state(text(["dumpsys", "power"])),
            "vr_power": vr_power(),
        }

    def battery() -> dict[str, Any]:
        value = parse_battery(text(["dumpsys", "battery"]))
        if value.get("level") is None:
            return unavailable("dumpsys battery reported no level")
        return {
            "available": True,
            "level": value["level"],
            "powered": value["powered"],
        }

    def sysfs(script: str) -> dict[str, str | None]:
        return parse_marked_values(text(["sh", "-c", shlex.quote(script)]))

    gpu_script = "; ".join(
        f"printf \"{name}=\"; cat {KGSL_ROOT}/{name} 2>/dev/null || echo"
        for name in KGSL_FILES
    )
    cpu_script = (
        "for c in /sys/devices/system/cpu/cpu[0-9]*; do "
        "printf \"%s=%s %s\\n\" \"${c##*/}\" "
        "\"$(cat $c/cpufreq/scaling_cur_freq 2>/dev/null)\" "
        "\"$(cat $c/cpufreq/scaling_max_freq 2>/dev/null)\"; done"
    )
    return {
        "schema": METRICS_SCHEMA,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "power": probe(power),
        "battery": probe(battery),
        "thermal": probe(lambda: parse_thermal(text(["dumpsys", "thermalservice"]))),
        "gpu": probe(lambda: parse_gpu(sysfs(gpu_script))),
        "cpu": probe(lambda: parse_cpu(sysfs(cpu_script))),
        "vrapi": probe(
            lambda: parse_vrapi(
                text(["logcat", "-d", "-s", "VrApi"]), limit=vrapi_lines
            )
        ),
    }


def metrics_text(metrics: dict[str, Any]) -> str:
    lines = [f"captured: {metrics['captured_at']}"]

    def section(name: str, render: Callable[[dict[str, Any]], str]) -> None:
        value = metrics.get(name) or unavailable("not collected")
        if not value.get("available"):
            lines.append(f"{name}: unavailable ({value.get('reason', 'unknown')})")
            return
        lines.append(f"{name}: {render(value)}")

    def power(value: dict[str, Any]) -> str:
        vr_power = value.get("vr_power") or {}
        detail = (
            f"; vrpowermanager {vr_power.get('state')} "
            f"(virtual proximity {vr_power.get('virtual_proximity')})"
            if vr_power.get("available")
            else "; vrpowermanager unavailable"
        )
        return f"{value['wakefulness']}{detail}"

    def battery(value: dict[str, Any]) -> str:
        source = "charging" if value.get("powered") else "battery"
        return f"{value['level']}% ({source})"

    def thermal(value: dict[str, Any]) -> str:
        maxima = ", ".join(
            f"{label} {celsius:.1f}C"
            for label, celsius in value["max_celsius_by_type"].items()
        )
        return f"status {value['status']}; max {maxima or 'none'}"

    def gpu(value: dict[str, Any]) -> str:
        return (
            f"{value['clock_mhz']}/{value['max_clock_mhz']} MHz; "
            f"busy {value['busy_percent']}%; {value['temp_celsius']}C; "
            f"thermal_pwrlevel {value['thermal_pwrlevel']}"
        )

    def cpu(value: dict[str, Any]) -> str:
        return ", ".join(
            f"cpu{core['cpu']} {core['cur_mhz']}/{core['max_mhz']}"
            for core in value["cores"]
        ) + " MHz"

    def vrapi(value: dict[str, Any]) -> str:
        fields = " ".join(f"{key}={item}" for key, item in value["latest"].items())
        return f"{fields} (at {value['latest_time']})"

    section("power", power)
    section("battery", battery)
    section("thermal", thermal)
    section("gpu", gpu)
    section("cpu", cpu)
    section("vrapi", vrapi)
    return "\n".join(lines)
