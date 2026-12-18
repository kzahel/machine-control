import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[2] / 'release/windows-package.py'
spec = importlib.util.spec_from_file_location('windows_package', MODULE_PATH)
package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(package)


class WindowsPackageTests(unittest.TestCase):
    def test_windows_repository_inspection_uses_wsl_git(self):
        with patch.object(package.sys, 'platform', 'win32'), \
                patch.object(package.subprocess, 'check_output',
                             side_effect=['/mnt/c/example/repo\n', b' M file\n']) as execute:
            self.assertTrue(package.source_dirty(git_via_wsl=True))
            self.assertEqual(execute.call_args_list[0].args[0][:4],
                             ['wsl.exe', '--exec', 'wslpath', '-u'])
            self.assertEqual(execute.call_args_list[1].args[0],
                             ['wsl.exe', '--exec', 'git', '-C', '/mnt/c/example/repo',
                              'status', '--porcelain'])

    def test_default_build_does_not_require_wsl_in_ci(self):
        with patch.object(package.subprocess, 'check_output', return_value=b'') as execute:
            self.assertFalse(package.source_dirty())
            self.assertEqual(execute.call_args.args[0], ['git', 'status', '--porcelain'])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        provider = self.root / 'providers/cua/cua-driver.exe'
        provider.parent.mkdir(parents=True)
        provider.write_bytes(b'pinned-provider')
        (self.root / 'build.json').write_text(json.dumps({
            'schema': 'machine-control-windows-build/v0', 'profile': 'workstation',
            'protocol': 'machine-control/v0', 'runtime': 'win-arm64',
            'providerDigest': package.digest(provider)}))

    def test_successful_publish_without_native_companions_is_refused(self):
        with patch.object(package.subprocess, 'run'), patch.object(package, 'fetch_provider') as fetch:
            with self.assertRaisesRegex(ValueError, 'native WPF companions'):
                package.build(self.root / 'incomplete', 'win-x64', 'a' * 40, desktop_companion=True)
            fetch.assert_not_called()

    def test_build_defaults_dotnet_diagnostics_and_preserves_explicit_values(self):
        source = self.root / 'source'
        project = source / 'src/MachineControl.Windows'
        dependency = self.root / 'packages/example'
        dependency.mkdir(parents=True)
        (dependency / 'LICENSE').write_text('Example license')
        (project / 'obj').mkdir(parents=True)
        (source / 'LICENSE').write_text('Source license')
        (project / 'obj/project.assets.json').write_text(json.dumps({
            'libraries': {'example/1.0': {'type': 'package', 'path': 'example'}},
            'packageFolders': {str(dependency.parent): {}},
            'project': {'frameworks': {}},
        }))

        def simulate_build(command, **kwargs):
            if command[:2] == ['dotnet', 'publish']:
                output = Path(command[command.index('-o') + 1])
                for name in ('PenImc_cor3.dll', 'PresentationNative_cor3.dll',
                             'vcruntime140_cor3.dll', 'wpfgfx_cor3.dll'):
                    (output / name).touch()
            else:
                staging = Path(command[command.index('--output') + 1])
                (staging / 'win-arm64').mkdir(parents=True)

        diagnostic_key = 'DOTNET_EnableDiagnostics'
        for index, override in enumerate((None, '1', '')):
            with self.subTest(override=override):
                environment = {} if override is None else {diagnostic_key: override}
                with patch.dict(os.environ, environment, clear=True), \
                        patch.object(package, 'ROOT', source), \
                        patch.object(package, 'fetch_provider'), \
                        patch.object(package, 'source_dirty', return_value=False), \
                        patch.object(package.subprocess, 'run', side_effect=simulate_build) as run, \
                        patch.object(package.subprocess, 'check_output', return_value='8.0.0\n') as version:
                    package.build(self.root / f'payload-{index}', 'win-arm64', 'a' * 40,
                                  provider_digest='b' * 64, desktop_companion=True)
                    expected = '0' if not override else override
                    publish = run.call_args_list[0]
                    self.assertEqual(publish.args[0][:2], ['dotnet', 'publish'])
                    self.assertEqual(version.call_args.args[0], ['dotnet', '--version'])
                    for invocation in (publish, version.call_args):
                        values = [value for key, value in invocation.kwargs['env'].items()
                                  if os.path.normcase(key) == os.path.normcase(diagnostic_key)]
                        self.assertEqual(values, [expected])

    def test_package_identity_changes_with_payload_and_is_repeatable(self):
        first = package.finalize(self.root)
        self.assertEqual(first, package.finalize(self.root))
        (self.root / 'runtime.exe').write_bytes(b'changed')
        self.assertNotEqual(first['packageId'], package.finalize(self.root)['packageId'])

    def test_rejects_changed_provider(self):
        (self.root / 'providers/cua/cua-driver.exe').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'Provider bytes'):
            package.finalize(self.root)

    def test_nested_manifests_are_hashed(self):
        nested = self.root / 'providers/package.json'
        nested.write_text('{}')
        self.assertIn('providers/package.json', package.finalize(self.root)['files'])

    def test_rejects_symlink(self):
        try:
            (self.root / 'linked').symlink_to(self.root / 'build.json')
        except OSError:
            self.skipTest('Symlinks unavailable')
        with self.assertRaisesRegex(ValueError, 'symbolic links'):
            package.finalize(self.root)


if __name__ == '__main__':
    unittest.main()
