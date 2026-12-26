"""Provider behavior against a fake QEMU; no hypervisor or VM is used."""

import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import signal
import stat
import struct
import sys
import tempfile
import unittest
from unittest import mock
import zlib


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import qemu_provider as MODULE  # noqa: E402
from qemu_provider import ProviderError  # noqa: E402


FAKE = Path(__file__).parent / "fixtures/fake_qemu.py"
VM_UUID = "11111111-2222-4333-8444-555555555555"
MAC = "02:00:00:00:00:01"


def sparse(path, size=MODULE.PFLASH_BYTES):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        stream.truncate(size)
    return path


@unittest.skipUnless(os.name == "posix", "the provider controls POSIX processes")
class ProviderTestCase(unittest.TestCase):
    def setUp(self):
        # Short, so runtime sockets fit even where TMPDIR is long.
        self.root = Path(tempfile.mkdtemp(prefix="mcq", dir="/tmp")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        tools = self.root / "bin"
        tools.mkdir()
        for name in ("qemu-system-aarch64", "qemu-img", "swtpm"):
            # A copy, because the provider resolves links to find its siblings.
            shutil.copy(FAKE, tools / name)
        self.firmware = sparse(self.root / "share/qemu/edk2-aarch64-code.fd")
        self.vm = self.root / "vm"
        self.environment = {
            "MC_QEMU_VM_DIR": str(self.vm),
            "MC_QEMU_EXPECTED_UUID": VM_UUID.upper(),
            "MC_QEMU_BIN": str(tools / "qemu-system-aarch64"),
            "MC_QEMU_SWTPM": str(tools / "swtpm"),
            "MC_QEMU_RUNTIME_DIR": str(self.root / "run"),
            "MC_QEMU_BOOT_TIMEOUT": "5",
            "MC_QEMU_SHUTDOWN_TIMEOUT": "4",
            "MC_QEMU_EXEC_TIMEOUT": "5",
            "FAKE_QEMU_INPUT": str(self.root / "input.json"),
        }
        clean = {key: value for key, value in os.environ.items()
                 if not key.startswith(("MC_QEMU_", "FAKE_QEMU_"))}
        for patch in (
            mock.patch.dict(os.environ, {**clean, **self.environment}, clear=True),
            mock.patch.object(MODULE.platform, "system", return_value="Darwin"),
            mock.patch.object(MODULE.platform, "machine", return_value="arm64"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def write_vm(self, directory=None, **changes):
        directory = directory or self.vm
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "disk.qcow2").write_bytes(b"QFI\xfbbase")
        sparse(directory / "efi_vars.fd")
        value = {
            "schema": MODULE.MANIFEST_SCHEMA, "uuid": VM_UUID, "name": "fixture-vm",
            "os": "linux", "arch": "aarch64", "cpus": 4, "memory_mb": 4096,
            "disk": "disk.qcow2", "disk_interface": "virtio-blk",
            "efi_vars": "efi_vars.fd", "mac_address": MAC, **changes,
        }
        (directory / "vm.json").write_text(json.dumps(value))
        return MODULE.load_manifest(directory)

    def configuration(self):
        return MODULE.Configuration.from_environment()

    def call(self, *arguments):
        output, errors = io.TextIOWrapper(io.BytesIO()), io.TextIOWrapper(io.BytesIO())
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = MODULE.main(list(arguments))
        for stream in (output, errors):
            stream.flush()
        return (code, output.buffer.getvalue().decode().strip(),
                errors.buffer.getvalue().decode().strip())

    def ok(self, *arguments):
        code, output, errors = self.call(*arguments)
        self.assertEqual(code, 0, errors)
        return output

    def refused(self, code, *arguments):
        status, _, errors = self.call(*arguments)
        self.assertEqual(status, 1)
        self.assertTrue(errors.startswith(code + ":"), errors)

    def start(self, *arguments):
        self.addCleanup(self.call, "force-stop")
        self.ok("start", *arguments)
        return MODULE.runtime_directory(
            self.configuration(), MODULE.load_manifest(self.vm))


class ManifestTests(ProviderTestCase):
    def test_paths_resolve_against_the_vm_directory(self):
        manifest = self.write_vm(extra_drives=["/example/tools.iso"])
        self.assertEqual(manifest.disk, self.vm / "disk.qcow2")
        self.assertEqual(manifest.extra_drives, (Path("/example/tools.iso"),))
        self.assertEqual((manifest.display_width, manifest.display_height), (1280, 800))

    def test_invalid_fields_are_refused(self):
        for change in (
            {"schema": "other"}, {"uuid": "nope"}, {"os": "plan9"}, {"cpus": 0},
            {"cpus": True}, {"memory_mb": "4096"}, {"disk_interface": "ide"},
            {"mac_address": "02:00"}, {"tpm": "yes"}, {"name": "a,b"},
            {"arch": "x86_64"}, {"disk": ""}, {"extra_drives": "x"},
            {"backing": {"path": "/x"}}, {"disk_serial": "a,b"},
        ):
            with self.subTest(change=change), self.assertRaises(ProviderError):
                self.write_vm(**change)

    def test_identity_must_match_private_inventory(self):
        self.write_vm()
        self.assertEqual(json.loads(self.ok("inspect"))["acceleration"], "hvf")
        with mock.patch.dict(os.environ, {"MC_QEMU_EXPECTED_NAME": "other"}):
            self.refused("identity_mismatch", "status")
        with mock.patch.dict(os.environ, {
            "MC_QEMU_EXPECTED_UUID": "99999999-2222-4333-8444-555555555555"
        }):
            self.refused("identity_mismatch", "start")
        with mock.patch.dict(os.environ, {"MC_QEMU_EXPECTED_UUID": ""}):
            self.refused("identity_unpinned", "status")
            self.assertEqual(self.ok("resolve-uuid"), VM_UUID)
        with mock.patch.dict(os.environ, {"MC_QEMU_VM_DIR": ""}):
            self.refused("identity_unpinned", "status")

    def test_identity_only_inspection_ignores_storage_but_not_identity(self):
        self.write_vm()
        (self.vm / "disk.qcow2").unlink()
        self.refused("storage_unavailable", "inspect")
        self.assertEqual(json.loads(self.ok("inspect", "--identity-only")), {
            "schema": MODULE.INSPECT_SCHEMA, "identityVerified": True, "os": "linux"})
        for change in ({"MC_QEMU_EXPECTED_NAME": "other"}, {"MC_QEMU_EXPECTED_UUID":
                       "99999999-2222-4333-8444-555555555555"}):
            with mock.patch.dict(os.environ, change):
                self.refused("identity_mismatch", "inspect", "--identity-only")

    def test_unusable_storage_is_refused(self):
        self.write_vm()
        (self.vm / "disk.qcow2").write_bytes(b"raw")
        self.refused("storage_invalid", "inspect")
        self.write_vm()
        sparse(self.vm / "efi_vars.fd", 4096)
        self.refused("storage_invalid", "inspect")


class CommandLineTests(ProviderTestCase):
    def arguments(self, manifest, **changes):
        values = {"disk": manifest.disk, "efi_vars": manifest.efi_vars,
                  "ssh_port": 2222, **changes}
        return MODULE.qemu_arguments(
            self.configuration(), manifest, Path("/run/example"), **values)

    def test_linux(self):
        joined = " ".join(self.arguments(self.write_vm()))
        for expected in (
            "-display none", "-machine virt,accel=hvf,highmem=on", "-cpu host",
            f"-uuid {VM_UUID}", "virtio-gpu-pci,xres=1280,yres=800",
            "virtio-blk-pci,drive=disk0,bootindex=0",
            "user,id=net0,hostfwd=tcp:127.0.0.1:2222-:22",
            f"virtio-net-pci,netdev=net0,mac={MAC}",
            "path=/run/example/qga.sock", "name=org.qemu.guest_agent.0",
            "-qmp unix:/run/example/qmp.sock,server=on,wait=off",
            "usb-kbd", "usb-tablet",
            f"unit=0,format=raw,readonly=on,file={self.firmware}",
        ):
            self.assertIn(expected, joined)
        for absent in ("ramfb", "tpm", "0.0.0.0", "vmnet"):
            self.assertNotIn(absent, joined)

    def test_windows_uses_nvme_and_never_virtio_gpu(self):
        joined = " ".join(self.arguments(self.write_vm(
            os="windows", disk_interface="nvme", disk_serial="FIXTURE-1",
            extra_drives=["tools.iso"])))
        self.assertIn("nvme,drive=disk0,bootindex=0,serial=FIXTURE-1", joined)
        self.assertIn("-device ramfb", joined)
        # The guest's VirtIO display driver bugchecks when both are present.
        self.assertNotIn("virtio-gpu", joined)
        self.assertIn("media=cdrom,readonly=on,file=" + str(self.vm / "tools.iso"), joined)

    def test_disposable_paths_and_tpm(self):
        joined = " ".join(self.arguments(
            self.write_vm(tpm=True), disk=Path("/run/a,b.qcow2")))
        self.assertIn("file=/run/a,,b.qcow2", joined)
        self.assertNotIn(str(self.vm / "disk.qcow2"), joined)
        self.assertIn("socket,id=chrtpm,path=/run/example/swtpm.sock", joined)
        self.assertIn("tpm-tis-device,tpmdev=tpm0", joined)

    def test_runtime_paths_always_fit_a_unix_socket(self):
        manifest = self.write_vm()
        with mock.patch.dict(os.environ, {"MC_QEMU_RUNTIME_DIR": "/tmp/" + "x" * 90}):
            self.refused("runtime_path_invalid", "start")
        with mock.patch.dict(os.environ, {
            "MC_QEMU_RUNTIME_DIR": "", "XDG_STATE_HOME": "/home/" + "x" * 90
        }):
            path = MODULE.default_runtime_directory(self.configuration(), manifest)
            self.assertEqual(path.parent, Path(f"/tmp/mc-qemu-{os.getuid()}"))
        # Copies sharing a UUID must not share sockets.
        other = self.write_vm(self.root / "copy")
        self.assertNotEqual(
            *(MODULE.default_runtime_directory(self.configuration(), item)
              for item in (manifest, other)))

    def test_qemu_img_comes_from_the_selected_qemu(self):
        with mock.patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}):
            self.assertEqual(MODULE.qemu_img_binary(self.configuration()),
                             str(self.root / "bin/qemu-img"))


