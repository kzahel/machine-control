"""Idle residents sleep, wake at once, and never admit on an idle observation.

`Desktop` runs here with the real admission policy, channel and pacing on a
virtual clock. Only GLib, D-Bus and the child processes are replaced.
"""
import asyncio
import heapq
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import queue
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
NATIVE = ROOT / 'desktop/native/linux'
sys.path[:0] = [str(NATIVE), str(ROOT / 'platforms/linux/guests/ubuntu/ui')]
import access  # noqa: F401  Pure modules are shared with the other tests.
import activity
import activityd
import browser
import cadence
import channel
import covered_session  # noqa: F401
import notification_state
import policy
import session
import work
import test_linux_policy

LOGIN = ('fixture', 7, ':1.2')
POSIX = unittest.skipIf(sys.platform == 'win32', 'Requires POSIX sockets, pipes and processes')


def wait_for(condition, seconds=3):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError('timed out')
        time.sleep(.005)


def gi_modules():
    class GLibError(Exception):
        pass
    repository = ModuleType('gi.repository')
    for name in ('Gdk', 'GdkPixbuf', 'Gio', 'Gst', 'GstApp', 'GstVideo', 'Atspi'):
        setattr(repository, name, Mock(name=name))
    repository.GLib = Mock(name='GLib', Error=GLibError)
    gi = ModuleType('gi')
    gi.require_version = lambda *_: None
    gi.repository = repository
    return {'gi': gi, 'gi.repository': repository, 'linuxui': Mock(name='linuxui')}


def load_desktop():
    with patch.dict(sys.modules, gi_modules()), patch.dict(os.environ):
        import desktop
        import locked_use
    return desktop, locked_use


class Scheduler:
    """The coordinator's contract on a virtual clock."""
    def __init__(self):
        self.now = 1000.0
        self.entries = []
        self.live = {}
        self.sequence = itertools.count(1)
        self.lock = threading.Lock()
        self.ran = 0
        self.loop = SimpleNamespace(quit=lambda: None)

    def add(self, delay, callback, period):
        with self.lock:
            identifier = next(self.sequence)
            self.live[identifier] = (callback, period)
            heapq.heappush(self.entries, (self.now + delay, identifier))
            return identifier

    def post(self, callback, *args):
        return self.add(0, lambda: callback(*args), 0)

    def timer(self, milliseconds, callback):
        return self.add(milliseconds / 1000, callback, milliseconds / 1000)

    def remove(self, identifier):
        with self.lock:
            self.live.pop(identifier, None)

    def run(self, seconds=0.0):
        end = self.now + seconds
        while True:
            with self.lock:
                if not self.entries or self.entries[0][0] > end:
                    self.now = max(self.now, end)
                    return
                due, identifier = heapq.heappop(self.entries)
                callback, period = self.live.get(identifier, (None, 0))
                self.now = max(self.now, due)
            if callback is None:
                continue
            self.ran += 1
            again = callback()
            with self.lock:
                if again and identifier in self.live:
                    heapq.heappush(self.entries, (self.now + period, identifier))
                else:
                    self.live.pop(identifier, None)


class CadenceTests(unittest.TestCase):
    def setUp(self):
        self.scheduler = Scheduler()
        self.used = False
        self.answered = False
        self.checks = []
        self.woken = []
        clock = patch.object(cadence, 'time', SimpleNamespace(monotonic=lambda: self.scheduler.now))
        clock.start()
        self.addCleanup(clock.stop)
        self.cadence = cadence.Cadence(self.scheduler, in_use=lambda: self.used,
            check=lambda fast: self.checks.append((self.scheduler.now, fast)),
            answered=lambda _since: self.answered, woke=lambda: self.woken.append(self.scheduler.now),
            settle=lambda _since: None)

    def test_fast_while_used_then_lingers_then_slows(self):
        self.answered = self.used = True
        self.cadence.keep_fast()
        self.scheduler.run(60)
        self.assertAlmostEqual(len(self.checks), 240, delta=2)
        self.used = False
        self.scheduler.run(10.5)
        self.assertFalse(self.cadence.polling)
        self.checks.clear()
        self.scheduler.run(100)
        self.assertEqual(len(self.checks), 10)
        self.assertFalse(any(fast for _, fast in self.checks))
        self.assertEqual(len(self.woken), 1)

    def test_idle_request_waits_for_every_check_and_keeps_its_order(self):
        self.cadence.keep_fast()
        self.answered = True
        self.scheduler.run(20)
        self.answered = False
        ran = []
        self.cadence.fresh(lambda: ran.append('first'))
        self.cadence.observed()
        self.cadence.fresh(lambda: ran.append('second'))
        self.assertEqual(ran, [])
        self.assertEqual(self.cadence.lifetime(2), cadence.Cadence.IDLE_LIFETIME)
        self.answered = True
        self.cadence.observed()
        self.assertEqual(ran, ['first', 'second'])
        self.assertEqual(self.cadence.lifetime(2), 2)
        self.cadence.fresh(lambda: ran.append('third'))
        self.assertEqual(ran[-1], 'third', 'in use, a request is not held')

    def test_silence_releases_requests_under_strict_ages(self):
        ages = []
        self.cadence.fresh(lambda: ages.append(self.cadence.lifetime(2)))
        self.scheduler.run(2)
        self.assertEqual(ages, [])
        self.scheduler.run(1)
        self.assertEqual(ages, [2])

    def test_a_callback_that_is_not_use_wakes_but_does_not_prolong(self):
        self.answered = True
        ran = []
        for _ in range(30):
            self.cadence.fresh(lambda: ran.append(self.cadence.settled), use=False)
            self.scheduler.run(.5)
        self.assertEqual(ran, [True] * 30)
        self.assertEqual(len(self.woken), 2, 'once at first, and once after slowing down')

    def test_unfinished_work_never_gets_idle_ages(self):
        self.used = True
        self.cadence.keep_fast()
        self.scheduler.now += 60  # The coordinator hung during a task.
        self.scheduler.run(0)
        self.assertEqual(self.cadence.lifetime(2), 2)

    def test_failures_neither_stop_the_timer_nor_strand_requests(self):
        def fail(*_):
            raise RuntimeError('fixture')
        self.cadence.check = self.cadence.woke = self.cadence.settle = fail
        ran = []
        with patch('sys.stderr', io.StringIO()):
            self.cadence.fresh(fail)
            self.cadence.fresh(lambda: ran.append(True))
            self.scheduler.run(5)
        self.assertEqual(ran, [True])
        self.assertIsNotNone(self.cadence.timer)

    def test_stop_leaves_no_timer_and_runs_nothing(self):
        ran = []
        self.cadence.fresh(lambda: ran.append(True))
        self.cadence.stop()
        self.cadence.keep_fast()
        self.scheduler.run(60)
        self.assertEqual((ran, self.checks, self.scheduler.live), ([], [], {}))


class Sensor(activity.Activity):
    """The resident's observer client without its I/O thread."""
    def __init__(self, post, changed, scheduler):
        self.scheduler, self.samples, self.reply = scheduler, [], self.healthy_reply
        super().__init__(post, changed)

    def healthy_reply(self, watch):
        return dict(generation='1' * 32, activityToken='2' * 32, motionToken='3' * 32, healthy=watch,
                    consoleBinding=activity.console_binding(LOGIN), problem=None if watch else 'inactive',
                    observedThroughUptime=self.scheduler.now if watch else 0.0), None

    def refresh(self, watch, identity):
        if self.pending or self.closed:
            return
        self.pending = True
        self.requested = self.scheduler.now
        self.samples.append(bool(watch))
        self.scheduler.timer(5, lambda: self.completed(*self.reply(bool(watch))) or False)


