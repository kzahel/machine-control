"""UTF-8 text survives every platform's control path in both directions."""
import asyncio
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "client"))
import machine_control  # noqa: E402

TEXT = "\u00e9 \u4e16\u754c \U0001f44b"
# Records the request exactly as it arrived and replies in raw UTF-8.
ADAPTER = """import json, sys
argument = sys.argv[-1] if len(sys.argv) > 2 else sys.stdin.buffer.read().decode("ascii")
request = json.loads(argument)
sys.stderr.buffer.write(b"\\x82 diagnostic\\n")
sys.stdout.buffer.write(json.dumps({
    "schema": "machine-control/v0", "requestId": "fixture", "operation": request["operation"],
    "accepted": True, "actualRoute": "fixture", "generation": "fixture", "hostInterference": "none",
    "uncertainty": "none", "elapsedMs": 1,
    "data": {"ascii": argument.isascii(), "text": request["text"]},
}, ensure_ascii=False).encode("utf-8"))
"""


def load(name, path):
    specification = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


class CommonClientTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.adapter = self.directory / "adapter.py"
        self.adapter.write_text(ADAPTER, encoding="utf-8")

    def target(self, platform):
        return {"platform": platform, "profile": "fixture", "launcher": "python",
                "command": [str(self.adapter)], "interface": "machine-control-v0"}

    def test_desktop_text_round_trips_for_every_desktop_platform(self):
        for platform in ("windows", "macos", "linux", "chromeos"):
            with self.subTest(platform=platform):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = machine_control.handle_desktop(
                        "fixture", self.target(platform), ["input", "text", TEXT])
                self.assertEqual(code, 0)
                self.assertTrue(output.getvalue().isascii())
                self.assertEqual(json.loads(output.getvalue())["data"], {"ascii": True, "text": TEXT})

    def test_standard_input_route_round_trips(self):
        request = json.dumps({"operation": "input.text", "text": TEXT})
        _, value, _ = machine_control.run_adapter(self.target("ios"), ["control"], input_text=request)
        self.assertEqual(value["data"], {"ascii": True, "text": TEXT})

    def test_adapter_streams_are_utf8_and_never_locale_dependent(self):
        request = json.dumps({"operation": "type", "text": TEXT})
        with mock.patch.object(machine_control.subprocess, "run", wraps=subprocess.run) as run:
            completed, value, _ = machine_control.run_adapter(self.target("windows"), ["control", request])
        self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
        self.assertEqual(value["data"]["text"], TEXT)
        # A diagnostic in another encoding stays visible and does not fail the call.
        self.assertIn("\\x82 diagnostic", completed.stderr)
        bounded, value, _ = machine_control.run_adapter(
            {**self.target("windows"), "_adapterTimeout": 30}, ["control", request])
        self.assertEqual((bounded.returncode, value["data"]["text"]), (0, TEXT))

    def test_reply_that_is_not_utf8_is_refused(self):
        self.adapter.write_text(
            "import sys\nsys.stdout.buffer.write(b'{\"title\":\"\\x82\"}')\n", encoding="utf-8")
        _, value, _ = machine_control.run_adapter(self.target("windows"), ["control", "{}"])
        self.assertIsNone(value)


class WindowsHostTests(unittest.TestCase):
    def test_local_client_streams_are_utf8(self):
        winhost = load("winhost_utf8", "platforms/windows/host/winhost.py")
        completed = subprocess.CompletedProcess([], 0, json.dumps(
            {"schema": "machine-control/v0", "data": {"text": TEXT}}, ensure_ascii=False), "")
        with mock.patch.object(winhost, "installation", return_value=Path("fixture")), \
                mock.patch.object(winhost, "session_id", return_value=1), \
                mock.patch.object(winhost.subprocess, "run", return_value=completed) as run:
            value = winhost.call({"operation": "type", "text": TEXT})
        self.assertEqual(value["data"]["text"], TEXT)
        self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
        self.assertTrue(run.call_args.kwargs["input"].isascii())
        self.assertEqual(json.loads(run.call_args.kwargs["input"])["text"], TEXT)

    def test_artifact_path_is_utf8(self):
        winhost = load("winhost_utf8", "platforms/windows/host/winhost.py")

        def fetch(_):
            print(TEXT)
            return 0

        outgoing = io.TextIOWrapper(io.BytesIO(), encoding="latin-1")
        with mock.patch.object(winhost, "require_claim"), \
                mock.patch.object(winhost, "artifact_fetch", side_effect=fetch), \
                mock.patch.object(sys, "stdout", outgoing), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(winhost.main(["artifact", "0" * 32]), 0)
            outgoing.flush()
        self.assertEqual(outgoing.buffer.getvalue().decode("utf-8").strip(), TEXT)


