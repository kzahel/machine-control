"""UTF-8 text through the Windows guest transport, without any real VM.

The PowerShell cases run the exact generated scripts when pwsh is installed,
from a single-byte console encoding like the one an SSH session starts with.
"""
import base64
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
TEXT = "\u00e9 \u4e16\u754c \U0001f44b"
PWSH = shutil.which("pwsh")
# The provider receives the SSH arguments; it records them and its stdin, then
# replies with fixed bytes or runs the command as the guest's shell would.
PROVIDER = """#!/usr/bin/env python3
import os, subprocess, sys
assert sys.argv[1] == "ssh-exec"
with open(os.environ["TEST_COMMAND"], "w", encoding="utf-8") as stream:
    stream.write(sys.argv[-1])
if os.environ.get("TEST_PWSH"):
    latin1 = "[Console]::OutputEncoding=[Text.Encoding]::GetEncoding(28591);" \\
        "$OutputEncoding=[Text.Encoding]::ASCII;"
    raise SystemExit(subprocess.run([os.environ["TEST_PWSH"], "-NoLogo", "-NoProfile",
                                     "-c", latin1 + sys.argv[-1]]).returncode)
if os.environ.get("TEST_STDIN"):
    with open(os.environ["TEST_STDIN"], "wb") as stream:
        stream.write(sys.stdin.buffer.read())
with open(os.environ["TEST_REPLY"], "rb") as stream:
    sys.stdout.buffer.write(stream.read())
"""