class NoticeCondition(threading.Condition):
    """Stands in for the pipe and the notice process behind it."""
    def __init__(self, owner):
        super().__init__()
        self.owner, self.alive, self.beats, self.delay = owner, True, 0, 1
        scheduler = owner.scheduler
        self.heartbeat = notification_state.Heartbeat(scheduler.timer, scheduler.remove, self.beat)

    def beat(self):
        if self.alive:
            self.beats += 1
            self.owner.scheduler.timer(self.delay, lambda: self.owner.notice_alive(
                dict(available=True, visible=True)) or False)

    def notify(self, n=1):
        polling = self.owner.safety_state['polling']
        self.owner.scheduler.post(lambda: self.heartbeat.status(polling))


class Peer(socket.socket):
    """A connection from this user, also where SO_PEERCRED does not exist."""
    def getsockopt(self, *_):
        return struct.pack('3i', os.getpid(), os.getuid(), 0)


@POSIX
class ResidentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_linux_policy.SharedPolicyTests.setUpClass()
        cls.policy_root = test_linux_policy.SharedPolicyTests.root
        cls.desktop, cls.locked_use = load_desktop()

    def patch(self, target, name, value, **options):
        patcher = patch.object(target, name, value, **options)
        patcher.start()
        self.addCleanup(patcher.stop)

    def setUp(self):
        module = self.desktop
        self.scheduler = scheduler = Scheduler()
        clock = SimpleNamespace(monotonic=lambda: scheduler.now, time=time.time, sleep=time.sleep)
        for target in (module, cadence, activity, self.locked_use):
            self.patch(target, 'time', clock)
        # AF_UNIX paths are short on macOS.
        root = Path(tempfile.mkdtemp(prefix='mc-idle-', dir='/tmp'))
        self.addCleanup(shutil.rmtree, root, True)
        self.console = (True, False, LOGIN)
        self.observations = []
        self.session_answers = True

        def observe(_bus, completed):
            self.observations.append(scheduler.now)
            if self.session_answers:
                scheduler.timer(10, lambda: completed(*self.console) or False)
        self.patch(module.desktop_session, 'observe', observe)
        self.patch(module.desktop_session, 'subscribe', lambda _bus, changed: setattr(self, 'signal', changed))
        self.probes = []
        case = self

        class Probe:
            def __init__(self, target, args=(), **_):
                self.run = lambda: target(*args)

            def start(self):
                case.probes.append(scheduler.now)
                scheduler.timer(20, lambda: self.run() or False)
        self.patch(self.locked_use, 'threading', SimpleNamespace(Thread=Probe, Event=threading.Event))

        def start_safety(owner):
            owner.safety = SimpleNamespace(poll=lambda: 0, wait=lambda **_: 0)
            owner.safety_condition = self.notice = NoticeCondition(owner)
            owner.safety_available = True
        self.start_safety = module.Desktop.start_safety
        self.patch(module.Desktop, 'start_safety', start_safety)
        journal = Mock(health={'available': True}, record=lambda _: True, begin=lambda *_: True, event=lambda _: True)
        fakes = dict(
            Coordinator=lambda: scheduler, Journal=lambda: journal,
            Presentation=lambda *_: SimpleNamespace(root=root, state=dict, close=lambda: None),
            runtime_directory=lambda _: root,
            Policy=lambda *args: policy.Policy(*args, root=self.policy_root),
            Activity=lambda post, changed: Sensor(post, changed, scheduler),
            Portal=lambda *_: SimpleNamespace(bus=None, state='off', ready=False, error=None, devices=0,
                close=lambda: None, connect=Mock(), media_work=SimpleNamespace(stop=lambda: None)),
            Provider=lambda _: Mock(input_ready=lambda: False,
                envelope=lambda _request, operation: dict(accepted=True, operation=operation),
                fail=lambda _r, op, code, _m: dict(accepted=False, operation=op, errorCode=code)),
            Browser=lambda _: Mock(state=dict, profiles=list, authorities={}, peers={}),
            Shortcut=lambda _: SimpleNamespace(available=True), Startup=lambda _: SimpleNamespace(enabled=False),
            Updates=Mock, process_token=lambda _pid: 'start')
        for name, value in fakes.items():
            self.patch(module, name, value)
        self.patch(channel, 'process_token', lambda _pid: 'start')
        self.start()
        self.owner.grants.send('notice', milliseconds=0)
        self.command(method='surface.configure', surface='desktop', mode='automatic', lifetime='until_stopped')
        scheduler.run(1)

    def start(self):
        self.owner = self.desktop.Desktop(os.getpid(), '/usr/bin/true')
        self.addCleanup(self.owner.shutdown)
        self.scheduler.run(1)

    def command(self, **command):
        """What the operator reader thread does with one command."""
        replies = []
        stops = self.owner.stops

        def run(overtaken):
            try:
                replies.append(self.owner.perform(command, stops, overtaken))
            except Exception as error:
                replies.append(str(error))
        self.owner.run_operator(command, run)
        return replies

    def pump(self, condition):
        """Run what other threads post, without letting virtual time pass."""
        wait_for(lambda: self.scheduler.run(0) or condition())

    def dial(self, target, slots, request):
        """Connect to one of the resident's own socket readers."""
        self.patch(self.desktop.socket, 'SO_PEERCRED', 0, create=True)
        server, client = socket.socketpair()
        self.addCleanup(client.close)
        client.settimeout(3)
        slots.acquire()
        thread = threading.Thread(target=target, args=(Peer(fileno=server.detach()),), daemon=True)
        thread.start()
        client.sendall(json.dumps(request).encode() + b'\n')
        reader = client.makefile('rb')
        self.addCleanup(reader.close)
        return thread, lambda: json.loads(reader.readline())

    def operate(self, *commands):
        """Feed the real operator reader; returns its thread and its output."""
        output = io.BytesIO()
        body = b''.join(json.dumps(command).encode() + b'\n' for command in commands)
        self.patch(self.desktop, 'sys', SimpleNamespace(stdin=SimpleNamespace(buffer=io.BytesIO(body)),
                                                        stdout=SimpleNamespace(buffer=output)))
        reader = threading.Thread(target=self.owner.operator_reader, daemon=True)
        reader.start()
        return reader, output

    def start_notice(self):
        """Run the real notice reader and writer on pipes; returns its sender."""
        reader, writer = os.pipe()
        stdout, sender = os.fdopen(reader, 'rb'), os.fdopen(writer, 'wb', buffering=0)
        self.addCleanup(stdout.close)
        self.addCleanup(sender.close)
        process = SimpleNamespace(stdin=io.BytesIO(), stdout=stdout, wait=lambda **_: 0, poll=lambda: 0)
        self.owner.safety_condition = threading.Condition()
        with patch.object(self.desktop.subprocess, 'Popen', lambda *_, **__: process):
            self.start_safety(self.owner)
        return lambda **value: sender.write(json.dumps(value).encode() + b'\n')

    def sleep(self):
        self.scheduler.run(25)
        self.assertFalse(self.owner.cadence.polling)
        self.observations.clear()
        self.probes.clear()
        self.owner.activity.samples.clear()
        self.notice.beats = 0

    def connect(self):
        server, client = socket.socketpair()
        client.settimeout(2)
        self.addCleanup(server.close)
        self.addCleanup(client.close)
        owned = channel.Channel(self.owner, server, os.getpid(), 'start')
        self.owner.channels.add(owned)
        self.addCleanup(owned.close)
        reader = client.makefile('rb')
        self.addCleanup(reader.close)
        sequence = itertools.count(1)

        def send(operation, **fields):
            number = next(sequence)
            request = dict(operation=operation, requestId=str(number), requestSequence=number, **fields)
            self.owner.cadence.fresh(lambda: owned.handle(request))
        return owned, send, lambda: json.loads(reader.readline())

    def open(self, send):
        send('control.open', schema='machine-control-admission/v2', surfaces=['desktop'],
             reason='Idle fixture', waitSeconds=600, durationSeconds=60)

    def accept(self, send, offered):
        send('control.accept', offerGeneration=offered['data']['offerGeneration'])
        self.scheduler.run(.5)

    def test_idle_checks_run_each_ten_seconds_and_nothing_else_does(self):
        self.sleep()
        ran = self.scheduler.ran
        self.scheduler.run(100)
        self.assertEqual(len(self.observations), 10)
        self.assertEqual(self.owner.activity.samples, [False] * 10, 'idle samples must not open devices')
        self.assertEqual(len(self.probes), 10)
        self.assertLessEqual(self.notice.beats, 20)
        self.assertLess(self.scheduler.ran - ran, 200, 'under two callbacks a second')
        self.assertTrue(self.owner.unlocked)
        self.assertTrue(self.owner.grants.view['surfaces']['desktop']['ready'])

    def test_state_reports_polling_and_a_sleeping_observer_is_not_a_fault(self):
        state = self.owner.state()
        self.assertIs(state['polling'], True)
        self.assertIs(state['activityObserver']['healthy'], True)
        self.sleep()
        self.scheduler.run(30)
        state = self.owner.state()
        self.assertIs(state['polling'], False)
        self.assertIs(state['activityObserver']['healthy'], True)
        self.assertIs(state['nativeNotice']['available'], True)
        self.assertIs(self.owner.grants.view['humanInputReady'], False, 'the policy must not trust it')
        self.owner.activity.reply = lambda _: (None, 'activity_observer_unavailable')
        self.scheduler.run(11)
        self.assertIs(self.owner.state()['activityObserver']['healthy'], False)

    def test_request_from_idle_is_offered_and_accepted_on_fresh_checks(self):
        self.sleep()
        owned, send, receive = self.connect()
        arrived = self.scheduler.now
        self.open(send)
        self.assertIsNone(owned.intent, 'the policy must not see the request yet')
        self.scheduler.run(.2)
        self.assertGreaterEqual(self.observations[0], arrived)
        self.assertIn(True, self.owner.activity.samples)
        self.assertGreaterEqual(self.notice.beats, 1)
        offered = receive()
        self.assertEqual(offered['data']['state'], 'offered', offered)
        self.accept(send, offered)
        self.assertEqual(receive()['data']['state'], 'active')
        # An unfinished task keeps the checks fast for as long as it lives.
        self.observations.clear()
        self.owner.activity.samples.clear()
        self.scheduler.run(30)
        self.assertAlmostEqual(len(self.observations), 30, delta=2)
        self.assertAlmostEqual(len(self.owner.activity.samples), 120, delta=4)
        send('control.cancel')
        receive()
        self.scheduler.run(11)
        self.assertFalse(self.owner.cadence.polling, 'an open connection without a task is idle')

    def refused_from_idle(self):
        _, send, receive = self.connect()
        self.open(send)
        self.scheduler.run(3)
        reply = receive()
        self.assertNotIn((reply['data'] or {}).get('state'), ('offered', 'active'), reply)
        return reply

    def test_lock_with_lost_signal_is_seen_by_the_next_request(self):
        self.sleep()
        self.console = (False, True, LOGIN)
        self.assertTrue(self.owner.unlocked, 'the idle observation is stale')
        self.refused_from_idle()
        self.assertTrue(self.owner.locked)

    def test_silent_session_notice_or_observer_fails_closed(self):
        def session():
            self.session_answers = False

        def notice():
            self.notice.alive = False

        def observer():
            self.owner.activity.reply = lambda _: (None, 'activity_observer_unavailable')
        for lose in (observer, notice, session):
            with self.subTest(lose.__name__):
                self.sleep()
                self.assertTrue(self.owner.access_on)
                lose()
                self.refused_from_idle()
                self.command(method='stop')
                self.notice.alive = True
                self.owner.activity.reply = self.owner.activity.healthy_reply
                self.scheduler.run(3)
                self.command(method='surface.configure', surface='desktop', mode='automatic',
                             lifetime='until_stopped')

    def test_a_console_that_does_not_answer_is_unknown_to_waiting_commands(self):
        waiting = [dict(method='access_startup', enabled=True), dict(method='browser_while_locked', enabled=True),
                   dict(method='permission', permission='screenRecording'), dict(method='activity.setup'),
                   dict(method='permission', permission='lockedUse'),
                   dict(method='surface.configure', surface='desktop', mode='automatic')]
        launch = Mock(side_effect=AssertionError('started a setup process'))
        self.patch(self.desktop.subprocess, 'Popen', launch)

        def silent():
            self.session_answers = False

        def answers_only_an_earlier_question():
            self.owner.observe_session()
            self.scheduler.run(.005)
            self.session_answers = False
        for lose in (silent, answers_only_an_earlier_question):
            with self.subTest(lose.__name__):
                self.command(method='stop')
                self.sleep()
                self.owner.locked_use.supported = True
                self.assertEqual(self.owner.desktop_state(), 'unlocked', 'the idle observation')
                lose()
                self.console = (False, True, LOGIN)
                states = []
                self.owner.cadence.fresh(lambda: states.append(
                    (self.owner.desktop_state(), self.owner.unlocked, self.owner.session_identity)))
                replies = [self.command(**command) for command in waiting]
                self.scheduler.run(2.4)
                self.assertEqual((states, replies), ([], [[]] * len(waiting)))
                self.scheduler.run(.4)
                self.assertEqual(states, [('no_session', False, None)])
                for command, reply in zip(waiting, replies):
                    self.assertIsInstance(reply[0], str, command)
                self.owner.portal.connect.assert_not_called()
                launch.assert_not_called()
                self.assertFalse(self.owner.browser_preference.enabled)
                self.assertFalse(self.owner.grants.view['startup']['enabled'])
                self.assertFalse(self.owner.access_on)
                # The console answers again.
                self.session_answers, self.console = True, (True, False, LOGIN)
                self.owner.session_pending = False
                self.scheduler.run(2)
                self.assertTrue(self.owner.unlocked)

    def test_connection_from_idle_is_served_on_fresh_checks(self):
        self.sleep()
        self.console = (False, True, LOGIN)  # And the signal was lost.
        replies = []
        _, receive = self.dial(self.owner.client, self.owner.slots, dict(operation='status', requestId='1'))
        handle = self.owner.handle
        self.owner.handle = lambda *args, **options: replies.append(self.scheduler.now) or handle(*args, **options)
        self.pump(lambda: self.owner.cadence.polling or replies)
        self.assertEqual(replies, [], 'answered from the idle observation')
        self.scheduler.run(.3)
        self.assertEqual(receive()['data']['desktopState'], 'locked')

    def test_owner_connection_from_idle_is_served_on_fresh_checks(self):
        request = dict(operation='control.open', requestId='1', requestSequence=1,
                       schema='machine-control-admission/v2', surfaces=['desktop'], reason='Idle fixture',
                       waitSeconds=600, durationSeconds=60)
        submit, submitted = self.owner.grants.submit, []
        self.owner.grants.submit = lambda *args: submitted.append(self.scheduler.now) or submit(*args)
        for locked in (False, True):
            with self.subTest(locked=locked):
                self.sleep()
                submitted.clear()
                self.console = (not locked, locked, LOGIN)
                _, receive = self.dial(self.owner.client, self.owner.slots, request)
                self.pump(lambda: self.owner.cadence.polling or submitted)
                self.assertEqual(submitted, [], 'the policy saw it before the checks')
                self.scheduler.run(.3)
                state = (receive()['data'] or {}).get('state')
                if locked:
                    self.assertNotIn(state, ('offered', 'active'))
                else:
                    self.assertEqual(state, 'offered')
                for owned in list(self.owner.channels):
                    owned.close()
                self.scheduler.run(1)

    def test_stop_fences_where_it_arrives_while_the_coordinator_hangs(self):
        def operator():
            self.operate(dict(method='stop'))

        def recovery():
            self.dial(self.owner.recovery_client, self.owner.recovery_slots, dict(method='stop'))

        def notice():
            self.start_notice()(method='stop')
        for arrive in (recovery, notice, operator):
            with self.subTest(arrive.__name__):
                self.command(method='surface.configure', surface='desktop', mode='automatic',
                             lifetime='until_stopped')
                self.scheduler.run(1)
                self.assertTrue(self.owner.access_on)
                self.assertFalse(self.owner.inhibit.is_set())
                ticket = work.Ticket('fixture')
                self.owner.work.active, stops = ticket, self.owner.stops
                arrive()
                # Nothing runs the coordinator, and no virtual time passes.
                wait_for(self.owner.inhibit.is_set)
                wait_for(ticket.cancelled.is_set)
                self.assertGreater(self.owner.stops, stops)
                self.assertTrue(self.owner.access_on, 'the policy hears of it from the coordinator')
                self.owner.work.active = None
                self.pump(lambda: not self.owner.access_on)

    def test_operator_reader_holds_a_command_from_idle_for_the_checks(self):
        self.command(method='stop')
        self.sleep()
        self.console = (False, True, LOGIN)
        _, output = self.operate(dict(method='surface.configure', surface='desktop', mode='automatic'))
        self.pump(lambda: self.owner.cadence.polling or output.getvalue())
        self.assertEqual(output.getvalue(), b'')
        self.scheduler.run(.3)
        wait_for(lambda: output.getvalue().endswith(b'\n'))
        self.assertIs(json.loads(output.getvalue())['ok'], False)

    def test_an_observer_that_opens_devices_late_is_waited_for(self):
        # An observer installed by an earlier version answers `inactive` first.
        self.sleep()
        woke = self.scheduler.now

        def reply(watch):
            late = self.scheduler.now < woke + .6
            value, _ = self.owner.activity.healthy_reply(watch and not late)
            return value, None
        self.owner.activity.reply = reply
        _, send, receive = self.connect()
        self.open(send)
        self.scheduler.run(1)
        self.assertEqual(receive()['data']['state'], 'offered')

    def test_a_slow_notice_is_waited_for(self):
        self.sleep()
        self.notice.delay = 300
        _, send, receive = self.connect()
        self.open(send)
        self.scheduler.run(1)
        self.assertEqual(receive()['data']['state'], 'offered')

    def test_input_is_unknown_as_soon_as_the_checks_slow_down(self):
        # The root observer keeps its devices open a little longer.
        watched = [self.scheduler.now]

        def reply(watch):
            if watch:
                watched[0] = self.scheduler.now
            return self.owner.activity.healthy_reply(self.scheduler.now - watched[0] < 4)
        self.owner.activity.reply = reply
        while self.owner.cadence.polling:
            self.assertIs(self.owner.grants.view['humanInputReady'], True)
            self.scheduler.run(.25)
        self.scheduler.run(.1)
        self.assertIs(self.owner.grants.view['humanInputReady'], False)

    def test_session_signals_check_at_once_even_during_an_observation(self):
        self.sleep()
        self.console = (False, True, LOGIN)
        self.signal()
        self.scheduler.run(.05)
        self.assertTrue(self.owner.locked)
        self.assertTrue(self.owner.cadence.polling)
        self.scheduler.run(1)
        self.observations.clear()
        self.owner.observe_session()
        self.signal()
        self.scheduler.run(.05)
        self.assertGreaterEqual(len(self.observations), 2, 'the earlier observation began too early')

    def test_covered_use_stays_fast_until_it_has_relocked(self):
        finished = threading.Event()
        self.owner.covered = SimpleNamespace(cancelled=threading.Event(), active=threading.Event(), finished=finished,
            identity=LOGIN, stop=lambda: None, pulse=lambda: None, relock_verified=True, cover=None,
            local_input=False, reason=None)
        self.owner.covered_owner = SimpleNamespace(label='fixture', intent='fixture')
        self.scheduler.run(60)
        self.assertTrue(self.owner.cadence.polling)
        finished.set()
        self.owner.cover_changed()
        self.scheduler.run(11)
        self.assertFalse(self.owner.cadence.polling)

    def test_covered_use_keeps_its_lease_only_while_its_task_lives(self):
        clock = SimpleNamespace(monotonic=lambda: self.scheduler.now)
        self.patch(covered_session, 'time', clock)
        owned, send, receive = self.connect()
        self.open(send)
        self.scheduler.run(.2)
        self.accept(send, receive())
        view = receive()['data']
        task = covered_session.CoveredSession(LOGIN, lambda: True, None, lambda: None, self.scheduler.now + 900)
        task.pulse()
        self.owner.covered_owner, self.owner.covered_session, self.owner.covered = owned, view['sessionId'], task
        for _ in range(80):
            self.scheduler.run(.25)
            self.assertTrue(task.permitted(), 'the lease ran out during the task')
        send('control.cancel')
        self.scheduler.run(1.5)
        self.assertTrue(task.cancelled.is_set())
        self.assertFalse(task.permitted())
        task.relock_verified = True
        task.finished.set()
        self.owner.cover_changed()

    def test_setup_and_enrollment_stay_fast(self):
        for name in ('setup_process', 'activity_setup'):
            target = self.owner.locked_use if name == 'setup_process' else self.owner
            setattr(target, name, object())
            self.scheduler.run(40)
            self.assertTrue(self.owner.cadence.polling, name)
            setattr(target, name, None)

    def test_operator_command_from_idle_waits_for_the_console(self):
        self.command(method='stop')
        self.sleep()
        self.console = (False, True, LOGIN)
        replies = self.command(method='surface.configure', surface='desktop', mode='automatic')
        self.assertEqual(replies, [])
        self.scheduler.run(.2)
        self.assertEqual(replies, ['The local GNOME session is unavailable for enabling access'])

    def test_stop_never_waits_and_a_held_command_cannot_undo_it(self):
        self.sleep()
        held = self.command(method='surface.configure', surface='desktop', mode='automatic')
        self.assertEqual(self.command(method='stop'), [{'ok': True}])
        self.assertFalse(self.owner.access_on)
        self.scheduler.run(3)
        self.assertEqual(held, ['Access was stopped before this command ran'])
        self.assertFalse(self.owner.access_on)

    def test_taking_access_away_never_waits(self):
        view = lambda: self.owner.grants.view['surfaces']['desktop']
        commands = [
            (dict(method='pause'), lambda: view()['pauses']),
            (dict(method='surface.pause', surface='desktop', duration=60), lambda: view()['pauses']),
            (dict(method='access_startup', enabled=False), lambda: True),
            (dict(method='browser_while_locked', enabled=False), lambda: True),
            (dict(method='surface.configure', surface='desktop', mode='off'), lambda: not self.owner.access_on),
            (dict(method='locked_use', enabled=False), lambda: self.owner.inhibit.is_set())]
        for command, done in commands:
            with self.subTest(command):
                self.command(method='resume')
                self.sleep()
                self.assertEqual(self.command(**command), [{'ok': True}])
                self.assertTrue(done())
                self.assertTrue(self.owner.cadence.polling)
        self.sleep()
        self.assertEqual(self.command(method='access_startup', enabled=True), [], 'granting does wait')

    def test_a_held_command_cannot_undo_a_later_pause_or_off(self):
        self.sleep()
        held = self.command(method='resume')
        self.command(method='pause')
        self.scheduler.run(3)
        self.assertEqual(held, ['Access was paused or turned off before this command ran'])
        self.assertTrue(self.owner.grants.view['surfaces']['desktop']['pauses'])
        self.command(method='resume')
        self.sleep()
        held = self.command(method='surface.configure', surface='desktop', mode='automatic')
        self.command(method='surface.configure', surface='desktop', mode='off')
        self.scheduler.run(3)
        self.assertEqual(held, ['Access was paused or turned off before this command ran'])
        self.assertFalse(self.owner.access_on)
        # One that arrives after it is not overtaken.
        self.sleep()
        self.command(method='pause')
        later = self.command(method='resume')
        self.scheduler.run(1)
        self.assertEqual(later, [{'ok': True}])

    def test_notice_pause_from_idle_takes_effect_at_once(self):
        send = self.start_notice()
        self.sleep()
        now = self.scheduler.now
        send(method='pause')
        self.pump(lambda: self.owner.grants.view['surfaces']['desktop']['pauses'])
        self.assertEqual(self.scheduler.now, now)

    def restart_with_startup_access(self):
        self.command(method='access_startup', enabled=True)
        self.owner.shutdown()
        self.start()
        self.assertEqual(self.owner.grants.view['startup']['pending'], ['desktop'])

    def supervise(self, seconds, surface='desktop'):
        """The app sends the restore again at each of its status polls."""
        replies = []
        for _ in range(seconds):
            replies += self.command(method='access_startup_restore', surface=surface)
            self.scheduler.run(1)
        return replies

    def test_a_restore_that_keeps_failing_lets_the_resident_sleep(self):
        self.console = (False, False, None)
        self.restart_with_startup_access()
        self.assertIn('The local GNOME session is unavailable for enabling access', self.supervise(15))
        self.assertFalse(self.owner.cadence.polling)
        self.observations.clear()
        self.supervise(60)
        self.assertFalse(self.owner.cadence.polling)
        self.assertLessEqual(len(self.observations), 6)
        # The console returns; the next check notices, and the restore asks again.
        self.console = (True, False, LOGIN)
        while not self.owner.unlocked:
            self.supervise(1)
            self.assertFalse(self.owner.access_on)
        observed = len(self.observations)
        replies = self.command(method='access_startup_restore', surface='desktop')
        self.assertEqual(replies, [], 'an idle observation restores nothing')
        self.scheduler.run(.3)
        self.assertEqual(replies, [{'ok': True}])
        self.assertGreater(len(self.observations), observed)
        self.assertTrue(self.owner.access_on)
        self.sleep()
        self.assertIs(self.owner.state()['activityObserver']['healthy'], True)

    def test_a_restore_that_succeeds_late_counts_as_use(self):
        self.console = (False, False, None)
        self.restart_with_startup_access()
        self.supervise(7)
        self.assertTrue(self.owner.cadence.polling)
        self.console = (True, False, LOGIN)
        self.scheduler.run(.9)
        self.assertEqual(self.supervise(3), [{'ok': True}] * 3)
        self.assertTrue(self.owner.access_on)
        self.assertTrue(self.owner.cadence.polling, 'the new access gets its first input sample')

    def test_a_restore_with_nothing_to_restore_lets_the_resident_sleep(self):
        self.restart_with_startup_access()
        self.supervise(15, 'browser')
        self.observations.clear()
        self.supervise(60, 'browser')
        self.assertFalse(self.owner.cadence.polling)
        self.assertLessEqual(len(self.observations), 6)

    def test_a_late_browser_profile_wakes_startup_restore(self):
        def bind_browser():
            self.owner.browser.profiles = lambda: self.owner.policy.browser_state().get('profiles', [])
            self.owner.browser.configure = lambda profiles, duration, enabled: self.owner.policy.call(
                dict(method='operator.configure', scopes=['browser', 'devtools'] if enabled else [],
                     profileIds=profiles, durationMs=duration))
        def attach():
            return self.owner.policy.call(dict(
                method='browser.attach', extensionId='a' * 32,
                hello=dict(protocolVersion=1, extensionVersion='fixture', profile=dict(
                    protocolVersion=1, installationId='00000000-0000-4000-8000-000000000001',
                    name='Chrome', enabled=True))))['profileId']
        bind_browser()
        profile = attach()
        self.assertEqual(self.command(method='surface.configure', surface='browser', mode='automatic',
                     lifetime='until_stopped', browserProfileIds=[profile]), [{'ok': True}])
        self.command(method='access_startup', enabled=True)
        self.owner.shutdown()
        self.start()
        bind_browser()
        self.assertIn('browser', self.owner.grants.view['startup']['pending'])
        # Chrome is not connected yet; the resident retries and then sleeps.
        self.supervise(15, 'browser')
        self.assertFalse(self.owner.cadence.polling)
        self.observations.clear()
        self.supervise(30, 'browser')
        self.assertFalse(self.owner.cadence.polling)
        self.assertIn('browser', self.owner.grants.view['startup']['pending'])
        # Chrome connects late while the resident is idle.
        self.assertEqual(attach(), profile)
        observed = len(self.observations)
        replies = self.command(method='access_startup_restore', surface='browser')
        self.assertEqual(replies, [], 'an idle observation restores nothing')
        self.scheduler.run(.3)
        self.assertEqual(replies, [{'ok': True}])
        self.assertGreater(len(self.observations), observed)
        self.assertNotIn('browser', self.owner.grants.view['startup']['pending'])
        self.assertEqual(self.owner.grants.view['surfaces']['browser']['mode'], 'automatic')

    def test_reads_do_not_count_as_use(self):
        self.sleep()
        self.command(method='state')
        self.command(method='update_sync', state={})
        self.assertFalse(self.owner.cadence.polling)
        self.command(method='surface.pause', surface='desktop')
        self.assertTrue(self.owner.cadence.polling)

    def test_state_age_stays_fresh_while_idle_and_grows_when_hung(self):
        self.sleep()
        self.scheduler.run(8)
        self.assertGreater(self.scheduler.now - self.owner.operator_state[0], 3)
        answers = []
        poll = threading.Thread(target=lambda: answers.append(self.owner.current_operator_state()))
        poll.start()
        while poll.is_alive():
            self.scheduler.run(0)
            time.sleep(.002)
        self.assertLessEqual(self.scheduler.now - answers[0][0], 1)
        self.assertFalse(self.owner.cadence.polling, 'a status poll is not use')
        # Nothing runs the coordinator now.
        self.scheduler.now += 31
        started = time.monotonic()
        queued = len(self.scheduler.live)
        for _ in range(3):
            cached = self.owner.current_operator_state()
            self.assertGreater(self.scheduler.now - cached[0], 30)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(len(self.scheduler.live), queued + 1, 'polls must not pile up')

    def test_operator_reader_answers_an_idle_poll_with_its_age(self):
        self.sleep()
        self.scheduler.run(8)
        output = io.BytesIO()
        stdio = SimpleNamespace(stdin=SimpleNamespace(buffer=io.BytesIO(b'{"method":"state"}\n')),
                                stdout=SimpleNamespace(buffer=output))
        with patch.object(self.desktop, 'sys', stdio):
            reader = threading.Thread(target=self.owner.operator_reader)
            reader.start()
            wait_for(lambda: self.scheduler.run(0) or b'\n' in output.getvalue())
            reader.join(3)
        state = json.loads(output.getvalue())['state']
        self.assertLessEqual(state['stateAgeMs'], 1500)
        self.assertIs(state['polling'], False)

    def test_waking_reports_a_change_only_to_a_supervisor_that_asked(self):
        output = io.BytesIO()
        with patch.object(self.desktop, 'sys', SimpleNamespace(stdout=SimpleNamespace(buffer=output))):
            for asked, expected in ((False, b''), (True, b'{"event":"changed"}\n')):
                self.sleep()
                self.owner.operator_changes = asked
                self.signal()
                self.assertEqual(output.getvalue(), expected)
                self.owner.operator_changes = False

    def test_shutdown_while_idle_leaves_no_timer(self):
        self.sleep()
        self.owner.shutdown()
        self.scheduler.run(60)
        self.assertEqual(self.scheduler.live, {})
        self.assertEqual(self.observations, [])

    def test_client_reader_blocks_and_ends_with_the_resident(self):
        server, client = socket.socketpair()
        self.addCleanup(client.close)
        peer = Peer(fileno=server.detach())
        self.owner.slots.acquire()
        calls = []

        def spy(*args):
            calls.append(args)
            return select.select(*args)
        self.patch(self.desktop, 'select', SimpleNamespace(select=spy))
        self.patch(self.desktop.socket, 'SO_PEERCRED', 0, create=True)
        thread = threading.Thread(target=self.owner.client, args=(peer,))
        thread.start()
        client.sendall(json.dumps(dict(operation='control.open', requestId='1', requestSequence=1,
            schema='machine-control-admission/v2', surfaces=['desktop'], reason='Reader fixture',
            waitSeconds=60, durationSeconds=60)).encode() + b'\n')
        wait_for(lambda: calls)
        time.sleep(.7)
        self.assertEqual(len(calls), 1, 'an idle connection must not poll')
        self.assertEqual(len(calls[0]), 3, 'and waits without a timeout')
        self.owner.shutdown()
        thread.join(2)
        self.assertFalse(thread.is_alive())