class LifecycleTests(ProviderTestCase):
    def test_start_status_and_clean_shutdown(self):
        manifest = self.write_vm()
        self.assertEqual(self.ok("status"), "stopped")
        runtime = self.start()
        self.assertEqual(self.ok("status"), "started")
        self.assertEqual(stat.S_IMODE(runtime.stat().st_mode), 0o700)
        self.assertEqual(self.ok("ip"), "127.0.0.1")
        state = json.loads((runtime / "state.json").read_text())
        self.assertEqual(self.ok("ssh-port"), str(state["ssh_port"]))
        self.assertEqual((runtime / "pid").read_text().strip(), str(state["pid"]))
        self.assertEqual(self.call("ssh-ready")[0], 0)
        self.ok("start")  # Already running is not an error, nor a second VM.
        self.assertEqual(
            json.loads((runtime / "state.json").read_text())["pid"], state["pid"])
        self.assertEqual(self.ok("shutdown"), "stopped")
        self.assertEqual(self.ok("status"), "stopped")
        self.assertFalse(MODULE.is_running(manifest))
        self.assertLessEqual({path.name for path in runtime.iterdir()},
                             {"qemu.log", "serial.log"})
        self.refused("target_not_running", "ip")

    def test_shutdown_presses_the_power_button_when_the_agent_refuses(self):
        self.write_vm()
        with mock.patch.dict(os.environ, {"FAKE_QEMU_MODE": "agent-refuses-shutdown"}):
            self.start()
        self.assertEqual(self.ok("shutdown"), "stopped")

    def test_shutdown_timeout_never_kills_the_guest(self):
        self.write_vm()
        with mock.patch.dict(os.environ, {"FAKE_QEMU_MODE": "ignore-power"}):
            self.start()
        with mock.patch.object(MODULE, "request_agent_shutdown", return_value=False), \
             mock.patch.dict(os.environ, {"MC_QEMU_SHUTDOWN_TIMEOUT": "1"}):
            self.refused("lifecycle_timeout", "shutdown")
        self.assertEqual(self.ok("status"), "started")

    def test_force_stop_escalates_to_sigkill(self):
        manifest = self.write_vm()
        with mock.patch.dict(os.environ, {"FAKE_QEMU_MODE": "ignore-quit"}):
            self.start()
        waits = []

        def short_wait(target, timeout):
            waits.append(timeout)
            return original(target, 0.4)

        original = MODULE.wait_until_exited
        with mock.patch.object(MODULE, "wait_until_exited", short_wait), \
             mock.patch.object(MODULE, "Qmp", side_effect=ProviderError("x", "x")):
            self.assertEqual(self.ok("force-stop"), "stopped")
        self.assertEqual(len(waits), 3)
        self.assertFalse(MODULE.is_running(manifest))
        self.assertEqual(self.ok("force-stop"), "stopped")

    def test_a_dead_vm_leaves_no_stale_state(self):
        self.write_vm()
        runtime = self.start()
        os.kill(int((runtime / "pid").read_text()), signal.SIGKILL)
        self.assertTrue(MODULE.wait_until_exited(MODULE.load_manifest(self.vm), 5))
        self.assertTrue((runtime / "qmp.sock").exists())
        self.assertEqual(self.ok("status"), "stopped")
        self.assertFalse((runtime / "qmp.sock").exists())
        self.assertFalse((runtime / "pid").exists())

    def test_a_different_runtime_root_still_finds_the_running_vm(self):
        self.write_vm()
        runtime = self.start()
        with mock.patch.dict(os.environ, {"MC_QEMU_RUNTIME_DIR": str(self.root / "r2")}):
            self.assertEqual(self.ok("status"), "started")
            self.ok("start")
            self.assertFalse((self.root / "r2").exists())
            self.assertEqual(MODULE.runtime_directory(
                self.configuration(), MODULE.load_manifest(self.vm)), runtime)

    def test_another_runtime_root_still_cleans_up_what_the_run_left(self):
        self.write_vm(tpm=True)
        elsewhere = {"MC_QEMU_RUNTIME_DIR": str(self.root / "r2")}
        for ending in ("shutdown", "force-stop", "crash"):
            with self.subTest(ending=ending):
                runtime = self.start("--disposable")
                state = json.loads((runtime / "state.json").read_text())
                left = {path.name for path in runtime.iterdir()}
                self.assertLessEqual(
                    {"disposable.qcow2", "efi_vars.fd", "tpm", "qmp.sock", "qga.sock",
                     "swtpm.sock"}, left)
                with mock.patch.dict(os.environ, elsewhere):
                    if ending == "crash":
                        os.kill(state["pid"], signal.SIGKILL)
                        self.assertTrue(MODULE.wait_until_exited(
                            MODULE.load_manifest(self.vm), 5))
                        self.assertTrue(MODULE.process_matches(
                            state["swtpm_pid"], str(runtime / "swtpm.sock")))
                        self.assertEqual(self.ok("status"), "stopped")
                    else:
                        self.assertEqual(self.ok(ending), "stopped")
                self.assertLessEqual({path.name for path in runtime.iterdir()},
                                     {"qemu.log", "serial.log"})
                self.assertFalse(MODULE.process_matches(
                    state["swtpm_pid"], str(runtime / "swtpm.sock")))

    def test_a_start_elsewhere_cleans_the_previous_runtime_directory(self):
        self.write_vm()
        runtime = self.start("--disposable")
        os.kill(int((runtime / "pid").read_text()), signal.SIGKILL)
        self.assertTrue(MODULE.wait_until_exited(MODULE.load_manifest(self.vm), 5))
        with mock.patch.dict(os.environ, {"MC_QEMU_RUNTIME_DIR": str(self.root / "r2")}), \
             mock.patch.object(MODULE, "clean_stale_runtime"):
            # As when another caller briefly held the lock during that cleanup.
            self.assertNotEqual(self.start(), runtime)
        self.assertFalse((runtime / "disposable.qcow2").exists())

    def test_a_copied_vm_never_cleans_the_original_runtime(self):
        self.write_vm()
        runtime = self.start("--disposable")
        copy = self.root / "copy"
        shutil.copytree(self.vm, copy)
        with mock.patch.dict(os.environ, {"MC_QEMU_VM_DIR": str(copy)}):
            self.assertEqual(self.ok("status"), "stopped")
            self.assertEqual(self.ok("force-stop"), "stopped")
        self.assertTrue((runtime / "disposable.qcow2").exists())
        self.assertEqual(self.ok("status"), "started")

    def test_disposable_run_keeps_the_disk_and_discards_its_overlay(self):
        self.write_vm()
        before = [(self.vm / name).stat().st_mtime_ns
                  for name in ("disk.qcow2", "efi_vars.fd")]
        runtime = self.start("--disposable")
        self.assertTrue((runtime / "disposable.qcow2").exists())
        self.assertTrue((runtime / "efi_vars.fd").exists())
        self.refused("lifecycle_state_invalid", "start", "--disposable")
        self.ok("force-stop")
        self.assertFalse((runtime / "disposable.qcow2").exists())
        self.assertFalse((runtime / "efi_vars.fd").exists())
        self.assertEqual(before, [(self.vm / name).stat().st_mtime_ns
                                  for name in ("disk.qcow2", "efi_vars.fd")])

    def test_launch_failures_are_reported_and_cleaned(self):
        manifest = self.write_vm()
        with mock.patch.dict(os.environ, {"FAKE_QEMU_MODE": "crash"}):
            self.refused("launch_failed", "start")
        with mock.patch.dict(os.environ, {"FAKE_QEMU_MODE": "wrong-uuid"}):
            self.refused("identity_mismatch", "start")
        self.assertFalse(MODULE.is_running(manifest))
        self.assertEqual(self.ok("status"), "stopped")

    def test_a_lost_port_race_is_retried_but_a_configured_port_is_not(self):
        self.write_vm()
        marker = self.root / "raced"
        with mock.patch.dict(os.environ, {
            "FAKE_QEMU_PORT_BUSY_ONCE": str(marker),
            "MC_QEMU_SSH_PORT": str(MODULE.free_port()),
        }):
            self.refused("ssh_port_unavailable", "start")
            marker.unlink()
            os.environ["MC_QEMU_SSH_PORT"] = ""  # As an adapter passes "unset".
            self.start()
        self.assertEqual(self.ok("status"), "started")

    def test_a_listening_forward_without_sshd_is_not_ready(self):
        self.write_vm()
        with mock.patch.dict(os.environ, {"FAKE_QEMU_MODE": "no-sshd"}):
            self.start()
        self.assertEqual(self.call("ssh-ready")[0], 1)

    def test_tpm_helper_lives_and_dies_with_the_vm(self):
        self.write_vm(tpm=True)
        runtime = self.start()
        pid = json.loads((runtime / "state.json").read_text())["swtpm_pid"]
        marker = str(runtime / "swtpm.sock")
        self.assertTrue(MODULE.process_matches(pid, marker))
        self.assertTrue((self.vm / "tpm").is_dir())
        self.ok("force-stop")
        self.assertFalse(MODULE.process_matches(pid, marker))
        with mock.patch.dict(os.environ, {"MC_QEMU_SWTPM": "absent-swtpm"}):
            self.refused("host_not_ready", "start")


