#!/usr/bin/env python3
"""Headed native portal probe; consent is exercised by an independent controller.

Between the first and second capture it reports the CPU that screen updates
cost while nobody captures. Keep something on the screen repainting meanwhile.
Three more captures follow at once; on a still screen they get no new frame.
"""

import argparse
import json
import sys
import time
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--runtime", type=Path, required=True)
parser.add_argument("--output", type=Path, required=True)
parser.add_argument("--idle-seconds", type=float, default=10)
args = parser.parse_args()
sys.path.insert(0, str(args.runtime))
from coordinator import Coordinator
from portal import Portal

scheduler = Coordinator()
result = {}


def report(**values):
    result.update(values)
    args.output.write_text(json.dumps(result))


def changed():
    if "completed" not in result:
        report(state=portal.state, error=portal.error)
    if portal.ready:
        scheduler.timer(500, first)


def attempt(step):
    try:
        step()
    except Exception as error:
        report(completed=False, error=str(error))
        scheduler.loop.quit()
    return False


def capture(name):
    started = time.monotonic()
    data = portal.capture()
    args.output.with_suffix(f".{name}.png").write_bytes(data)
    report(**{name: {"bytes": len(data), "milliseconds": round((time.monotonic() - started) * 1000)}})


def first():
    def step():
        capture("first")
        portal.move(10, 10)
        started, used = time.monotonic(), time.process_time()
        report(devices=portal.devices, pointerDelivered=True, streamProperties=portal.properties)
        scheduler.timer(int(args.idle_seconds * 1000), lambda: second(started, used))
    return attempt(step)


def second(started, used):
    def step():
        report(idleCpuPercent=round(100 * (time.process_time() - used) / (time.monotonic() - started), 2))
        capture("second")
        for name in ("third", "fourth", "fifth"):
            capture(name)
        report(completed=True)
        scheduler.loop.quit()
    return attempt(step)


portal = Portal(changed, scheduler)
portal.connect()
scheduler.timer(180000, scheduler.loop.quit)
try:
    scheduler.loop.run()
finally:
    portal.close()