@POSIX
class DeviceTests(unittest.IsolatedAsyncioTestCase):
    async def test_devices_are_open_only_while_a_client_watches(self):
        primary, secondary = os.openpty()  # A character device, as evdev is.
        self.addCleanup(os.close, primary)
        self.addCleanup(os.close, secondary)
        name, info = os.ttyname(secondary), os.fstat(secondary)
        tracker = activityd.Tracker(asyncio.get_running_loop())
        self.addCleanup(tracker.close, 'stopped')
        tracker.candidates = lambda: {name: (info.st_rdev, info.st_ino, 'fixture', (), (), ())}
        observer = activityd.Observer(tracker, activityd.Console(lambda: (501, 'c1', 7)))
        observer.INTERVAL = .02
        task = asyncio.create_task(observer.run())
        self.addCleanup(task.cancel)
        self.assertFalse((await observer.sample(501, False))['healthy'])
        self.assertEqual(tracker.devices, {})
        self.assertTrue((await observer.sample(501, True))['healthy'])
        (_, descriptor), = tracker.devices.values()
        await asyncio.sleep(.1)
        self.assertEqual(os.fstat(descriptor).st_rdev, info.st_rdev, 'open while watched')
        tracker.watch_until = 0  # The client stopped watching.
        await asyncio.sleep(.1)
        self.assertEqual((tracker.devices, tracker.healthy, tracker.problem), ({}, False, 'inactive'))
        with self.assertRaises(OSError):
            os.fstat(descriptor)
        self.assertFalse(observer.watched.is_set(), 'and the observer sleeps')


class ObserverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.reads = []
        self.login = (501, 'c1', 7)

        def read():
            self.reads.append(time.monotonic())
            if self.login is None:
                raise ValueError('console_unavailable')
            return self.login
        self.tracker = activityd.Tracker(asyncio.get_running_loop())
        self.reconciled = []

        def reconcile(now):
            self.reconciled.append(now)
            self.tracker.healthy = now < self.tracker.watch_until
            self.tracker.problem = None if self.tracker.healthy else 'inactive'
            self.tracker.observed_through = time.monotonic()
        self.tracker.reconcile = reconcile
        self.observer = activityd.Observer(self.tracker, activityd.Console(read))
        self.observer.INTERVAL = .02
        self.task = asyncio.create_task(self.observer.run())
        self.addCleanup(self.task.cancel)
        launched = patch('asyncio.create_subprocess_exec', side_effect=AssertionError('launched a process'))
        popen = patch('subprocess.Popen', side_effect=AssertionError('launched a process'))
        for item in (launched, popen):
            item.start()
            self.addCleanup(item.stop)

    async def test_nothing_runs_until_a_client_asks(self):
        await asyncio.sleep(.3)
        self.assertEqual((self.reads, self.reconciled), ([], []))
        value = await self.observer.sample(501, False)
        self.assertFalse(value['healthy'])
        await asyncio.sleep(.3)
        self.assertEqual(len(self.reads), 1)
        self.assertEqual(self.reconciled, [], 'an idle sample opens no device')

    async def test_first_watching_sample_is_healthy_and_watching_ends(self):
        value = await self.observer.sample(501, True)
        self.assertTrue(value['healthy'], 'devices open for the request, not at a later tick')
        self.assertEqual(value['consoleBinding'], activity.console_binding(('c1', 7, ':1.1')))
        await asyncio.sleep(.2)
        self.assertGreater(len(self.reads), 3)
        self.tracker.watch_until = 0
        await asyncio.sleep(.1)
        self.assertFalse(self.tracker.healthy)
        count = len(self.reads)
        await asyncio.sleep(.2)
        self.assertEqual(len(self.reads), count)

    async def test_sample_reads_the_console_again_and_refuses_another_user(self):
        await self.observer.sample(501, True)
        generation = self.tracker.generation
        self.login = (502, 'c2', 9)
        await asyncio.sleep(.05)
        with self.assertRaises(ValueError):
            await self.observer.sample(501, True)
        self.assertNotEqual(self.tracker.generation, generation)
        self.assertEqual(self.tracker.watch_until, 0)
        self.login = None
        await asyncio.sleep(.05)
        with self.assertRaises(ValueError):
            await self.observer.sample(502, True)