@unittest.skipUnless(os.name == "posix", "POSIX controller scripts")
class Utf8TransportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.executable("providers/utm-macos/provider.sh", PROVIDER)
        self.command = self.root / "command"
        self.reply = self.root / "reply"
        self.reply.write_bytes(b"")
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("WINVM_", "MACHINE_CONTROL_"))}
        self.env.update({
            "WINVM_REPO_DIR": str(self.root), "WINVM_CONFIG_FILE": "/dev/null",
            "WINVM_TARGET_FILE": str(self.root / "absent"), "WINVM_PROVIDER": "utm-macos",
            "TEST_COMMAND": str(self.command), "TEST_REPLY": str(self.reply),
            "PYTHON": sys.executable, "ProgramData": str(self.root / "ProgramData"),
        })

    def executable(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o700)
        return path

    def bash(self, *arguments, **environment):
        return subprocess.run(["bash", *arguments], env={**self.env, **environment},
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=60)

    def control(self, request, **environment):
        return self.bash(str(ROOT / "scripts/control.sh"), request, **environment)

    def guest_script(self):
        encoded = re.search(r"FromBase64String\('([^']+)'\)", self.command.read_text())[1]
        return base64.b64decode(encoded).decode("utf-16-le")

    def guest_request(self):
        encoded = re.search(r"FromBase64String\('([^']+)'\)\)\n\$json", self.guest_script())[1]
        return base64.b64decode(encoded)

    def test_raw_utf8_request_is_ascii_json_in_every_controller_locale(self):
        request = json.dumps({"operation": "type", "text": TEXT, "value": 9007199254740993},
                             ensure_ascii=False)
        for locale in ("C", "en_US.UTF-8", "en_US.ISO8859-1"):
            with self.subTest(locale=locale):
                result = self.control(request, LC_ALL=locale)
                self.assertEqual(result.returncode, 0, result.stderr)
                sent = self.guest_request()
                self.assertTrue(sent.isascii(), sent)
                self.assertIn(b"\\ud83d\\udc4b", sent)
                self.assertEqual(json.loads(sent), json.loads(request))

    def test_escaped_request_is_unchanged(self):
        request = json.dumps({"operation": "type", "text": TEXT + ' "\\ \n'})
        self.assertEqual(self.control(request).returncode, 0)
        self.assertEqual(self.guest_request().decode("ascii"), request)

    def test_invalid_utf8_is_refused_before_transport(self):
        result = self.control(b'{"operation":"type","text":"\x82"}')
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.command.exists())

    def test_reply_bytes_are_unchanged(self):
        reply = json.dumps({"title": TEXT}, ensure_ascii=False).encode() + b"\n"
        self.reply.write_bytes(reply)
        for locale in ("C", "en_US.UTF-8"):
            result = self.control('{"operation":"status"}', LC_ALL=locale)
            self.assertEqual(result.stdout, reply)

    def test_every_encoded_guest_script_starts_with_the_utf8_contract(self):
        script = 'source "$1"; winvm_powershell "$2"; winvm_powershell_bounded 20 "$2"; ' \
                 'printf %s "$2" | winvm_encode_powershell'
        result = self.bash("-c", script, "bash", str(ROOT / "scripts/common.sh"), "'" + TEXT + "'")
        self.assertEqual(result.returncode, 0, result.stderr)
        for sent in (self.guest_script(), base64.b64decode(result.stdout).decode("utf-16-le")):
            self.assertTrue(sent.startswith("$OutputEncoding = New-Object System.Text.UTF8Encoding $false\n"))
            self.assertIn("[Console]::OutputEncoding = $OutputEncoding", sent)
            self.assertTrue(sent.endswith("'" + TEXT + "'"))

    def test_credential_check_sends_the_secret_as_base64(self):
        secret = self.root / "secret"
        secret.write_bytes((TEXT + "\n").encode())
        secret.chmod(0o600)
        received = self.root / "stdin"
        self.reply.write_bytes(b"valid\r\n")
        result = self.bash(str(ROOT / "scripts/credential.sh"), "verify",
                           WINVM_LOGIN_SECRET_FILE=str(secret), TEST_STDIN=str(received))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(base64.b64decode(received.read_bytes(), validate=True), TEXT.encode())

    def test_relay_reads_winapp_output_as_utf8(self):
        relay = (ROOT / "guests/windows/ui/ui-relay.ps1").read_text(encoding="utf-8")
        for stream in ("Output", "Error"):
            self.assertIn(f"$startInfo.Standard{stream}Encoding = [System.Text.Encoding]::UTF8", relay)

    @unittest.skipUnless(PWSH, "pwsh is unavailable")
    def test_powershell_round_trip_with_a_native_client(self):
        received = self.root / "received"
        reply = json.dumps({"title": TEXT}, ensure_ascii=False)
        self.executable("ProgramData/MachineControl/runtime/machine-control-windows.exe",
                        f"#!{sys.executable}\nimport sys\n"
                        f"open({str(received)!r}, 'wb').write(sys.stdin.buffer.read())\n"
                        f"sys.stdout.buffer.write({reply!r}.encode('utf-8') + b'\\n')\n")
        result = self.control(json.dumps({"operation": "type", "text": TEXT}, ensure_ascii=False),
                              TEST_PWSH=PWSH)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(received.read_bytes())["text"], TEXT)
        self.assertEqual(result.stdout.decode("utf-8").strip(), reply)

    @unittest.skipUnless(PWSH, "pwsh is unavailable")
    def test_powershell_text_and_pipes_are_utf8(self):
        # cat stands in for any native program that a guest script pipes to.
        result = self.bash("-c", 'source "$1"; winvm_powershell "$2"', "bash",
                           str(ROOT / "scripts/common.sh"), f"'{TEXT}'; '{TEXT}' | & /bin/cat",
                           TEST_PWSH=PWSH)
        self.assertEqual(result.stdout.decode("utf-8").splitlines(), [TEXT, TEXT], result.stderr)

    @unittest.skipUnless(PWSH, "pwsh is unavailable")
    def test_ui_client_replies_in_ascii_json(self):
        # .NET maps a rooted pipe name to a Unix socket at that path.
        path = str(self.root / "pipe")
        received = []
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(path)
            server.listen(1)
            server.settimeout(45)

            def serve():
                connection, _ = server.accept()
                with connection, connection.makefile("rwb") as stream:
                    received.append(stream.readline())
                    stream.write(json.dumps({"ok": True, "stdout": TEXT}, ensure_ascii=False).encode() + b"\n")
                    stream.flush()

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            request = json.dumps({"op": "winapp", "arguments": [TEXT]}, ensure_ascii=False).encode()
            result = subprocess.run(
                [PWSH, "-NoLogo", "-NoProfile", "-File", str(ROOT / "guests/windows/ui/ui-client.ps1"),
                 "-RequestBase64", base64.b64encode(request).decode(), "-PipeName", path],
                env=self.env, capture_output=True, timeout=60)
            worker.join(5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.isascii(), result.stdout)
        self.assertEqual(json.loads(result.stdout), {"ok": True, "stdout": TEXT})
        self.assertEqual(received[0].rstrip(), request)


if __name__ == "__main__":
    unittest.main()