class GuestAgentTests(ProviderTestCase):
    def test_exec_survives_stale_bytes_and_returns_streams_and_status(self):
        self.write_vm()
        self.start()
        self.assertEqual(self.call("agent-ready")[0], 0)
        self.assertEqual(self.call("exec", "--", "/bin/echo", "a b"),
                         (0, "/bin/echo a b", "warning"))
        self.assertEqual(self.call("exec", "--", "/bin/sh", "fail")[0], 7)
        self.refused("arguments_invalid", "exec", "--")

    def test_files_round_trip_in_chunks(self):
        self.write_vm()
        self.start()
        source, output = self.root / "source", self.root / "output"
        source.write_bytes(os.urandom(MODULE.FILE_CHUNK * 2 + 17))
        self.ok("push", str(source), "/guest/file")
        self.ok("pull", "/guest/file", str(output))
        self.assertEqual(source.read_bytes(), output.read_bytes())

    def test_a_silent_agent_is_not_ready(self):
        self.write_vm()
        with mock.patch.dict(os.environ, {"FAKE_QEMU_MODE": "no-agent"}):
            self.start()
        self.assertEqual(self.call("agent-ready")[0], 1)
        with mock.patch.dict(os.environ, {"MC_QEMU_BOOT_TIMEOUT": "1"}):
            self.refused("guest_agent_unavailable", "exec", "--", "/bin/true")

    def test_linux_reboot_refuses_other_guests(self):
        self.write_vm(os="windows")
        self.refused("operation_unsupported", "reboot-linux")