class LogindTests(unittest.TestCase):
    seat = ('c1', '/org/freedesktop/login1/session/c1')
    fields = {'Id': 'c1', 'User': (501, '/user'), 'Active': True, 'Type': 'wayland', 'Class': 'user',
              'Remote': False, 'Seat': ('seat0', '/seat'), 'TimestampMonotonic': 7}

    def test_only_the_active_local_graphical_login_is_a_console(self):
        self.assertEqual(activityd.console_login(self.seat, self.fields), (501, 'c1', 7))
        for change in ({'Id': 'c2'}, {'Active': False}, {'Type': 'x11'}, {'Class': 'greeter'}, {'Remote': True},
                       {'Seat': ('seat1', '/')}, {'User': (0, '/')}, {'TimestampMonotonic': 0}):
            with self.subTest(change), self.assertRaises(ValueError):
                activityd.console_login(self.seat, {**self.fields, **change})

    def test_reads_properties_in_process_and_reconnects_after_loss(self):
        modules = gi_modules()
        Gio = modules['gi.repository'].Gio
        Gio.DBusConnectionFlags = SimpleNamespace(AUTHENTICATION_CLIENT=1, MESSAGE_BUS_CONNECTION=8)
        connect = Gio.DBusConnection.new_for_address_sync
        connect.side_effect = lambda *_: bus
        bus = Mock()
        bus.is_closed.return_value = False
        bus.call_sync.side_effect = lambda _d, _p, _i, method, *_: Mock(
            unpack=lambda: (self.seat if method == 'Get' else self.fields,))
        with patch.dict(sys.modules, modules):
            login = activityd.Login()
            self.assertEqual([login.read(), login.read()], [(501, 'c1', 7)] * 2)
            self.assertEqual(connect.call_count, 1)
            bus.is_closed.return_value = True
            login.call('/path', 'Get', ('(ss)', ('a', 'b')), '(v)')
            self.assertEqual(connect.call_count, 2)

    def test_no_loop_launches_loginctl(self):
        for name in ('activityd.py', 'desktop.py', 'session.py', 'locked_use.py'):
            self.assertNotIn('loginctl', (NATIVE / name).read_text(), name)

    def test_only_console_changes_and_resume_wake_the_resident(self):
        modules = gi_modules()
        Gio = modules['gi.repository'].Gio
        subscribed = {}
        session_bus = Mock()
        for bus in (session_bus, Gio.bus_get_sync.return_value):
            bus.signal_subscribe.side_effect = lambda *args: subscribed.setdefault(args[2], args)
        woken = []
        with patch.dict(sys.modules, modules):
            session.subscribe(session_bus, lambda: woken.append(True))

        def emit(member, *values):
            before = len(woken)
            subscribed[member][-1](None, None, None, None, member, Mock(unpack=lambda: values))
            return len(woken) > before
        name = 'org.freedesktop.login1.Session'
        self.assertEqual(subscribed['PropertiesChanged'][4], name)
        self.assertTrue(emit('ActiveChanged', True))
        self.assertTrue(emit('PropertiesChanged', name, {'Active': False}, []))
        self.assertTrue(emit('PropertiesChanged', name, {}, ['LockedHint']))
        self.assertFalse(emit('PropertiesChanged', name, {'IdleHint': True}, []))
        self.assertTrue(emit('PrepareForSleep', False))
        self.assertFalse(emit('PrepareForSleep', True))


