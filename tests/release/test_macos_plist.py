"""macOS desktop bundles must declare LSUIElement so macOS never marks them
as foreground apps eligible for LowMemoryPanel suspension (PROC_FLAG_PC_SUSP)."""
import importlib.util
import json
from pathlib import Path
import plistlib
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    'verify_package', ROOT / 'desktop/scripts/verify-package.py')
verify_package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify_package)


class MacOSInfoPlistTests(unittest.TestCase):
    def test_tauri_build_emits_lsuielement_and_macos_config_uses_it(self):
        config = json.loads((ROOT / 'desktop/src-tauri/tauri.macos.conf.json').read_text())
        self.assertEqual(config['bundle']['macOS']['infoPlist'], 'native/Info.plist')

        build_rs = (ROOT / 'desktop/src-tauri/build.rs').read_text()
        match = re.search(
            r'fs::write\(native\.join\("Info\.plist"\),\s*format!\("((?:[^"\\]|\\.)+)"\)\)',
            build_rs,
        )
        self.assertIsNotNone(match, 'Could not locate native/Info.plist write in build.rs')
        template = match.group(1).replace('\\"', '"').replace('{revision}', 'a' * 40)
        info = plistlib.loads(template.encode('utf-8'))
        self.assertIs(info.get('LSUIElement'), True)
        self.assertEqual(info.get('MCSourceRevision'), 'a' * 40)
        self.assertEqual(info.get('MCNativeSudoVersion'), 1)
        self.assertEqual(info.get('MCClientProtocol'), 1)
        self.assertEqual(info.get('MCResidentPolicyProtocol'), 2)

    def test_legacy_resident_plist_also_declares_lsuielement(self):
        info = plistlib.loads(
            (ROOT / 'platforms/macos/resident/app/Info.plist').read_bytes())
        self.assertIs(info.get('LSUIElement'), True)

    def test_verify_package_requires_lsuielement_from_0_7_7(self):
        base = {
            'CFBundleIdentifier': 'org.machine-control.app',
            'MCSourceRevision': 'a' * 40,
            'MCClientProtocol': 1,
            'MCNativeSudoVersion': 1,
        }
        # Historical 0.7.6 release predates the LSUIElement fix.
        verify_package.check_info_plist(
            {**base, 'CFBundleShortVersionString': '0.7.6'},
            {'version': '0.7.6', 'sourceRevision': 'a' * 40},
        )
        # 0.7.7+ must reject missing or false LSUIElement.
        with self.assertRaisesRegex(SystemExit, 'LSUIElement'):
            verify_package.check_info_plist(
                {**base, 'CFBundleShortVersionString': '0.7.7'},
                {'version': '0.7.7', 'sourceRevision': 'a' * 40},
            )
        with self.assertRaisesRegex(SystemExit, 'LSUIElement'):
            verify_package.check_info_plist(
                {**base, 'CFBundleShortVersionString': '0.7.7', 'LSUIElement': False},
                {'version': '0.7.7', 'sourceRevision': 'a' * 40},
            )
        verify_package.check_info_plist(
            {**base, 'CFBundleShortVersionString': '0.7.7', 'LSUIElement': True},
            {'version': '0.7.7', 'sourceRevision': 'a' * 40},
        )


if __name__ == '__main__':
    unittest.main()
