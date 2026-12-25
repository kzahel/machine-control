"""A package upgrade refreshes an observer a person installed, and nothing else."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
NATIVE = ROOT / 'desktop/native/linux'
CONFIG = json.loads((ROOT / 'desktop/src-tauri/tauri.linux.conf.json').read_text())['bundle']
PRODUCT = json.loads((ROOT / 'desktop/src-tauri/tauri.conf.json').read_text())['productName']
FILES = ('activityd.py', 'activity_events.py')


def sha(data):
    return hashlib.sha256(data).hexdigest()


@unittest.skipIf(os.name == 'nt', 'Requires a POSIX shell')
class PackageScriptTests(unittest.TestCase):
    """Runs the packaged scripts with each absolute path moved below a fixture."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='mc-deb-'))
        self.addCleanup(shutil.rmtree, self.root)
        self.receipt = self.root / 'usr/local/libexec/machine-control-activity/receipt.json'
        self.systemd = self.root / 'run/systemd/system'
        self.systemd.mkdir(parents=True)
        self.tool('systemctl')
        self.tool('python3')

    def tool(self, name, code=0):
        path = self.root / 'usr/bin' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'#!/bin/sh\necho "{name} $*" >>"{self.root}/calls"\nexit {code}\n')
        path.chmod(0o755)

    def install_observer(self):
        self.receipt.parent.mkdir(parents=True)
        self.receipt.write_text('{}')

    def run_script(self, key, *arguments):
        source = (ROOT / 'desktop/src-tauri' / CONFIG['linux']['deb'][key]).read_text()
        source = re.sub(r'(?<![\w/])/(?=(usr|run|var|etc)/)', f'{self.root}/', source)
        script = self.root / 'script'
        script.write_text(source)
        (self.root / 'calls').write_text('')
        done = subprocess.run(['/bin/sh', str(script), *arguments], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (0, ''), done.stderr)
        self.errors = done.stderr
        return [call.replace(str(self.root), '') for call in (self.root / 'calls').read_text().splitlines()
                if call.startswith('python3')]

    def installer(self, operation):
        return [f'python3 -I -B /usr/lib/{PRODUCT}/linux-runtime/activity-install.py {operation}']

    def test_the_package_carries_the_installer_and_what_it_verifies(self):
        self.assertEqual(CONFIG['resources']['native/linux-runtime/*.py'], 'linux-runtime/')
        self.assertIn('native/linux-runtime/desktop-runtime.json', CONFIG['resources'])
        for name in ('activity-install.py', *FILES):
            self.assertTrue((NATIVE / name).is_file())

    def test_configure_refreshes_an_installed_observer(self):
        self.install_observer()
        self.assertEqual(self.run_script('postInstallScript', 'configure', '0.7.6'), self.installer('install'))
        self.assertEqual(self.errors, '')

    def test_configure_never_installs_one(self):
        self.assertEqual(self.run_script('postInstallScript', 'configure'), [])
        self.receipt.parent.mkdir(parents=True)
        self.assertEqual(self.run_script('postInstallScript', 'configure', '0.7.6'), [])

    def test_other_package_steps_do_nothing(self):
        self.install_observer()
        for arguments in ((), ('abort-upgrade', '0.7.6'), ('triggered', 'x')):
            self.assertEqual(self.run_script('postInstallScript', *arguments), [])
        for arguments in ((), ('upgrade', '0.7.7'), ('deconfigure',)):
            self.assertEqual(self.run_script('preRemoveScript', *arguments), [])

    def test_a_chroot_or_a_disabled_observer_is_left_alone(self):
        self.install_observer()
        self.tool('systemctl', 1)
        self.assertEqual(self.run_script('postInstallScript', 'configure', '0.7.6'), [])
        self.tool('systemctl')
        self.systemd.rmdir()
        self.assertEqual(self.run_script('postInstallScript', 'configure', '0.7.6'), [])
        (self.root / 'usr/bin/systemctl').unlink()
        self.assertEqual(self.run_script('postInstallScript', 'configure', '0.7.6'), [])

    def test_a_refusal_is_reported_but_never_fails_the_package(self):
        self.install_observer()
        self.tool('python3', 1)
        self.assertEqual(self.run_script('postInstallScript', 'configure', '0.7.6'), self.installer('install'))
        self.assertIn('was not updated', self.errors)
        self.assertEqual(self.run_script('preRemoveScript', 'remove'), self.installer('uninstall'))
        self.assertIn('was not removed', self.errors)

    def test_removal_takes_the_observer_only_if_installed(self):
        self.assertEqual(self.run_script('preRemoveScript', 'remove'), [])
        self.install_observer()
        self.assertEqual(self.run_script('preRemoveScript', 'remove'), self.installer('uninstall'))

    def test_covered_access_is_still_erased_first(self):
        self.install_observer()
        (self.root / 'var/lib/machine-control-locked-use').mkdir(parents=True)
        self.assertEqual(self.run_script('preRemoveScript', 'remove'), [
            'python3 -I -B /usr/lib/machine-control/locked-runtime/locked-credential.py remove',
            *self.installer('uninstall')])