class Events:
    """GLib's default context: a wake before the wait is kept."""
    def __init__(self):
        self.signal = threading.Event()
        self.waits = self.pumps = 0

    def wait(self):
        self.waits += 1
        self.signal.wait()
        self.signal.clear()

    def pump(self):
        self.pumps += 1

    def wake(self):
        self.signal.set()


class NativeContext:
    """GLib's default main context as the provider uses it."""
    def __init__(self):
        self.signal, self.ready, self.blocked = threading.Event(), [], 0

    def pending(self):
        return bool(self.ready)

    def iteration(self, may_block):
        if may_block and not self.ready:
            self.blocked += 1
            self.signal.wait()
            self.signal.clear()
        if self.ready:
            self.ready.pop(0)()
            return True
        return False

    def wakeup(self):
        self.signal.set()

    def emit(self, callback):
        self.ready.append(callback)
        self.signal.set()


class SpyQueue(queue.Queue):
    def __init__(self, *args, **options):
        super().__init__(*args, **options)
        self.gets = []

    def get(self, block=True, timeout=None):
        if block:
            self.gets.append(timeout)
        return super().get(block, timeout)


class WorkerTests(unittest.TestCase):
    def submit(self, worker, callbacks):
        done = []
        self.assertTrue(worker.submit(work.Ticket('fixture'), lambda _: 'value', lambda value, _: done.append(value)))
        callbacks.get(timeout=2)()
        self.assertEqual(done, ['value'])

    def test_provider_blocks_on_native_events_and_wakes_for_work(self):
        callbacks, events = queue.Queue(), Events()
        worker = work.Work(callbacks.put, events=events)
        self.submit(worker, callbacks)
        wait_for(lambda: events.waits)
        time.sleep(.1)
        waits = events.waits
        time.sleep(.3)
        self.assertEqual(events.waits, waits, 'an idle provider must not spin')
        pumps = events.pumps
        events.wake()  # A native event, not work.
        wait_for(lambda: events.pumps > pumps and events.waits > waits)
        for _ in range(50):
            self.submit(worker, callbacks)
        worker.stop()
        worker.thread.join(1)
        self.assertFalse(worker.thread.is_alive())
        self.assertFalse(worker.submit(work.Ticket('late'), lambda _: None, lambda *_: None))

    def test_provider_events_wait_and_wake_on_the_native_context(self):
        module, _ = load_desktop()
        context = NativeContext()
        callbacks, native = queue.Queue(), []
        with patch.object(module.GLib.MainContext, 'default', lambda: context):
            events = module.ProviderEvents()
        worker = work.Work(callbacks.put, events=events)
        self.addCleanup(context.wakeup)
        self.addCleanup(worker.stop)
        self.submit(worker, callbacks)
        wait_for(lambda: context.blocked)
        time.sleep(.1)
        blocked = context.blocked
        time.sleep(.3)
        self.assertEqual(context.blocked, blocked, 'an idle provider sleeps in GLib')
        context.emit(lambda: native.append(True))
        wait_for(lambda: native)
        wait_for(lambda: context.blocked > blocked)
        self.submit(worker, callbacks)  # Work wakes it too.
        worker.stop()
        worker.thread.join(1)
        self.assertFalse(worker.thread.is_alive())

    def test_native_event_flood_is_paced_and_does_not_hold_work(self):
        callbacks, events = queue.Queue(), Events()
        events.wait = lambda: setattr(events, 'waits', events.waits + 1)
        worker = work.Work(callbacks.put, events=events)
        self.submit(worker, callbacks)
        before = events.waits
        time.sleep(.3)
        self.assertLess(events.waits - before, 20)
        self.submit(worker, callbacks)
        worker.stop()
        worker.thread.join(1)
        self.assertFalse(worker.thread.is_alive())

    def test_worker_without_native_events_blocks_and_stops(self):
        callbacks = queue.Queue()
        with patch.object(work.queue, 'Queue', SpyQueue):
            worker = work.Work(callbacks.put)
        self.submit(worker, callbacks)
        time.sleep(.1)
        self.assertEqual(worker.queue.gets, [None, None])
        worker.stop()
        worker.stop()
        worker.thread.join(1)
        self.assertFalse(worker.thread.is_alive())

    def test_stop_during_a_call_ends_after_it_returns(self):
        callbacks, release, started = queue.Queue(), threading.Event(), threading.Event()
        worker = work.Work(callbacks.put)
        ticket = work.Ticket('fixture')
        worker.submit(ticket, lambda _: started.set() or release.wait(2), lambda *_: None)
        started.wait(1)
        worker.stop()
        self.assertTrue(ticket.cancelled.is_set())
        self.assertTrue(worker.thread.is_alive())
        release.set()
        worker.thread.join(1)
        self.assertFalse(worker.thread.is_alive())


