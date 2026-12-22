"""Host doctor projects surface modes and the common status fields."""
import contextlib
import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    'doctor_machost', Path(__file__).resolve().parents[2] / 'platforms/macos/host/machost.py')
machost = importlib.util.module_from_spec(spec)
spec.loader.exec_module(machost)


def doctor(data):
    output = io.StringIO()
    with patch.object(machost, 'call', return_value={'accepted': True, 'data': data}), \
            contextlib.redirect_stdout(output):
        machost.doctor()
    return json.loads(output.getvalue())


def surfaces(desktop='off', browser='off', expired=False):
    return {'admission': {'surfaces': {
        'desktop': {'mode': desktop, 'expired': expired}, 'browser': {'mode': browser, 'expired': False}}}}


class SurfaceCheckTests(unittest.TestCase):
    def check(self, value):
        return next(check for check in value['checks'] if check['id'] == 'grant')

    def test_surface_modes_replace_the_per_request_grant_check(self):
        base = {'desktopState': 'unlocked', 'deployment': {'policy': {
            'preset': 'workstation', 'grantMode': 'surface_modes', 'protectedAdministration': False}}}
        off = self.check(doctor({**base, **surfaces()}))
        self.assertEqual(off['status'], 'warn')
        self.assertNotIn('standing', off['summary'])
        enabled = self.check(doctor({**base, **surfaces('automatic', 'ask')}))
        self.assertEqual(enabled['status'], 'pass')
        self.assertEqual(enabled['summary'], 'Surface access: Desktop automatic, Browser ask')
        expired = self.check(doctor({**base, **surfaces('ask', expired=True)}))
        self.assertEqual(expired['status'], 'warn')
        self.assertEqual(self.check(doctor(base))['status'], 'warn')

    def test_locked_desktop_and_common_phase_are_projected(self):
        value = doctor({'desktopState': 'locked', **surfaces('automatic'),
                        'lockedUse': {'supported': True, 'enabled': True, 'phase': 'relocking'}})
        self.assertEqual(value['states']['desktop'], 'locked')
        self.assertEqual(value['extensions']['lockedUse']['phase'], 'relocking')

    def test_locked_console_reports_routes_usable_now(self):
        prepared = doctor({'desktopState': 'locked', **surfaces('automatic', 'automatic'),
                           'lockedUse': {'supported': True, 'enabled': True, 'phase': 'ready'},
                           'browserWhileLocked': {'enabled': True, 'active': True}})
        self.assertEqual(prepared['extensions']['lockedConsole'],
                         {'browser': 'available', 'desktop': 'prepared_console', 'access': 'on'})
        off = doctor({'desktopState': 'locked', **surfaces(),
                      'lockedUse': {'supported': True, 'enabled': True, 'phase': 'ready'},
                      'browserWhileLocked': {'enabled': True, 'active': False}})
        self.assertEqual(off['extensions']['lockedConsole'],
                         {'browser': 'unavailable', 'desktop': 'unavailable', 'access': 'off'})
        unlocked = doctor({'desktopState': 'unlocked', **surfaces('automatic')})
        self.assertNotIn('lockedConsole', unlocked['extensions'])


class SuspendedResidentTests(unittest.TestCase):
    def test_doctor_reports_macos_suspended_resident(self):
        output = io.StringIO()
        with patch.object(machost, 'call', side_effect=machost.ResidentSuspendedError(53597)), \
                contextlib.redirect_stdout(output):
            code = machost.doctor()
        self.assertEqual(code, 1)
        value = json.loads(output.getvalue())
        self.assertFalse(value['ready'])
        self.assertEqual(value['states']['resident'], 'unavailable')
        self.assertTrue(value['extensions']['residentSuspended'])
        resident = next(check for check in value['checks'] if check['id'] == 'resident')
        self.assertEqual(resident['status'], 'fail')
        self.assertIn('PROC_FLAG_PA_SUSP', resident['summary'])

    def test_control_stderr_reports_suspended_pid(self):
        err = io.StringIO()
        with patch.object(machost, 'call', side_effect=machost.ResidentSuspendedError(53597)), \
                contextlib.redirect_stderr(err):
            code = machost.control('{"operation":"status"}')
        self.assertEqual(code, 1)
        self.assertIn('pid 53597', err.getvalue())
        self.assertIn('PROC_FLAG_PA_SUSP', err.getvalue())

    def test_call_fails_fast_when_peer_is_pa_susp(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'control.sock')
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(4)
            try:
                with patch.object(machost, 'socket_path', return_value=path), \
                        patch.object(machost, 'peer_pid', return_value=53597), \
                        patch.object(machost, 'process_flags', return_value=0x1405410):
                    with self.assertRaises(machost.ResidentSuspendedError) as ctx:
                        machost.call({'operation': 'status'})
                self.assertEqual(ctx.exception.pid, 53597)
            finally:
                server.close()

    def test_call_succeeds_when_peer_is_not_suspended(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'control.sock')
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(4)

            def respond():
                conn, _ = server.accept()
                try:
                    conn.recv(4096)
                    conn.sendall(b'{"accepted":true,"data":{}}\n')
                finally:
                    conn.close()

            worker = threading.Thread(target=respond)
            worker.start()
            try:
                with patch.object(machost, 'socket_path', return_value=path), \
                        patch.object(machost, 'peer_pid', return_value=os.getpid()), \
                        patch.object(machost, 'process_flags', return_value=0x1404010):
                    reply = machost.call({'operation': 'status'})
                self.assertTrue(reply['accepted'])
            finally:
                worker.join(timeout=5)
                server.close()

    def call_with_shutdown(self, shutdown):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'control.sock')
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(4)

            def respond():
                conn, _ = server.accept()
                with conn:
                    conn.recv(4096)
                    conn.sendall(b'{"accepted":true,"data":{}}\n')

            worker = threading.Thread(target=respond)
            worker.start()
            try:
                with patch.object(machost, 'socket_path', return_value=path), \
                        patch.object(machost, 'check_peer_suspended'), \
                        patch.object(socket.socket, 'shutdown',
                                     lambda client, how: shutdown(worker, client, how)):
                    return machost.call({'operation': 'status'})
            finally:
                worker.join(timeout=5)
                server.close()

    def test_call_keeps_reply_when_peer_closes_before_half_close(self):
        real_shutdown = socket.socket.shutdown
        half_closes = []

        def shutdown(worker, client, how):
            # Hold the half-close until the peer has replied and closed.
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            half_closes.append(how)
            real_shutdown(client, how)

        self.assertTrue(self.call_with_shutdown(shutdown)['accepted'])
        self.assertEqual(half_closes, [socket.SHUT_WR])

    def test_call_propagates_other_half_close_errors(self):
        def shutdown(worker, client, how):
            raise OSError(errno.EIO, os.strerror(errno.EIO))

        with self.assertRaises(OSError) as ctx:
            self.call_with_shutdown(shutdown)
        self.assertEqual(ctx.exception.errno, errno.EIO)

    @unittest.skipUnless(sys.platform == 'darwin', 'macOS-only socket peer inspection')
    def test_peer_pid_and_process_flags_work_on_unaccepted_darwin_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'control.sock')
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(4)
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                client.connect(path)
                pid = machost.peer_pid(client)
                self.assertEqual(pid, os.getpid())
                flags = machost.process_flags(pid)
                self.assertIsNotNone(flags)
                self.assertEqual(flags & machost.PROC_FLAG_PA_SUSP, 0)
            finally:
                client.close()
                server.close()


if __name__ == '__main__':
    unittest.main()
