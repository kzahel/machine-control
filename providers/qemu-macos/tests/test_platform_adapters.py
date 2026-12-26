"""Run the Linux and Windows platform CLIs over the real core and a fake QEMU."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import unittest

import test_qemu_provider as base


ROOT = Path(__file__).resolve().parents[3]
BASE_UUID = "22222222-3333-4444-8555-666666666666"

# The workspace scripts and the host doctor accept only Apple silicon macOS.
# These stand-ins let the same fixtures run on any POSIX host.
PYTHON = '''#!/usr/bin/env bash
if [[ "${1:-}" != */qemu_provider.py ]]; then exec "$REAL_PYTHON" "$@"; fi
exec "$REAL_PYTHON" "$DARWIN_RUNNER" "$@"
'''
RUNNER = '''import platform, runpy, sys
platform.system, platform.machine = lambda: "Darwin", lambda: "arm64"
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
'''
UNAME = '#!/bin/sh\nprintf "Darwin\\n"\n'


class AdapterCases:
    """Shared by both platforms; each names its CLI, prefix and pins."""

    def setUp(self):
        super().setUp()
        if shutil.which("bash") is None or shutil.which("jq") is None:
            self.skipTest("requires Bash and jq")
        tools = self.root / "tools"
        tools.mkdir()
        for name, body in (("python", PYTHON), ("runner.py", RUNNER), ("uname", UNAME)):
            (tools / name).write_text(body)
            (tools / name).chmod(0o700)
        self.pool = self.root / "pool"
        self.pool.mkdir()
        self.write_vm(os=self.system)
        self.cli_environment = {
            key: value for key, value in os.environ.items()
            if key not in ("BASH_ENV", "ENV")
            and not key.startswith(("LINUXVM_", "WINVM_", "MACHINE_CONTROL_", "MC_QEMU_"))
        } | {
            "PATH": f"{tools}:{os.environ['PATH']}", "PYTHON": str(tools / "python"),
            "REAL_PYTHON": sys.executable, "DARWIN_RUNNER": str(tools / "runner.py"),
            "MC_QEMU_SWTPM": str(self.root / "bin/swtpm"),
            "MACHINE_CONTROL_AUDIT_DIR": str(self.root / "audit"),
        } | {f"{self.prefix}_{key}": value for key, value in {
            "CONFIG_FILE": "/dev/null",
            "PROVIDER": "qemu-macos",
            "UTM_NAME": "fixture-vm",
            self.uuid_key: base.VM_UUID,
            "TARGET_ROLE": "candidate",
            "QEMU_VM_DIR": str(self.vm),
            "QEMU_BIN": str(self.root / "bin/qemu-system-aarch64"),
            "QEMU_RUNTIME_DIR": str(self.root / "run"),
            "BOOT_TIMEOUT": "10",
            "SHUTDOWN_TIMEOUT": "10",
            "WORKSPACE_STATE_DIR": str(self.root / "state"),
            "WORKSPACE_STORAGE_PATH": str(self.pool),
            "WORKSPACE_MIN_FREE_BYTES": "0",
            "WORKSPACE_DEVELOPMENT_PROVEN": "true",
            "WORKSPACE_READY_BASE_NAME": "fixture-vm",
            "WORKSPACE_READY_BASE_ID": base.VM_UUID,
            "WORKSPACE_READY_BASE_PROVEN": "true",
            "WORKSPACE_ALLOW_SHARED_BASE": "true",
            **self.extra,
        }.items()}
        self.addCleanup(self.stop_everything)

    def stop_everything(self):
        for manifest in [self.vm / "vm.json", *self.pool.glob("*/vm.json")]:
            if manifest.is_file():
                value = json.loads(manifest.read_text())
                os.environ.update(MC_QEMU_VM_DIR=str(manifest.parent),
                                  MC_QEMU_EXPECTED_UUID=value["uuid"])
                self.call("force-stop")

    def script(self, path, *arguments, **changes):
        return subprocess.run(
            ["bash", str(ROOT / "platforms" / self.system / path), *arguments],
            env={**self.cli_environment, **changes},
            capture_output=True, text=True, timeout=60)

    def provider(self, *arguments, **changes):
        return self.script("providers/qemu-macos/provider.sh", *arguments, **changes)

    def cli(self, *arguments, **changes):
        return self.script(self.command, *arguments, **changes)

    def passed(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout.strip()

    def acquire(self, intent, **changes):
        return self.cli(
            "workspace-acquire", "--intent", intent, "--reason", "fixture",
            "--claimant-authority", "fixture", "--claimant-id", "fixture", "--json",
            **changes)

    def acquired(self, intent, **changes):
        """Return the selection a caller uses the workspace with."""
        value = json.loads(self.passed(self.acquire(intent, **changes)))
        self.assertTrue(value["accepted"])
        self.assertEqual(value["data"]["requestedIntent"], intent)
        return {**changes, "MACHINE_CONTROL_WORKSPACE_HANDLE": value["data"]["handle"],
                "MACHINE_CONTROL_CLAIM_ID": value["data"]["claim"]["claimId"]}

    def release(self, selection, **changes):
        selection = dict(selection)
        handle = selection.pop("MACHINE_CONTROL_WORKSPACE_HANDLE")
        return self.cli("workspace-release", "--handle", handle, "--json",
                        **{**selection, **changes})

    def inventory(self):
        return json.loads(self.passed(
            self.cli("workspace-inventory", "--json")))["data"]["counts"]

    def refusal(self, result):
        self.assertNotEqual(result.returncode, 0)
        return json.loads(result.stdout)["errorCode"]

    # --- the operation guard ---

    def test_a_running_overlay_can_be_stopped_after_its_storage_changed(self):
        disk = self.root / "base.qcow2"
        disk.write_bytes(b"QFI\xfbbase")
        drive = self.root / "tools.iso"
        for command in ("shutdown", "force-stop"):
            with self.subTest(command=command):
                drive.write_bytes(b"iso")
                self.write_vm(os=self.system, backing=base.MODULE.backing_record(disk),
                              extra_drives=[str(drive)])
                self.passed(self.provider("up"))
                with disk.open("ab") as stream:
                    stream.write(b"changed")
                drive.unlink()
                self.passed(self.provider("screenshot", str(self.root / "screen.png")))
                self.assertEqual(self.passed(self.provider(command)), "stopped")
                self.assertEqual(self.passed(self.provider("status")), "stopped")
                refused = self.provider("up")
                self.assertNotEqual(refused.returncode, 0)
                self.assertIn("storage_unavailable", refused.stderr)
                drive.write_bytes(b"iso")
                self.assertIn("backing_changed", self.provider("up").stderr)

    def test_the_guard_still_refuses_another_identity(self):
        self.passed(self.provider("up"))
        for change in ({f"{self.prefix}_{self.uuid_key}": BASE_UUID},
                       {f"{self.prefix}_UTM_NAME": "other"}):
            for command in ("shutdown", "force-stop"):
                self.assertNotEqual(self.provider(command, **change).returncode, 0)
        self.assertEqual(self.passed(self.provider("status")), "started")

    # --- workspaces ---

    def test_isolated_workspace_from_acquire_to_release(self):
        capabilities = json.loads(self.passed(self.cli("workspace-capabilities", "--json")))
        self.assertEqual({name: item["availability"]
                          for name, item in capabilities["intents"].items()},
                         {"persistent": "available", "isolated": "available",
                          "candidate": "available"})
        selection = self.acquired("isolated")
        (directory,) = self.pool.iterdir()
        manifest = json.loads((directory / "vm.json").read_text())
        self.assertEqual((manifest["derived_from"], manifest["name"], manifest["os"]),
                         (base.VM_UUID, directory.name, self.system))
        self.assertEqual(self.passed(self.cli("status", **selection)), "started")
        self.assertEqual(self.passed(self.cli("target-id", **selection)), manifest["uuid"])
        self.verify_selected(selection)
        self.assertEqual(self.passed(self.cli("status")), "stopped")
        self.assertEqual(self.inventory()["temporary"], 1)
        self.assertEqual(self.refusal(self.acquire("isolated")), "workspace_limit_reached")
        self.assertEqual(self.refusal(self.release(
            selection, MACHINE_CONTROL_CLAIM_ID="")), "claim_required")

        # A base that changed meanwhile must not make the workspace unreleasable.
        with (self.vm / "disk.qcow2").open("ab") as stream:
            stream.write(b"changed")
        value = json.loads(self.passed(self.release(selection)))
        self.assertEqual(value["data"]["disposition"], "discarded")
        self.assertEqual(list(self.pool.iterdir()), [])
        self.assertEqual(list((self.root / "run").iterdir()), [])
        self.assertTrue((self.vm / "vm.json").is_file())
        self.assertEqual(self.inventory()["temporary"], 0)
        self.assertNotEqual(self.cli("status", **selection).returncode, 0)
        # Release freed the source, its claim and the limit.
        self.passed(self.release(self.acquired("isolated")))

    def test_candidate_from_a_separate_ready_base_is_retained(self):
        self.write_vm(self.pool / "ready", os=self.system, uuid=BASE_UUID, name="ready")
        selection = self.acquired("candidate", **{
            f"{self.prefix}_WORKSPACE_READY_BASE_NAME": "ready",
            f"{self.prefix}_WORKSPACE_READY_BASE_ID": BASE_UUID,
            f"{self.prefix}_WORKSPACE_ALLOW_SHARED_BASE": "false"})
        (directory,) = [path for path in self.pool.iterdir() if path.name != "ready"]
        self.assertEqual(json.loads((directory / "vm.json").read_text())["derived_from"],
                         BASE_UUID)
        self.assertEqual(self.passed(self.cli("shutdown", **selection)), "stopped")
        value = json.loads(self.passed(self.release(selection)))
        self.assertEqual(value["data"]["disposition"], "retained")
        self.assertTrue((directory / "disk.qcow2").is_file())
        self.assertEqual(self.inventory()["retained"], 1)

    def test_persistent_workspace_is_the_configured_vm(self):
        port = str(base.MODULE.free_port())
        selection = self.acquired("persistent", **{f"{self.prefix}_QEMU_SSH_PORT": port})
        self.assertEqual(list(self.pool.iterdir()), [])
        self.assertEqual(self.passed(self.cli("ssh-port", **selection)), port)
        value = json.loads(self.passed(self.release(selection)))
        self.assertEqual(value["data"]["disposition"], "retained")
        self.assertEqual(self.passed(self.provider("status")), "started")
        self.assertEqual(self.refusal(self.acquire("isolated")), "source_not_stopped")

    def test_a_fixed_port_is_not_passed_on_to_a_derived_workspace(self):
        with socket.socket() as holder:  # As the configured VM would hold it.
            holder.bind(("127.0.0.1", 0))
            holder.listen()
            port = str(holder.getsockname()[1])
            selection = self.acquired(
                "isolated", **{f"{self.prefix}_QEMU_SSH_PORT": port})
            self.assertNotEqual(self.passed(self.cli("ssh-port", **selection)), port)
            # The same port from a configuration file, which every nested script
            # reads again.
            configuration = self.root / "config"
            configuration.write_text(f"{self.prefix}_QEMU_SSH_PORT={port}\n")
            selection.pop(f"{self.prefix}_QEMU_SSH_PORT")
            selection[f"{self.prefix}_CONFIG_FILE"] = str(configuration)
            self.passed(self.cli("shutdown", **selection))
            self.passed(self.cli("up", **selection))
            self.assertNotEqual(self.passed(self.cli("ssh-port", **selection)), port)
            self.passed(self.release(selection))


class LinuxAdapterTests(AdapterCases, base.ProviderTestCase):
    system, prefix, command = "linux", "LINUXVM", "bin/linuxvm"
    uuid_key = "EXPECTED_UUID"
    extra = {"EXPECTED_NAME": "fixture-vm"}

    def verify_selected(self, selection):
        value = json.loads(self.passed(self.cli("guard-status", **selection)))
        self.assertEqual((value["mutationTargetVerified"], value["targetRole"]),
                         (True, "disposable"))
        self.assertEqual(self.passed(self.cli(
            "exec", "--", "/bin/echo", "ok", **selection)), "/bin/echo ok")


class WindowsAdapterTests(AdapterCases, base.ProviderTestCase):
    system, prefix, command = "windows", "WINVM", "bin/winvm"
    uuid_key = "EXPECTED_UTM_ID"
    extra = {"TARGET_FILE": "/dev/null", "SSH_HOST": "appliance@example-vm"}

    def verify_selected(self, selection):
        value = json.loads(self.passed(self.cli(
            "assert-target", "connect", "--json", **selection)))
        self.assertEqual((value["identity_pin"], value["role"], value["state"]),
                         ("verified", "seal", "started"))
        carrier = self.root / "carrier"
        carrier.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@"\n')
        carrier.chmod(0o700)
        words = self.passed(self.cli("ssh", "probe", **selection,
                                     WINVM_SSH_BIN=str(carrier))).splitlines()
        self.assertEqual(words[words.index("-p") + 1],
                         self.passed(self.cli("ssh-port", **selection)))


if __name__ == "__main__":
    unittest.main()