@POSIX
class TransportTests(unittest.TestCase):
    def test_policy_writer_blocks_and_ends_with_the_policy(self):
        before = set(threading.enumerate())
        with patch.object(policy.queue, 'Queue', SpyQueue):
            host = policy.Policy(lambda *_: None, lambda _: None, lambda _: None, root=ROOT,
                command=[sys.executable, '-I', str(Path(__file__).with_name('linux-policy-fixture.py')), 'finished'])
        self.addCleanup(host.stop)
        writer = next(thread for thread in set(threading.enumerate()) - before if thread.name == 'mc-policy-writer')
        gets = len(host.outgoing.gets)
        time.sleep(.3)
        self.assertEqual(len(host.outgoing.gets), gets)
        self.assertEqual(set(host.outgoing.gets), {None}, 'no timeout')
        self.assertEqual(host.call({'method': 'inspect'}), {'completed': True})
        host.stop()
        writer.join(1)
        self.assertFalse(writer.is_alive())

    def test_owner_writer_blocks_writes_and_ends(self):
        for end in ('close', 'finish'):
            with self.subTest(end):
                server, client = socket.socketpair()
                self.addCleanup(server.close)
                self.addCleanup(client.close)
                client.settimeout(2)
                before = set(threading.enumerate())
                with patch.object(channel.queue, 'Queue', SpyQueue):
                    owned = channel.Channel(SimpleNamespace(scheduler=SimpleNamespace(post=lambda *_: None)),
                                            server, os.getpid(), 'start')
                writer, = set(threading.enumerate()) - before
                time.sleep(.3)
                self.assertEqual(owned.outgoing.gets, [None])
                owned.reply(dict(requestId='1'), error='fixture')
                self.assertEqual(json.loads(client.makefile('rb').readline())['errorCode'], 'fixture')
                getattr(owned, end)()
                writer.join(1)
                self.assertFalse(writer.is_alive())
                self.assertEqual(client.recv(1), b'')

    def test_closing_with_a_full_queue_still_ends_the_writer(self):
        server, client = socket.socketpair()
        self.addCleanup(server.close)
        self.addCleanup(client.close)
        before = set(threading.enumerate())
        owned = channel.Channel(SimpleNamespace(scheduler=SimpleNamespace(post=lambda *_: None)),
                                server, os.getpid(), 'start')
        writer, = set(threading.enumerate()) - before
        for _ in range(40):  # The peer never reads; the last ones overflow.
            owned.reply(dict(requestId='1'), data=dict(padding='x' * 300_000))
        self.assertTrue(owned.closed.is_set())
        writer.join(2)
        self.assertFalse(writer.is_alive())

    def test_browser_writer_blocks_writes_and_ends(self):
        host = SimpleNamespace(alive=True, request=lambda *_, **__: None)
        owner = SimpleNamespace(policy=host, inhibit=threading.Event(),
                                scheduler=SimpleNamespace(post=lambda callback, *args: callback(*args)))
        provider = browser.Browser(owner)
        server, client = socket.socketpair()
        self.addCleanup(server.close)
        self.addCleanup(client.close)
        client.settimeout(2)
        with patch.object(browser.queue, 'Queue', SpyQueue):
            peer = provider.peers[server] = browser.Peer(server, 'a' * 32)
        writer = threading.Thread(target=provider.writer, args=(peer,), daemon=True)
        writer.start()
        time.sleep(.3)
        self.assertEqual(peer.outgoing.gets, [None])
        provider.enqueue(peer, dict(type='fixture'))
        self.assertEqual(json.loads(client.makefile('rb').readline()), dict(type='fixture'))
        provider.disconnect(server)
        writer.join(1)
        self.assertFalse(writer.is_alive())
        self.assertEqual(provider.output_bytes, 0)

    def test_notice_input_blocks_delivers_and_stops(self):
        status = json.dumps(dict(schema='machine-control-admission/v2', polling=True)).encode() + b'\n'
        for name, end in (('stop', lambda: os.write(stop_writer, b'\0')), ('eof', lambda: os.close(writer)),
                          ('invalid', lambda: os.write(writer, b'{}\n'))):
            with self.subTest(name):
                reader, writer = os.pipe()
                stop_reader, stop_writer = os.pipe()
                calls, received = [], []
                spy = SimpleNamespace(select=lambda *args: calls.append(args) or select.select(*args))
                with patch.object(notification_state, 'select', spy):
                    thread = threading.Thread(target=notification_state.read_statuses,
                                              args=(reader, stop_reader, received.append))
                    thread.start()
                    os.write(writer, status[:9])
                    os.write(writer, status[9:])
                    wait_for(lambda: received)
                    count = len(calls)
                    time.sleep(.3)
                    self.assertLessEqual(len(calls), count + 1)
                    self.assertTrue(all(len(args) == 3 for args in calls), 'no timeout')
                    end()
                    thread.join(1)
                    self.assertFalse(thread.is_alive())
                for descriptor in (reader, stop_reader, stop_writer, *(() if name == 'eof' else (writer,))):
                    os.close(descriptor)

    def test_notice_beats_repeatedly_only_while_in_use(self):
        scheduler = Scheduler()
        beats = []
        heartbeat = notification_state.Heartbeat(scheduler.timer, scheduler.remove, lambda: beats.append(scheduler.now))
        heartbeat.status(True)
        self.assertEqual(len(beats), 1, 'waking is answered at once')
        heartbeat.status(True)
        scheduler.run(5)
        self.assertEqual(len(beats), 11)
        heartbeat.status(False)
        self.assertEqual(scheduler.live, {})
        scheduler.run(60)
        self.assertEqual(len(beats), 12)
        heartbeat.status(False)
        self.assertEqual(len(beats), 13, 'each idle status is answered')

    def test_locked_credential_service_blocks_serves_and_stops(self):
        spec = importlib.util.spec_from_file_location('idle_locked_credential', NATIVE / 'locked-credential.py')
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        self.addCleanup(sys.modules.pop, spec.name)
        spec.loader.exec_module(module)
        directory = tempfile.mkdtemp(prefix='mc-idle-', dir='/tmp')
        self.addCleanup(shutil.rmtree, directory, True)
        path = directory + '/service.sock'
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(listener.close)
        listener.bind(path)
        listener.listen(4)
        service = module.Service(None, None, None, None)
        service.connection = lambda conn: (conn.sendall(b'served'), conn.close())
        calls = []
        spy = SimpleNamespace(select=lambda *args: calls.append(args) or select.select(*args))
        with patch.object(module, 'select', spy):
            thread = threading.Thread(target=service.serve, args=(listener,))
            thread.start()
            wait_for(lambda: calls)
            time.sleep(.6)
            self.assertEqual([len(args) for args in calls], [3], 'one wait without a timeout')
            for _ in range(3):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(2)
                    client.connect(path)
                    self.assertEqual(client.recv(16), b'served')
            started = time.monotonic()
            service.stop()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 1)
        service.stop()  # A second signal after the end is harmless.
        stopped = module.Service(None, None, None, None)
        stopped.stop()
        stopped.serve(listener)  # Stopped before it began: returns at once.


if __name__ == '__main__':
    unittest.main()