@unittest.skipUnless(os.name == "posix", "Unix resident sockets")
class UnixResidentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "control.sock"
        self.server = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.server.close)
        self.server.bind(str(self.path))
        self.path.chmod(0o600)
        self.server.listen(1)
        self.server.settimeout(20)
        self.received = []

    def serve(self):
        """Answer one request in raw UTF-8, as the residents do."""
        def run():
            connection, _ = self.server.accept()
            with connection, connection.makefile("rwb") as stream:
                self.received.append(stream.readline())
                stream.write(json.dumps({"schema": "machine-control/v0", "accepted": True,
                                         "data": {"text": TEXT}}, ensure_ascii=False).encode() + b"\n")
                stream.flush()
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 5)

    def test_macos_and_linux_host_adapters(self):
        request = json.dumps({"operation": "type", "text": TEXT}, ensure_ascii=False)
        for name, path, variable in (
            ("machost_utf8", "platforms/macos/host/machost.py", "MACHINE_CONTROL_HOST_SOCKET"),
            ("linuxhost_utf8", "platforms/linux/host/linuxhost.py", "MACHINE_CONTROL_DESKTOP_SOCKET"),
        ):
            with self.subTest(adapter=name):
                adapter = load(name, path)
                self.serve()
                environment = {variable: str(self.path), "XDG_RUNTIME_DIR": str(self.path.parent)}
                with mock.patch.dict(os.environ, environment):
                    value = adapter.call(json.loads(request))
                self.assertEqual(value["data"]["text"], TEXT)
                self.assertEqual(json.loads(self.received.pop())["text"], TEXT)

    def test_linux_guest_client_ignores_the_callers_locale(self):
        linuxcontrol = load_linuxcontrol()
        raw = json.dumps({"operation": "type", "text": TEXT}, ensure_ascii=False).encode()
        for arguments in ([], [os.fsdecode(raw)]):
            with self.subTest(standard_input=not arguments):
                self.serve()
                incoming = io.TextIOWrapper(io.BytesIO(raw), encoding="latin-1")
                outgoing = io.TextIOWrapper(io.BytesIO(), encoding="latin-1")
                with mock.patch.object(sys, "argv", ["linuxcontrol", "call", "--socket", str(self.path), *arguments]), \
                        mock.patch.object(sys, "stdin", incoming), mock.patch.object(sys, "stdout", outgoing):
                    self.assertEqual(linuxcontrol.main(), 0)
                    outgoing.flush()
                self.assertEqual(json.loads(self.received.pop())["text"], TEXT)
                self.assertEqual(json.loads(outgoing.buffer.getvalue())["data"]["text"], TEXT)

    def test_linux_resident_frames_are_utf8(self):
        linuxcontrol = load_linuxcontrol()
        resident = types.SimpleNamespace(handle=lambda request: {"text": request["text"]})

        async def exchange():
            reader = asyncio.StreamReader()
            reader.feed_data(json.dumps({"text": TEXT}, ensure_ascii=False).encode() + b"\n")
            reader.feed_eof()
            writer = mock.Mock(drain=mock.AsyncMock(), wait_closed=mock.AsyncMock())
            await linuxcontrol.serve_client(reader, writer, resident)
            return b"".join(call.args[0] for call in writer.write.call_args_list)

        self.assertEqual(json.loads(asyncio.run(exchange()).decode("utf-8")), {"text": TEXT})


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX guest transports")
class GuestShellQuotingTests(unittest.TestCase):
    REQUEST = json.dumps({"operation": "type", "text": TEXT + " $HOME \\"}, ensure_ascii=False)

    def test_macos_ssh_quoting_preserves_utf8(self):
        for shell in filter(os.path.exists, ("/bin/bash", shutil.which("bash"))):
            for locale in ("C", "en_US.UTF-8"):
                with self.subTest(shell=shell, locale=locale):
                    result = subprocess.run(
                        [shell, "-c", 'source "$1"; eval "printf %s $(macvm_quote_remote_argument "$2")"',
                         "bash", str(ROOT / "platforms/macos/scripts/common.sh"), self.REQUEST],
                        env={**os.environ, "LC_ALL": locale, "MACVM_CONFIG_FILE": "/dev/null"},
                        capture_output=True, timeout=30)
                    self.assertEqual(result.stdout.decode("utf-8"), self.REQUEST, result.stderr)

    def test_linux_ssh_quoting_preserves_utf8(self):
        transport = load("linux_ssh_utf8", "platforms/linux/scripts/ssh-transport.py")
        with mock.patch.object(transport, "connection", return_value=["ssh"]), \
                mock.patch.object(transport.subprocess, "call", return_value=0) as call:
            self.assertEqual(transport.run(["exec", "client", self.REQUEST]), 0)
        self.assertEqual(shlex.split(call.call_args.args[0][-1])[-1], self.REQUEST)

    def test_linux_guest_agent_quoting_preserves_utf8(self):
        # The UTM provider sends printf %q output to a guest login shell.
        for locale in ("C", "en_US.UTF-8"):
            quoted = subprocess.run(["bash", "-c", 'printf "%q" "$1"', "bash", self.REQUEST],
                                    env={**os.environ, "LC_ALL": locale}, capture_output=True, check=True).stdout
            result = subprocess.run([b"bash", b"-c", b"printf %s " + quoted], capture_output=True, check=True)
            self.assertEqual(result.stdout.decode("utf-8"), self.REQUEST)


def load_linuxcontrol():
    """Reuse the portable loader that stubs GI and AT-SPI."""
    return load("linuxcontrol_loader", "platforms/linux/tests/test_linuxcontrol_input.py").linuxcontrol


if __name__ == "__main__":
    unittest.main()
