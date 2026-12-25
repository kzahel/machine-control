"""The resident ends cleanly on SIGTERM while its supervisor's pipes stay open."""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'desktop/native/linux'))
from wire import LIMIT, OperatorPipe, read_frame

# The real main(), operator reader, writer and shutdown(). Only the resources
# that need a GNOME session are replaced, and GLib's loop by a queue.
RESIDENT = """
import queue, signal, threading
from unittest.mock import MagicMock
from test_linux_idle_polling import load_desktop
desktop, _ = load_desktop()

class Loop:
    def __init__(self):
        self.calls = queue.SimpleQueue()
        self.loop = self
    def post(self, callback): self.calls.put(callback)
    def signal(self, number, callback): signal.signal(number, lambda *_: self.calls.put(callback))
    def quit(self): self.calls.put(None)
    def run(self):
        while (call := self.calls.get()) is not None: call()

class Resident(desktop.Desktop):
    def __init__(self, _pid, _executable, _instance, _presentation, pipe=None):
        self.operator_pipe = pipe
        self.scheduler = self.loop = Loop()
        self.operator_lock, self.client_lock = threading.Lock(), threading.Lock()
        self.safety_condition = threading.Condition()
        self.stopped, self.covered = False, None
        self.stops = self.withdrawals = 0
        self.clients, self.channels = set(), set()
        for name in ('inhibit cadence locked_use journal work policy portal browser activity socket '
                     'endpoint recovery recovery_endpoint presentation safety').split():
            setattr(self, name, MagicMock())
        self.grants = MagicMock(generation=1)
    def accept(self): pass
    def publish_operator_state(self): pass
    def run_operator(self, command, act):
        if command['method'] != 'held': act(False)
    def perform(self, command, stops, overtaken):
        if command['method'] == 'quit': self.shutdown()
        return dict(ok=True, data='x' * command.get('size', 0))

desktop.Desktop = Resident
desktop.main()
"""


@unittest.skipIf(sys.platform == 'win32', 'Requires POSIX pipes and signals')
class ExitTests(unittest.TestCase):
    def setUp(self):
        environment = {**os.environ, 'PYTHONPATH': str(ROOT / 'tests/desktop')}
        self.child = subprocess.Popen([sys.executable, '-B', '-c', RESIDENT], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, env=environment)
        self.addCleanup(self.end)
        self.send(method='hello', processId=os.getpid(), executable='/usr/bin/true')
        self.assertEqual(json.loads(self.child.stdout.readline()), {'ok': True})

    def end(self):
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait()
        for stream in (self.child.stdin, self.child.stdout, self.child.stderr):
            stream.close()

    def send(self, **command):
        self.child.stdin.write(json.dumps(command).encode() + b'\n')

    def expect_exit(self):
        started = time.monotonic()
        try:
            code = self.child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.fail('the resident did not exit')
        self.assertEqual(code, 0, self.child.stderr.read().decode()[-2000:])
        self.assertLess(time.monotonic() - started, 2)

    def test_sigterm_while_the_reader_waits_for_a_command(self):
        self.send(method='state', fresh=True)
        self.assertTrue(json.loads(self.child.stdout.readline())['ok'])
        self.child.send_signal(signal.SIGTERM)
        self.expect_exit()

    def test_sigterm_during_a_partial_command(self):
        self.child.stdin.write(b'{"method":')
        time.sleep(.1)
        self.child.send_signal(signal.SIGTERM)
        self.expect_exit()

    def test_sigterm_while_nobody_reads_the_reply(self):
        self.send(method='large', size=1 << 20)
        self.assertTrue(select.select([self.child.stdout], [], [], 5)[0])
        time.sleep(.1)
        self.child.send_signal(signal.SIGTERM)
        self.expect_exit()

    def test_sigterm_while_a_command_is_held(self):
        self.send(method='held')
        time.sleep(.1)
        self.child.send_signal(signal.SIGTERM)
        self.expect_exit()

    def test_quit_is_answered_before_the_exit(self):
        self.send(method='quit')
        self.assertTrue(json.loads(self.child.stdout.readline())['ok'])
        self.expect_exit()

    def test_a_closed_pipe_ends_the_resident(self):
        self.child.stdin.close()
        self.expect_exit()


@unittest.skipIf(sys.platform == 'win32', 'Requires POSIX pipes and signals')
class FramingTests(unittest.TestCase):
    def setUp(self):
        reader, self.sender = os.pipe()
        self.receiver, writer = os.pipe()
        self.pipe = OperatorPipe(reader, writer)
        self.descriptors = {reader, self.sender, self.receiver, writer, self.pipe.stopped, self.pipe.stopper}
        self.addCleanup(lambda: [os.close(descriptor) for descriptor in self.descriptors])

    def feed(self, data, close=False):
        def write():
            rest = memoryview(data)
            while rest:
                rest = rest[os.write(self.sender, rest):]
            if close:
                self.descriptors.discard(self.sender)
                os.close(self.sender)
        thread = threading.Thread(target=write, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)

    def line(self, size):
        frame = b'{"text":"' + b'x' * (size - 12) + b'"}\n'
        self.assertEqual(len(frame), size)
        return frame

    def test_frames_that_share_or_span_reads(self):
        self.feed(b'{"a":1}\n{"a":2}\n{"a"', close=False)
        self.assertEqual([read_frame(self.pipe), read_frame(self.pipe)], [{'a': 1}, {'a': 2}])
        self.feed(b':3}\n', close=True)
        self.assertEqual(read_frame(self.pipe), {'a': 3})
        self.assertIsNone(read_frame(self.pipe))

    def test_the_limit_includes_the_newline(self):
        self.feed(self.line(LIMIT) + b'{"next":true}\n')
        self.assertEqual(len(read_frame(self.pipe)['text']), LIMIT - 12)
        self.assertEqual(read_frame(self.pipe), {'next': True})
        self.feed(self.line(LIMIT + 1))
        with self.assertRaisesRegex(ValueError, 'frame_too_large'):
            read_frame(self.pipe)

    def test_an_endless_line_is_refused(self):
        self.feed(b'x' * (LIMIT + 1))
        with self.assertRaisesRegex(ValueError, 'frame_too_large'):
            read_frame(self.pipe)

    def test_a_truncated_last_frame_never_runs(self):
        self.feed(b'{"method":"quit"}', close=True)
        self.assertIsNone(read_frame(self.pipe))

    def test_stop_ends_a_blocked_read(self):
        frames = []
        thread = threading.Thread(target=lambda: frames.append(read_frame(self.pipe)), daemon=True)
        thread.start()
        time.sleep(.05)
        self.assertEqual(frames, [])
        self.pipe.stop()
        thread.join(1)
        self.assertEqual(frames, [None])

    def test_a_long_reply_arrives_whole(self):
        frame = self.line(300000)
        thread = threading.Thread(target=self.pipe.write, args=(frame,), daemon=True)
        thread.start()
        received = b''
        while len(received) < len(frame):
            received += os.read(self.receiver, 65536)
        self.assertEqual(received, frame)


if __name__ == '__main__':
    unittest.main()