class RecoveryTests(ProviderTestCase):
    def test_screenshot_is_a_private_valid_png(self):
        self.write_vm()
        runtime = self.start()
        output = self.root / "shots/screen.png"
        self.ok("screenshot", str(output))
        data = output.read_bytes()
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", data[16:24]), (2, 2))
        start = data.index(b"IDAT")
        length = struct.unpack(">I", data[start - 4:start])[0]
        self.assertEqual(zlib.decompress(data[start + 4:start + 4 + length]),
                         b"\0" + bytes(range(6)) + b"\0" + bytes(range(6, 12)))
        self.assertFalse((runtime / "screendump.ppm").exists())
        link = self.root / "link.png"
        link.symlink_to(output)
        self.refused("capture_destination_invalid", "screenshot", str(link))

    def test_ppm_parser_refuses_truncation_and_accepts_comments(self):
        self.assertTrue(MODULE.ppm_to_png(b"P6\n# note\n1 1\n255\n\0\0\0"))
        for bad in (b"P6\n2 2\n255\n\0", b"P5\n1 1\n255\n\0", b"P6\n0 1\n255\n"):
            with self.assertRaises(ProviderError):
                MODULE.ppm_to_png(bad)

    def test_input_events(self):
        self.write_vm()
        self.start()
        self.assertEqual(self.call("recovery-ready")[0], 0)
        self.ok("input-key", "enter")
        self.ok("input-text", "aB")
        self.ok("input-click", "1280", "800", "0", "799", "left")
        self.ok("input-drag", "1280", "800", "0", "0", "1279", "799", "left")
        batches = json.loads((self.root / "input.json").read_text())
        self.assertEqual(len(batches), 5)
        self.assertEqual(batches[3][1]["data"], {"axis": "y", "value": 0x7FFF})
        self.assertEqual(len(batches[4]), 6)
        self.refused("input_character_unsupported", "input-text", "caf\u00e9")
        self.refused("input_key_unsupported", "input-key", "launch")