@unittest.skipIf(os.name == 'nt', 'Requires POSIX ownership and locks')
class InstallerTests(unittest.TestCase):
    """The packaged installer on real files; only root ownership and systemd are replaced."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='mc-observer-'))
        self.addCleanup(shutil.rmtree, self.root)
        self.package = self.root / 'package'
        self.package.mkdir()
        for name in ('activity-install.py', *FILES):
            shutil.copyfile(NATIVE / name, self.package / name)
        self.write_manifest()
        spec = importlib.util.spec_from_file_location('activity_install', self.package / 'activity-install.py')
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.installed = self.root / 'libexec/machine-control-activity'
        self.unit = self.root / 'machine-control-activity.service'
        self.calls = []
        root_os = SimpleNamespace(**{name: getattr(os, name) for name in dir(os) if not name.startswith('__')})
        root_os.geteuid = lambda: 0
        self.locks = []  # The installer's own process ends with its lock.
        root_os.open = lambda _path, *args: self.locks.append(os.open(self.root / 'lock', *args)) or self.locks[-1]
        root_os.fstat = lambda descriptor: SimpleNamespace(st_mode=os.fstat(descriptor).st_mode, st_uid=0)
        for name, value in dict(ROOT=self.installed, UNIT=self.unit, os=root_os, owned=lambda *_: None,
                                systemctl=lambda *args, **_: self.calls.append(args)).items():
            patcher = patch.object(self.module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_manifest(self):
        (self.package / 'desktop-runtime.json').write_text(json.dumps(dict(
            schema='machine-control-linux-desktop-runtime/v0',
            files=[dict(path=name, sha256=sha((self.package / name).read_bytes())) for name in FILES])))

    def install_old(self):
        old = {name: f'# earlier {name}\n'.encode() for name in FILES}
        self.installed.mkdir(parents=True)
        for name, data in old.items():
            (self.installed / name).write_bytes(data)
        self.unit.write_bytes(b'[Unit]\nDescription=earlier\n')
        (self.installed / 'receipt.json').write_text(json.dumps(dict(
            schema='machine-control-activity-installation/v1', unitSha256=sha(self.unit.read_bytes()),
            files={name: sha(data) for name, data in old.items()})))
        return self.contents()

    def contents(self):
        return {path.name: path.read_bytes() for path in (*self.installed.iterdir(), self.unit)}

    def run_installer(self, operation):
        output = io.StringIO()
        with patch.object(sys, 'argv', ['activity-install.py', operation]), contextlib.redirect_stdout(output):
            try:
                self.module.main()
            finally:
                os.close(self.locks.pop())
        return json.loads(output.getvalue())

    def test_an_earlier_payload_and_unit_are_replaced_and_restarted(self):
        self.install_old()
        self.assertIs(self.run_installer('install')['installed'], True)
        for name in FILES:
            self.assertEqual((self.installed / name).read_bytes(), (NATIVE / name).read_bytes())
        self.assertEqual(self.unit.read_bytes(), self.module.UNIT_BYTES)
        self.assertEqual([call[0] for call in self.calls], ['stop', 'daemon-reload', 'enable'])
        self.assertIs(self.run_installer('status')['installed'], True)

    def test_a_changed_installation_or_package_is_refused_untouched(self):
        self.install_old()
        (self.installed / 'activityd.py').write_bytes(b'# edited by an administrator\n')
        before = self.contents()
        with self.assertRaisesRegex(ValueError, 'activity_payload_changed'):
            self.run_installer('install')
        with self.assertRaisesRegex(ValueError, 'activity_payload_changed'):
            self.run_installer('uninstall')
        self.assertEqual((self.contents(), self.calls), (before, []))
        shutil.rmtree(self.installed)
        before = self.install_old()
        (self.package / 'activityd.py').write_bytes(b'# not the packaged file\n')
        with self.assertRaisesRegex(ValueError, 'activity_source_changed'):
            self.run_installer('install')
        self.assertEqual((self.contents(), self.calls), (before, []))

    def test_a_failed_copy_leaves_the_earlier_observer_running(self):
        before = self.install_old()
        with patch.object(self.module.shutil, 'copyfile', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.run_installer('install')
        self.assertEqual((self.contents(), self.calls), (before, []))

    def test_uninstall_removes_only_what_the_receipt_names(self):
        self.install_old()
        self.assertIs(self.run_installer('uninstall')['removed'], True)
        self.assertFalse(self.installed.exists() or self.unit.exists())
        self.assertEqual(self.calls[0], ('disable', '--now', 'machine-control-activity.service'))


if __name__ == '__main__':
    unittest.main()
