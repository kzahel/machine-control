"""Exercise the headless QEMU adapter's policy and port routing without a VM."""
import json
import os
from pathlib import Path
import shutil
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
printf '%s|%s|%s|%s|%s\n' "$*" "$MC_QEMU_VM_DIR" "$MC_QEMU_EXPECTED_UUID" \
    "$MC_QEMU_SSH_PORT" "$MC_QEMU_BOOT_TIMEOUT" >>"$STUB_LOG"
case "$1" in
    status) printf '%s\n' "${STUB_STATUS:-started}" ;;
    inspect) exit "${STUB_INSPECT_EXIT:-0}" ;;
    resolve-uuid) printf '%s\n' "$MC_QEMU_EXPECTED_UUID" ;;
    ip) printf '127.0.0.1\n' ;;
    ssh-port) printf '50022\n' ;;
    ssh-ready) exit "${STUB_SSH_EXIT:-0}" ;;
    pull)
        nonce="${2##*post-update-}"
        printf '{"schema":"machine-control-windows-post-update/v0","mode":"repair","nonce":"%s","healthy":true,"checks":[]}\n' \
            "${nonce%.json}" >"$3" ;;
esac
'''


@unittest.skipUnless(os.name == "posix", "POSIX controller scripts")
class QemuMacosProviderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.carrier_log = self.root / "carrier-log"
        for name, body in (("python", STUB), (
                "carrier", '#!/usr/bin/env bash\nprintf "%s\\n" "$@" >"$CARRIER_LOG"\n')):
            (self.root / name).write_text(body)
            (self.root / name).chmod(0o700)
        self.log = self.root / "log"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("WINVM_", "MACHINE_CONTROL_", "MC_QEMU_"))}
        self.env.update({
            "PYTHON": str(self.root / "python"), "REAL_PYTHON": sys.executable,
            "STUB_LOG": str(self.log), "CARRIER_LOG": str(self.carrier_log),
            "WINVM_CONFIG_FILE": "/dev/null",
            "WINVM_TARGET_FILE": str(self.root / "target"),
            "WINVM_PROVIDER": "qemu-macos", "WINVM_UTM_NAME": "fixture-vm",
            "WINVM_EXPECTED_UTM_ID": IDENTIFIER, "WINVM_TARGET_ROLE": "candidate",
            "WINVM_QEMU_VM_DIR": "/private/fixture-vm",
            "WINVM_SSH_HOST": "appliance@example-vm",
            "WINVM_SSH_BIN": str(self.root / "carrier"),
            "WINVM_NC_BIN": str(self.root / "carrier"),
            "WINVM_WORKSPACE_STATE_DIR": str(self.root / "state"),
        })

    def run_script(self, script, *arguments, **changes):
        return subprocess.run(
            ["bash", str(ROOT / script), *arguments], env={**self.env, **changes},
            capture_output=True, text=True, timeout=30)

    def provider(self, *arguments, **changes):
        return self.run_script("providers/qemu-macos/provider.sh", *arguments, **changes)

    def default(self, script, *arguments, **changes):
        """Run without WINVM_PROVIDER, past the claim gate."""
        environment = {**self.env, "MACHINE_CONTROL_CLAIM_POLICY": "optional", **changes}
        if "WINVM_PROVIDER" not in changes:
            del environment["WINVM_PROVIDER"]
        return subprocess.run(["bash", str(ROOT / script), *arguments], env=environment,
                              capture_output=True, text=True, timeout=30)

    def commands(self):
        return [row.split("|")[0] for row in self.log.read_text().splitlines()]

    def test_ssh_uses_the_live_forwarded_port(self):
        result = self.provider("ssh-exec", "probe")
        self.assertEqual(result.returncode, 0, result.stderr)
        carrier = self.carrier_log.read_text().splitlines()
        self.assertEqual(carrier[carrier.index("-p") + 1], "50022")
        for expected in ("HostName=127.0.0.1", "HostKeyAlias=example-vm", "ProxyCommand=none"):
            self.assertIn(expected, carrier)
        self.assertNotIn("start", self.commands())

    def test_ssh_waits_for_the_banner_on_a_started_target(self):
        # `up` returns at guest-agent readiness, seconds before sshd answers.
        self.assertEqual(self.provider("up").returncode, 0)
        self.assertEqual(self.provider("ssh-exec", "probe").returncode, 0)
        commands = self.commands()
        self.assertEqual(commands.count("start"), 1)
        self.assertEqual(commands[-3:], ["ssh-ready --wait", "ip", "ssh-port"])
        self.carrier_log.unlink()
        refused = self.provider("ssh-exec", "probe", STUB_SSH_EXIT="1")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("Timed out waiting", refused.stderr)
        self.assertFalse(self.carrier_log.exists())

    def test_a_diagnostic_does_not_wait_a_whole_boot_for_ssh(self):
        for allowed, expected in (("true", "600"), ("false", "30")):
            self.assertEqual(self.provider(
                "ssh-exec", "probe", WINVM_SSH_ALLOW_START=allowed).returncode, 0)
            waits = [row.split("|")[-1] for row in self.log.read_text().splitlines()
                     if row.startswith("ssh-ready --wait|")]
            self.assertEqual(waits[-1], expected)

    def test_ssh_starts_a_stopped_target_only_when_allowed(self):
        refused = self.provider("ssh-exec", "probe", STUB_STATUS="stopped",
                                WINVM_SSH_ALLOW_START="false")
        self.assertNotEqual(refused.returncode, 0)
        self.assertNotIn("start", self.commands())
        self.assertEqual(
            self.provider("ssh-exec", "probe", STUB_STATUS="stopped").returncode, 0)
        self.assertIn("ssh-ready --wait", self.commands())

    def test_proxy_ignores_the_guest_port_ssh_passes(self):
        result = self.run_script("providers/qemu-macos/ssh-proxy", "22",
                                 MACHINE_CONTROL_CLAIM_POLICY="optional")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.carrier_log.read_text().split(), ["127.0.0.1", "50022"])
        config = self.run_script("bin/winvm", "ssh-config", "example",
                                 MACHINE_CONTROL_CLAIM_POLICY="optional").stdout
        self.assertIn("/providers/qemu-macos/ssh-proxy %p", config)

    def test_qemu_macos_is_the_default_provider(self):
        config = self.default("bin/winvm", "ssh-config", "example")
        self.assertIn("/providers/qemu-macos/ssh-proxy %p", config.stdout, config.stderr)
        value = json.loads(self.default("bin/winvm", "capabilities", "--json").stdout)
        self.assertEqual(value["provider"], "qemu-macos")
        self.assertEqual(self.default("bin/winvm", "up").stdout, "127.0.0.1\n")
        self.assertIn("start", self.commands())
        claim = self.default("bin/winvm", "claim-status", "--json")
        self.assertEqual(claim.returncode, 0, claim.stderr)

    def test_a_configuration_file_can_select_another_provider(self):
        configuration = self.root / "config"
        for provider in ("utm-macos", "libvirt-linux"):
            configuration.write_text(f"WINVM_PROVIDER={provider}\n")
            result = self.default("bin/winvm", "ssh-config", "example",
                                  WINVM_CONFIG_FILE=str(configuration))
            self.assertIn(f"/providers/{provider}/ssh-proxy %p", result.stdout, result.stderr)

    def test_factory_commands_name_the_providers_that_have_one(self):
        for arguments in (("factory-create", "x", "a", "b"), ("factory-preflight", "x"),
                          ("factory-stages", "preflight", "--json"),
                          ("factory-stages", "--json"), ("factory-status", "--json"),
                          ("factory-detach-media",)):
            with self.subTest(arguments=arguments):
                # No candidate exists yet, so a claim demand would mislead.
                result = self.default("bin/winvm", *arguments,
                                      MACHINE_CONTROL_CLAIM_POLICY="required")
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertIn("WINVM_PROVIDER=utm-macos", result.stderr)
                self.assertIn("libvirt-linux", result.stderr)
                self.assertNotIn("claim", result.stderr)
        self.assertFalse(self.log.exists())
        self.assertNotEqual(self.provider("factory-create", "x").returncode, 0)

    def test_a_stale_proxy_entry_is_refused(self):
        for provider in ("utm-macos", "libvirt-linux"):
            result = self.default(f"providers/{provider}/ssh-proxy", "22")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("winvm ssh-config", result.stderr)
            # A provider set only in the caller's environment is lost under ssh.
            self.assertIn(f"set WINVM_PROVIDER={provider} in config.local", result.stderr)
            self.assertIn("ProxyCommand", result.stderr)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.carrier_log.exists())

    def test_a_proxy_proceeds_only_for_its_selected_provider(self):
        # The real proxies and configuration over a CLI that stops at the first
        # call, which every proxy makes right after the provider check.
        providers = ("utm-macos", "libvirt-linux", "qemu-macos")
        tree, calls = self.root / "tree", self.root / "calls"
        for name in ("scripts/common.sh", *(f"providers/{name}/ssh-proxy" for name in providers)):
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, tree / name)
        command = tree / "bin/winvm"
        command.parent.mkdir()
        command.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >>"$CALLS"\nexit 3\n')
        command.chmod(0o700)
        for proxy in providers:
            for selected in providers:
                with self.subTest(proxy=proxy, selected=selected):
                    calls.unlink(missing_ok=True)
                    result = subprocess.run(
                        ["bash", str(tree / f"providers/{proxy}/ssh-proxy"), "22"],
                        env={**self.env, "WINVM_PROVIDER": selected, "CALLS": str(calls)},
                        capture_output=True, text=True, timeout=30)
                    if proxy == selected:
                        self.assertEqual((result.returncode, result.stderr), (3, ""))
                        self.assertEqual(calls.read_text(), "assert-target connect\n")
                    else:
                        self.assertEqual(result.returncode, 1)
                        self.assertFalse(calls.exists())

    def test_guest_agent_repair_reports_its_own_route(self):
        result = self.default("bin/winvm", "post-update", "repair", "--json",
                              WINVM_SSH_BIN="/usr/bin/false", WINVM_BOOT_TIMEOUT="1")
        report = json.loads(result.stdout)
        self.assertEqual((report["route"], report["failure"]),
                         ("qemu_guest_agent", "key_only_ssh_not_restored"), result.stderr)

    def test_doctor_explains_a_missing_directory_and_an_unresolved_pin(self):
        def identity(**changes):
            report = json.loads(self.default(
                "bin/winvm", "doctor", "--json", STUB_INSPECT_EXIT="1", STUB_STATUS="stopped",
                **changes).stdout)
            self.assertFalse(report["ready"])
            (check,) = [item for item in report["checks"] if item["id"] == "identity"]
            self.assertEqual(check["status"], "fail")
            return check["summary"]

        self.assertIn("WINVM_QEMU_VM_DIR is not set", identity(WINVM_QEMU_VM_DIR=""))
        unresolved = identity()
        self.assertIn("does not resolve the pinned target", unresolved)
        self.assertNotIn("UTM", unresolved)

    def test_lifecycle_and_capabilities(self):
        self.assertEqual(self.provider("up").stdout, "127.0.0.1\n")
        self.assertEqual(self.commands()[-3:], ["start", "agent-ready", "ip"])
        self.assertEqual(self.provider("disposable-up").stdout, "127.0.0.1\n")
        self.assertIn("start --disposable", self.commands())
        value = json.loads(self.provider("capabilities", "--json").stdout)
        self.assertEqual(value["acceleration"], {"required": "hvf", "architecture": "aarch64"})
        self.assertEqual(value["lifecycle"]["default_down_action"], "guest-shutdown")
        self.assertEqual(value["lifecycle"]["suspend"]["availability"], "unavailable")
        for command in ("seal", "export-image", "factory-create", "delete"):
            self.assertNotEqual(self.provider(command, "x").returncode, 0)

    def test_policy_refuses_before_the_core(self):
        for change in ({"WINVM_EXPECTED_UTM_ID": ""}, {"WINVM_TARGET_ROLE": "unclassified"},
                       {"WINVM_TARGET_ROLE": "source"}):
            for command in ("up", "force-stop", "ssh-exec"):
                with self.subTest(change=change, command=command):
                    self.assertNotEqual(self.provider(command, **change).returncode, 0)
                    self.assertFalse(self.log.exists())
        for command in ("screenshot", "type", "click", "key"):
            self.assertNotEqual(
                self.provider(command, "1", "2", WINVM_FORBID_OUTER_UI="true").returncode, 0)
            self.assertFalse(self.log.exists())

    def test_shared_helpers_route_by_provider(self):
        script = 'source "$1"; winvm_ssh_port; winvm_ssh_endpoint_check 127.0.0.1 50022 1'

        def helper(**changes):
            return subprocess.run(
                ["bash", "-c", script, "_", str(ROOT / "scripts/common.sh")],
                env={**self.env, **changes}, capture_output=True, text=True, timeout=30)

        ready = helper()
        self.assertEqual((ready.returncode, ready.stdout), (0, "50022\n"), ready.stderr)
        self.assertNotEqual(helper(STUB_SSH_EXIT="1").returncode, 0)
        other = helper(WINVM_PROVIDER="utm-macos", WINVM_SSH_PORT="2022")
        self.assertEqual((other.returncode, other.stdout), (0, "2022\n"))
        self.assertIn("-z", self.carrier_log.read_text())


if __name__ == "__main__":
    unittest.main()