class ImportTests(ProviderTestCase):
    def bundle(self, *, interface="VirtIO", tpm=False, **changes):
        source = self.root / "Fixture.utm"
        shutil.rmtree(source, ignore_errors=True)
        sparse(source / "Data/efi_vars.fd")
        (source / "Data/system.qcow2").write_bytes(b"QFI\xfbsource")
        config = {
            "Backend": "QEMU",
            "Information": {"UUID": VM_UUID.upper(), "Name": "fixture-vm"},
            "System": {"Architecture": "aarch64", "CPUCount": 6, "MemorySize": 8192},
            "QEMU": {"UEFIBoot": True, "TPMDevice": tpm},
            "Drive": [
                {"ImageType": "Disk", "ImageName": "system.qcow2", "ReadOnly": False,
                 "Interface": interface, "Identifier": "AAAAAAAA-BBBB-4CCC-8DDD"},
                {"ImageType": "CD", "ReadOnly": True, "Interface": "USB"},
            ],
            "Network": [{"MacAddress": MAC}],
            **changes,
        }
        with (source / "config.plist").open("wb") as stream:
            plistlib.dump(config, stream)
        return source

    def test_copy_mode_for_a_virtio_linux_bundle(self):
        source = self.bundle()
        value = json.loads(self.ok("import-utm", str(source), str(self.vm)))
        self.assertEqual(value["uuid"], VM_UUID.upper())
        self.assertEqual((value["os"], value["disk_interface"], value["cpus"],
                          value["memory_mb"], value["mac_address"], value["tpm"]),
                         ("linux", "virtio-blk", 6, 8192, MAC, False))
        self.assertNotIn("backing", value)
        self.assertEqual((self.vm / "disk.qcow2").read_bytes(), b"QFI\xfbsource")
        self.ok("inspect")
        self.refused("destination_exists", "import-utm", str(source), str(self.vm))

    def test_overlay_mode_for_an_nvme_windows_bundle(self):
        source = self.bundle(interface="NVMe", tpm=True)
        (source / "Data/tpmdata").write_bytes(b"tpm")
        value = json.loads(self.ok(
            "import-utm", str(source), str(self.vm), "--mode", "overlay"))
        self.assertEqual((value["os"], value["disk_interface"], value["tpm"]),
                         ("windows", "nvme", True))
        self.assertEqual(value["backing"]["path"], str(source / "Data/system.qcow2"))
        self.assertEqual((self.vm / "tpmdata").read_bytes(), b"tpm")
        self.assertTrue(json.loads(self.ok("inspect"))["primaryDisk"]["overlay"])
        # Booting the original would corrupt the overlay, so a changed base is fatal.
        (source / "Data/system.qcow2").write_bytes(b"QFI\xfbmodified")
        self.refused("backing_changed", "start")

    def test_a_disk_that_needs_another_file_is_refused_in_both_modes(self):
        source = self.bundle()
        for content in (b"QFI\xfbbacking=/elsewhere/base.qcow2",
                        b"QFI\xfbdata-file=/elsewhere/data.raw", b"raw"):
            (source / "Data/system.qcow2").write_bytes(content)
            for mode in ("copy", "overlay"):
                with self.subTest(content=content, mode=mode):
                    self.refused("source_unsupported", "import-utm", str(source),
                                 str(self.vm), "--mode", mode)
                    self.assertFalse(self.vm.exists())

    def test_linked_bundle_data_is_refused(self):
        outside = sparse(self.root / "outside")
        for name in ("Data/efi_vars.fd", "Data/tpmdata", "Data/system.qcow2", "Data"):
            source = self.bundle(tpm=True)
            target = outside
            if name == "Data":
                target = (source / name).rename(self.root / "moved")
            else:
                (source / name).unlink(missing_ok=True)
            (source / name).symlink_to(target)
            with self.subTest(name=name):
                self.refused("source_invalid", "import-utm", str(source), str(self.vm))
                self.assertFalse(self.vm.exists())

    def test_the_documented_import_commands_run(self):
        readme = (ROOT / "README.md").read_text().replace("\\\n", " ")
        commands = [line for line in readme.splitlines() if " import-utm " in line]
        self.assertEqual(len(commands), 2)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        for command in commands:
            with self.subTest(command=command):
                program, *arguments = shlex.split(
                    command.replace("/ABSOLUTE/", f"{self.root}/ABSOLUTE/"))
                self.assertTrue(os.access(ROOT.parents[1] / program, os.X_OK))
                _, source, destination, *_ = arguments
                Path(source).parent.mkdir(parents=True, exist_ok=True)
                self.bundle().rename(source)
                self.ok(*arguments)
                # The migration guide's cleanup relies on a standalone copy.
                manifest = json.loads((Path(destination) / "vm.json").read_text())
                self.assertNotIn("backing", manifest)

    def test_unsupported_bundles_leave_nothing_behind(self):
        for change in (
            {"Backend": "Apple"}, {"QEMU": {"UEFIBoot": False}}, {"Drive": []},
            {"System": {"Architecture": "x86_64", "MemorySize": 1}},
            {"Drive": [{"ImageType": "Disk", "Interface": "VirtIO",
                        "ImageName": "../escape.qcow2"}]},
        ):
            with self.subTest(change=change):
                self.assertEqual(self.call(
                    "import-utm", str(self.bundle(**change)), str(self.vm))[0], 1)
                self.assertFalse(self.vm.exists())
        source = self.bundle()
        (source / "Data/efi_vars.fd").unlink()
        self.refused("import_failed", "import-utm", str(source), str(self.vm))
        self.assertFalse(self.vm.exists())


