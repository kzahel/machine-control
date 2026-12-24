#!/usr/bin/env python3
"""Claimed dedicated-guest recovery test; never use on a personal workstation.

Owns a previously absent fixture. Checks artifact round trips, supported
stop/maintenance recovery, and stale references. Run on the
controller under `machine-control --target macos run`; caller owns power state.
"""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--evidence-dir', type=Path, required=True)
args = parser.parse_args()
root = args.evidence_dir
root.mkdir(mode=0o700, parents=True, exist_ok=True)
mc = str(Path(__file__).resolve().parents[2] / 'bin/machine-control')
os.environ['MACVM_FORBID_OUTER_UI'] = 'true'
fixture = 'org.machine-control.fixture'


def interrupted(signum, frame):
    raise SystemExit(128 + signum)


signal.signal(signal.SIGTERM, interrupted)


def call(*arguments, check=True, timeout=180):
    result = subprocess.run([mc, *arguments], capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError((arguments[:3], result.returncode, result.stdout[-500:], result.stderr[-500:]))
    return result


def raw(operation, check=True, **fields):
    return json.loads(call('desktop', 'raw', json.dumps(dict(operation=operation, **fields)), check=check).stdout)


def reference():
    result = raw('snapshot', target=fixture, query='Increment', projection='compact')
    value = next(e['reference'] for e in result['data']['elements']
                 if e['label'] == 'Increment' and e['role'] == 'AXButton')
    return result, value


def record(name, value):
    (root / name).write_text(json.dumps(value) + '\n')


# Include every path removed by remove-fixture, not just the application.
call('os', '--', '/usr/bin/python3', '-c', '''
from pathlib import Path
home = Path.home()
for relative in ['Applications/Machine Control Fixture.app',
                 'Library/Caches/machine-control-fixture',
                 'Documents/MachineControlSurfaceCorpus',
                 'Library/Application Support/macvm-testbed/MachineControlFixture.swift']:
    assert not (home / relative).exists(), 'inherited fixture; refusing ownership'
''')

try:
    call('testbed', '--', 'deploy-fixture')
    raw('application.launch', applicationId=fixture)
    for _ in range(20):
        capture = json.loads(call('desktop', 'capture', '--scope', 'window', '--target', fixture).stdout)
        guest_path = capture['data']['artifactPath']
        try:
            with tempfile.TemporaryDirectory(prefix='mc-artifact-check-') as directory:
                local = Path(directory) / 'capture.png'
                call('desktop', 'artifact', guest_path, str(local))
                assert local.read_bytes()[:8] == b'\x89PNG\r\n\x1a\n'
        finally:
            call('os', '--', '/bin/rm', '-f', guest_path)
    record('artifact-roundtrips.json', dict(roundtrips=20, pngChecks=20, ownedArtifactsRemoved=True))

    snapshot, old_reference = reference()
    call('testbed', '--', 'ui', 'resident-stop')
    audit = json.loads(call('maintenance', 'audit', check=False).stdout)
    record('stopped-audit.json', audit)
    assert not audit['data']['healthy']
    repair = json.loads(call('maintenance', 'repair').stdout)
    record('recovery-repair.json', repair)
    assert repair['data']['healthy'] and not repair['data']['reboot']['requested']
    before = json.loads(call('testbed', '--', 'fixture-state').stdout)['count']
    stale = raw('action', reference=old_reference, action='press', check=False)
    assert not stale['accepted'] and stale['errorCode'] == 'stale_reference'
    assert json.loads(call('testbed', '--', 'fixture-state').stdout)['count'] == before
    status = json.loads(call('desktop', 'status').stdout)
    assert status['generation'] != snapshot['generation']
    _, fresh_reference = reference()
    assert raw('action', reference=fresh_reference, action='press')['accepted']
    after = json.loads(call('testbed', '--', 'fixture-state').stdout)['count']
    assert after == before + 1
    record('restart-proof.json', dict(ready=status['data']['inputState'] == 'ready',
        generationChanged=True, staleReferenceRefused=stale['errorCode'], freshActionEffect=True))
finally:
    call('testbed', '--', 'remove-fixture')
print('Artifact round trips, shutdown, maintenance and stale-reference checks passed')
