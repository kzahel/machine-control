#!/usr/bin/env python3
"""Check the resident's in-process console read against the bundled probe.

Reads session state only; controls nothing. The read runs on every poll, so it
must keep no descriptor or port, start no process, and agree with
mc-session-probe, which the root helper, doctor and setup scripts share.
"""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--iterations', type=int, default=500)
args = parser.parse_args()
source = (root / 'platforms/macos/resident/Sources/macui/Resident.swift').read_text()
observer = source[source.index('func nativeSessionObservation('):source.index('// Pure projection:')]
fixture = r'''
func require(_ condition: Bool, _ message: String) {
    guard condition else { fputs("Console read fixture: \(message)\n", stderr); exit(1) }
}
func fds() -> Int { (0..<128).filter { fcntl(Int32($0), F_GETFD) >= 0 }.count }
func ports() -> Int {
    var names: mach_port_name_array_t?, types: mach_port_type_array_t?
    var count: mach_msg_type_number_t = 0, typeCount: mach_msg_type_number_t = 0
    require(mach_port_names(mach_task_self_, &names, &count, &types, &typeCount) == KERN_SUCCESS, "port list")
    vm_deallocate(mach_task_self_, vm_address_t(UInt(bitPattern:names)), vm_size_t(count) * 4)
    vm_deallocate(mach_task_self_, vm_address_t(UInt(bitPattern:types)), vm_size_t(typeCount) * 4)
    return Int(count)
}
let iterations = Int(CommandLine.arguments[1])!
let first = nativeSessionObservation()
let descriptors = fds(), before = ports()
for _ in 0..<iterations { _ = nativeSessionObservation() }
require(fds() <= descriptors, "descriptor growth \(descriptors) -> \(fds())")
require(ports() < before + iterations / 10, "port growth \(before) -> \(ports())")
var status: Int32 = 0
require(waitpid(-1, &status, WNOHANG) == -1 && errno == ECHILD, "started a process")
print(String(data:try! JSONSerialization.data(withJSONObject:first), encoding:.utf8)!)
'''
with tempfile.TemporaryDirectory(prefix='mc-console-read-') as directory:
    path = Path(directory)
    (path / 'main.swift').write_text('import Darwin\nimport Foundation\nimport IOKit\n' + observer + fixture)
    unlock = root / 'platforms/macos/guests/macos/unlock'
    builds = [subprocess.Popen(command) for command in (
        ['xcrun', 'swiftc', '-O', str(path / 'main.swift'), '-o', str(path / 'read')],
        ['xcrun', 'clang', '-fobjc-arc', '-framework', 'Foundation', '-framework', 'IOKit',
         str(unlock / 'Probe.m'), '-o', str(path / 'probe')])]
    assert [build.wait() for build in builds] == [0, 0], 'fixture build failed'

    def run(*command):
        return json.loads(subprocess.run(command, check=True, capture_output=True, text=True, timeout=60).stdout)
    # A lock or unlock between the two reads is a real change; look again.
    for _ in range(3):
        expected, actual = run(str(path / 'probe')), run(str(path / 'read'), str(args.iterations))
        if actual == expected:
            break
    # Session identity stays out of the failure text.
    differing = sorted(key for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key))
    assert not differing, f'resident and probe disagree on {differing}'
print(f'Console read fixtures passed: {args.iterations} reads, no descriptors, ports or processes kept; agrees with the probe')