class WorkspaceTests(ProviderTestCase):
    def derive(self):
        self.write_vm()
        destination = self.root / "pool/derived"
        value = json.loads(self.ok("workspace-derive", "--name", "derived",
                                   "--destination", str(destination)))
        return destination, {"MC_QEMU_VM_DIR": str(destination),
                             "MC_QEMU_EXPECTED_UUID": value["uuid"]}

    def test_a_running_overlay_locks_out_its_base(self):
        _, derived = self.derive()
        with mock.patch.dict(os.environ, derived):
            self.ok("start")
        try:
            self.assertEqual(self.ok("status"), "stopped")
            clock = iter(range(0, 1000, 10))
            with mock.patch.object(MODULE.time, "monotonic", lambda: next(clock)):
                self.refused("lifecycle_state_invalid", "start")
        finally:
            with mock.patch.dict(os.environ, derived):
                self.ok("force-stop")
        self.start()
        with mock.patch.dict(os.environ, derived):
            self.refused("base_in_use", "start")
        self.refused("source_not_stopped", "workspace-derive", "--name", "second",
                     "--destination", str(self.root / "pool/second"))

    def test_release_removes_only_an_owned_overlay(self):
        destination, derived = self.derive()
        self.refused("protected_workspace", "workspace-release", "--source-uuid", VM_UUID)
        with mock.patch.dict(os.environ, derived):
            self.refused("protected_workspace", "workspace-release", "--source-uuid",
                         derived["MC_QEMU_EXPECTED_UUID"])
            self.ok("workspace-release", "--source-uuid", VM_UUID)
        self.assertFalse(destination.exists())
        self.assertTrue((self.vm / "disk.qcow2").exists())


