"""Exercise the headless QEMU adapter and doctors with a stubbed core."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
IDENTIFIER = "11111111-2222-4333-8444-555555555555"

# Replaces only `python qemu_provider.py`; every other Python call is real.
STUB = r'''#!/usr/bin/env bash
if [[ "${1:-}" != */qemu_provider.py ]]; then exec "$REAL_PYTHON" "$@"; fi
shift
printf '%s|%s|%s|%s\n' "$*" "$MC_QEMU_VM_DIR" "$MC_QEMU_EXPECTED_UUID" \
    "$MC_QEMU_SSH_PORT" >>"$STUB_LOG"
case "$1" in
    host-doctor) printf '{"ready":true,"architecture":"aarch64","acceleration":{"required":"hvf"}}\n' ;;
    status) printf 'started\n' ;;
    resolve-uuid) printf '%s\n' "$MC_QEMU_EXPECTED_UUID" ;;
    ip) printf '127.0.0.1\n' ;;
    ssh-port) printf '50022\n' ;;
    recovery-ready) exit "${STUB_RECOVERY_EXIT:-0}" ;;
    exec)
        case "$*" in
            *gnome-shell*) printf 'wayland\n' ;;
            *LockedHint*) printf 'no\n' ;;
            *linuxui.py*) printf '{"atspiAvailable":true}\n' ;;
            *machine-control*) printf '{"schema":"machine-control/v0","accepted":true,"generation":"fixture","data":{"semanticState":"ready","captureState":"ready","inputState":"ready"}}\n' ;;
            *"id -u"*) printf '1000\n' ;;
        esac ;;
esac
'''


@unittest.skipUnless(os.name == "posix", "POSIX controller scripts")
class QemuMacosProviderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        stub = self.root / "python"
        stub.write_text(STUB)
        stub.chmod(0o700)
        self.log = self.root / "log"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("LINUXVM_", "MACHINE_CONTROL_", "MC_QEMU_"))}
        self.env.update({
            "PYTHON": str(stub), "REAL_PYTHON": sys.executable,
            "STUB_LOG": str(self.log), "LINUXVM_CONFIG_FILE": "/dev/null",
            "LINUXVM_PROVIDER": "qemu-macos", "LINUXVM_UTM_NAME": "fixture-vm",
            "LINUXVM_EXPECTED_NAME": "fixture-vm", "LINUXVM_EXPECTED_UUID": IDENTIFIER,
            "LINUXVM_TARGET_ROLE": "candidate", "LINUXVM_DESKTOP_USER": "appliance",
            "LINUXVM_QEMU_VM_DIR": "/private/fixture-vm",
            "LINUXVM_QEMU_SSH_PORT": "50022",
            "LINUXVM_WORKSPACE_STATE_DIR": str(self.root / "state"),
        })

    def run_script(self, script, *arguments, **changes):
        return subprocess.run(
            ["bash", str(ROOT / script), *arguments], env={**self.env, **changes},
            capture_output=True, text=True, timeout=30)

    def provider(self, *arguments, **changes):
        return self.run_script("providers/qemu-macos/provider.sh", *arguments, **changes)

    def test_core_receives_the_pinned_target(self):
        result = self.provider("up")
        self.assertEqual((result.returncode, result.stdout), (0, "127.0.0.1\n"), result.stderr)
        rows = [row.split("|") for row in self.log.read_text().splitlines()]
        self.assertEqual([row[0] for row in rows], [
            "inspect --identity-only", "start", "agent-ready", "ip"])
        self.assertTrue(all(row[1:] == ["/private/fixture-vm", IDENTIFIER, "50022"]
                            for row in rows))
        self.assertEqual(self.provider("ssh-port").stdout, "50022\n")
        self.assertEqual(self.provider("disposable").returncode, 0)
        self.assertIn("start --disposable|", self.log.read_text())
        host = json.loads(self.provider("host-state").stdout)
        self.assertEqual((host["provider"], host["hardwareAcceleration"], host["hostReady"]),
                         ("qemu-macos", "hvf", True))

    def test_unpinned_or_unauthorized_targets_never_reach_the_core(self):
        for change in ({"LINUXVM_EXPECTED_UUID": ""}, {"LINUXVM_TARGET_ROLE": "unspecified"},
                       {"LINUXVM_REQUIRE_MUTATION_GUARD": "false"}):
            for command in ("up", "shutdown", "force-stop", "exec", "ssh-port"):
                with self.subTest(change=change, command=command):
                    self.assertNotEqual(self.provider(command, "x", **change).returncode, 0)
                    self.assertFalse(self.log.exists())

    def test_outer_ui_policy_blocks_every_recovery_route(self):
        for command in ("screenshot", "click", "drag", "type", "key", "recovery-ready"):
            result = self.provider(command, "1", "2", LINUXVM_FORBID_OUTER_UI="true")
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.log.exists())
        self.assertEqual(self.provider("click", "1", "2").returncode, 0)
        self.assertIn("input-click 1280 800 1 2 left|", self.log.read_text())

    def test_doctors_accept_a_ready_headless_target(self):
        result = self.run_script("bin/linuxvm", "doctor", "--json")
        report = json.loads(result.stdout)
        self.assertTrue(report["ready"], result.stdout)
        self.assertEqual(report["states"]["outer"], "ready")
        human = self.run_script("bin/linuxvm", "doctor")
        self.assertEqual(human.returncode, 0, human.stdout + human.stderr)
        self.assertIn("[ok]   native AArch64 HVF provider on macOS", human.stdout)
        self.assertIn("[ok]   headless outer recovery", human.stdout)

    def test_doctor_reports_prohibited_and_unavailable_recovery(self):
        for change, expected in (({"LINUXVM_FORBID_OUTER_UI": "true"}, "prohibited"),
                                 ({"STUB_RECOVERY_EXIT": "1"}, "unavailable")):
            report = json.loads(
                self.run_script("bin/linuxvm", "doctor", "--json", **change).stdout)
            self.assertEqual(report["states"]["outer"], expected)

    def test_target_commands_require_a_claim(self):
        for command in ("up", "ssh-port", "shutdown"):
            self.assertNotEqual(self.run_script("bin/linuxvm", command).returncode, 0)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
