"""Regression coverage for the repository's validation entry point."""

from contextlib import redirect_stderr
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
loader = importlib.machinery.SourceFileLoader("repository_check", str(ROOT / "bin/check"))
spec = importlib.util.spec_from_loader(loader.name, loader)
check = importlib.util.module_from_spec(spec)
loader.exec_module(check)


class CheckoutHygieneTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        root_patch = patch.object(check, "ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def symlink(self, name, target, *, directory=False):
        try:
            (self.root / name).symlink_to(target, target_is_directory=directory)
        except (NotImplementedError, OSError):
            self.skipTest("Symlinks unavailable")

    def test_clean_checkout_with_files_directories_and_symlinks_passes(self):
        (self.root / "directory").mkdir()
        (self.root / "directory" / "file").touch()
        self.symlink("link", self.root / "directory" / "file")
        check.validate_no_fifos()

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFOs are unavailable")
    def test_portable_checks_report_sorted_checkout_relative_fifo_paths(self):
        relative_fifo_dir = Path(".artifacts/native-tmp")
        (self.root / relative_fifo_dir).mkdir(parents=True)
        for name in ("z-pipe", "a-pipe"):
            os.mkfifo(self.root / relative_fifo_dir / name)

        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as failure:
            check.portable_checks()
        self.assertEqual(failure.exception.code, 1)
        message, *paths = stderr.getvalue().splitlines()
        self.assertIn("BSD grep -r", message)
        self.assertEqual(
            [path.strip() for path in paths],
            [str(relative_fifo_dir / name) for name in ("a-pipe", "z-pipe")],
        )

    def test_scan_skips_dependency_and_git_directories_and_symlink_loops(self):
        directory = self.root / "directory"
        directory.mkdir()
        (self.root / ".git").mkdir()
        (directory / "node_modules").mkdir()
        self.symlink("directory/loop", self.root, directory=True)
        with patch.object(check.os, "scandir", wraps=os.scandir) as scan:
            check.validate_no_fifos()
        self.assertEqual([Path(call.args[0]) for call in scan.call_args_list],
                         [self.root, directory])


    def test_scan_warns_and_continues_on_unreadable_directory(self):
        unreadable = self.root / "locked"
        unreadable.mkdir()
        real_scandir = os.scandir

        def guarded_scandir(path):
            if Path(path) == unreadable:
                raise PermissionError(13, "Permission denied", str(path))
            return real_scandir(path)

        stderr = io.StringIO()
        with redirect_stderr(stderr), patch.object(check.os, "scandir", side_effect=guarded_scandir):
            check.validate_no_fifos()
        self.assertIn("warning: skipped unreadable paths during FIFO scan:", stderr.getvalue())
        self.assertIn("locked", stderr.getvalue())


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash") and shutil.which("python3"),
    "POSIX Bash and python3 are required",
)
class PublishWindowsTests(unittest.TestCase):
    def test_rejects_checkout_local_tmpdir_before_dotnet(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repo = root / "checkout"
            scripts = repo / "scripts"
            scripts.mkdir(parents=True)
            script = Path(shutil.copyfile(ROOT / "scripts/publish-windows.sh",
                                         scripts / "publish-windows.sh"))
            fake_dotnet = root / "dotnet"
            fake_dotnet.write_text("#!/bin/sh\necho 'dotnet invoked' >&2\nexit 23\n")
            fake_dotnet.chmod(0o755)
            artifacts = repo / ".artifacts"
            artifacts.mkdir()
            alias = root / "artifacts-link"
            alias.symlink_to(artifacts, target_is_directory=True)

            for tmpdir in (repo, Path(".artifacts/native-tmp"), alias / "native-tmp"):
                with self.subTest(tmpdir=tmpdir):
                    result = subprocess.run(
                        ["bash", str(script)],
                        cwd=repo,
                        env={**os.environ, "TMPDIR": str(tmpdir),
                             "PATH": os.pathsep.join((str(root), os.environ["PATH"]))},
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertNotIn("dotnet invoked", result.stderr)
                    self.assertIn("TMPDIR resolves inside the checkout", result.stderr)


@unittest.skipUnless(shutil.which("bash"), "Bash is unavailable")
class ShellSyntaxTests(unittest.TestCase):
    def test_invalid_later_script_is_rejected_without_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "executed"
            first = root / "first.sh"
            first.write_text(f"#!/usr/bin/env bash\ntouch '{marker}'\n")
            second = root / "second.sh"
            second.write_text("#!/usr/bin/env bash\nif then\n")
            with patch.object(check, "tracked_files", return_value=[first, second]):
                with self.assertRaises(SystemExit) as failure:
                    check.validate_shell()
            self.assertNotEqual(failure.exception.code, 0)
            self.assertFalse(marker.exists())

    def test_valid_scripts_include_extensionless_bash(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = [root / "first.sh", root / "second"]
            for script in scripts:
                script.write_text("#!/usr/bin/env bash\ntrue\n")
            with patch.object(check, "tracked_files", return_value=scripts):
                check.validate_shell()


if __name__ == "__main__":
    unittest.main()