class HostDoctorTests(ProviderTestCase):
    def test_ready_host_warns_about_optional_tpm(self):
        with mock.patch.dict(os.environ, {"MC_QEMU_SWTPM": "absent-swtpm"}):
            value = json.loads(self.ok("host-doctor"))
        self.assertTrue(value["ready"])
        self.assertEqual(value["acceleration"], {"required": "hvf", "available": True})
        self.assertEqual({item["id"]: item["status"] for item in value["checks"]}["tpm"],
                         "warn")

    def test_missing_pieces_are_named(self):
        self.write_vm(tpm=True)
        with mock.patch.dict(os.environ, {"MC_QEMU_SWTPM": "absent-swtpm"}):
            code, output, _ = self.call("host-doctor")
            self.assertEqual((code, json.loads(output)["failures"]),
                             (1, ["swtpm-unavailable"]))
        with mock.patch.object(MODULE.platform, "system", return_value="Linux"), \
             mock.patch.dict(os.environ, {"MC_QEMU_BIN": "absent-qemu"}):
            code, output, _ = self.call("host-doctor")
        failures = json.loads(output)["failures"]
        self.assertEqual(code, 1)
        self.assertIn("controller-not-apple-silicon-macos", failures)
        self.assertIn("aarch64-qemu-unavailable", failures)
        self.assertIn("hvf-accelerator-unavailable", failures)


if __name__ == "__main__":
    unittest.main()
