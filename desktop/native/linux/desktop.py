#!/usr/bin/env python3
"""Supervised ordinary-user Linux desktop companion and private operator pipe."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import select
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

# System Python runs in isolated mode when the product launches the resident.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_preference import BrowserPreference
import session as desktop_session

# The resident has no operator window. Exporting its GTK invisible clipboard
# surface into the AT-SPI bus creates an in-process accessibility recursion.
# Visible approvals run in their own accessible process below.
os.environ["NO_AT_BRIDGE"] = "1"
os.environ.pop("GTK_MODULES", None)

import gi

from gi.repository import Gio, GLib

from operations import OBSERVE, CONTROL, BROWSER
from work import Work, Ticket, Cancelled
from presentation import Presentation, runtime_directory
from cadence import Cadence
from coordinator import Coordinator
from one_shot import read_reply
from journal import Journal
import uuid
from portal import Portal
from provider import Provider
from shortcut import Shortcut
from startup import Startup
from browser import Browser
from updates import Updates
import linuxui

from wire import read_frame,encode,OperatorPipe,SocketFrames
from policy import Policy,PolicyError
from access import Access
from activity import Activity
from access_preferences import AccessPreferences
from channel import Channel,process_token
from covered_session import CoveredSession
from locked_use import LockedUse
from gnome_unlock import UnlockRefused
import notice_environment

# Operator commands that never wait for the checks. Reads do not count as use.
READS = frozenset({'state', 'update_sync', 'presentation.status', 'logs.query', 'logs.debug',
                   'logs.preview', 'logs.export', 'logs.location', 'logs.diagnostic'})
WITHDRAWALS = frozenset({'stop', 'stop_for_update', 'prepare_exit', 'quit', 'permission.disconnect',
                         'pause', 'surface.pause', 'pause_surface'})


def withdraws(command):
    """Whether an operator command only takes access away."""
    method = command.get('method')
    if method in {'surface.configure', 'configure_surface'}:
        return command.get('mode') == 'off'
    if method in {'access_startup', 'browser_while_locked', 'locked_use'}:
        return command.get('enabled') is False
    return method in WITHDRAWALS


def at_once(command):
    return withdraws(command) or command.get('method') == 'presentation'


class ProviderEvents:
    """The process's default GLib context, which AT-SPI delivers to and only
    the provider thread runs."""
    def __init__(self):
        self.context = GLib.MainContext.default()

    def wait(self):
        self.context.iteration(True)

    def pump(self):
        # One bounded event batch keeps queued provider admission progressing.
        for _ in range(16):
            if not self.context.pending():
                break
            self.context.iteration(False)

    def wake(self):
        self.context.wakeup()


class Desktop:
    def __init__(self, operator_pid, executable, instance="desktop", override=None, pipe=None):
        self.scheduler = Coordinator()
        self.loop = self.scheduler.loop
        self.operator_pid = operator_pid
        self.instance = instance
        self.executable = executable
        self.presentation = Presentation(instance, override)
        self.safety_available = False
        self.safety_observed=0.0;self.notice_visible=False
        self.safety_condition = threading.Condition()
        self.safety_state = None
        self.journal = Journal()
        self.work = Work(self.scheduler.post, linuxui.Atspi.init, ProviderEvents())
        self.cadence = Cadence(self.scheduler, in_use=self.in_use, check=self.check,
                               answered=self.checks_answered, woke=self.woke,
                               settle=self.settle)
        self.monitored = 0.0
        self.clients = set()
        self.client_lock = threading.Lock()
        self.operator_lock = threading.Lock()
        self.operator_changes = False
        self.operator_pipe = pipe
        self.stopped=False;self.channels=set();self.inhibit=threading.Event()
        self.configuration_sessions={'desktop':None,'browser':None}
        self.covered = None
        self.covered_owner = None
        self.covered_session = None
        self.notice_pending=False;self.notice_seconds=10
        self.operator_state=None;self.operator_refresh=None
        # Stops counted where they arrive, so the supervisor can tell that a
        # person stopped access even while the coordinator is busy.
        self.stops=0
        self.withdrawals=0  # commands run that took access away
        self.restore_tried=None  # what the last startup restore depended on
        self.policy=Policy(self.scheduler.post,self.policy_event,self.policy_failed)
        self.grants=Access(self.policy,self.policy_changed,self.journal.diagnostic)
        self.access_preferences=AccessPreferences(self.presentation.root,instance)
        self.startup_access_path = self.presentation.root / f'{instance}-startup-access.json'
        self.policy.call(dict(method='access.startup.initialize', path=str(self.startup_access_path)))
        saved_options=self.access_preferences.read()
        if saved_options is not None:
            try:self.policy.call(dict(method='access.preferences',preferences=saved_options))
            except (ValueError,PolicyError):self.journal.diagnostic('access.preferences','invalid_saved_preferences')
        self.browser_preference = BrowserPreference(self.presentation.root, instance)
        self.grants.browser_while_locked = self.browser_preference.enabled
        self.locked = False
        self.session_identity = None
        self.session_pending = False;self.session_again = False
        self.session_observed = 0.0
        self.session_started = 0.0  # of the last observation that answered
        self.updates = Updates()
        self.provider = Provider(self)
        self.last_portal_state = "off"
        self.portal = Portal(self.changed, self.scheduler)
        self.shortcut = Shortcut(executable)
        self.startup = Startup(executable)
        self.browser = Browser(self)
        try:self.browser.refresh_owned_installation()
        except (OSError,ValueError):self.journal.diagnostic('browser.setup','browser_registration_invalid')
        self.activity=Activity(self.scheduler.post,self.activity_changed)
        self.activity_status = None
        self.activity_ready = False  # when last in use
        self.activity_setup=None;self.activity_setup_error=None
        self.locked_use = LockedUse(self)
        self.dialog = None
        self.dialog_id = None
        self.unlocked = False
        self.stopped = False
        self.directory = runtime_directory(instance)
        identity = Path(__file__).with_name("desktop-runtime.json")
        self.identity = json.loads(identity.read_text()) if identity.exists() else {}
        self.endpoint = self.directory / "desktop.sock"
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # A live socket is never unlinked; Tauri's single-instance gate owns normal launches.
        if self.endpoint.exists():
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as check:
                try:
                    check.connect(str(self.endpoint))
                except ConnectionRefusedError:
                    self.endpoint.unlink()
                else:
                    raise RuntimeError("Desktop resident is already running")
        self.socket.bind(str(self.endpoint))
        os.chmod(self.endpoint, 0o600)
        self.socket.listen(16)
        self.slots = threading.BoundedSemaphore(16)
        self.recovery = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.recovery_endpoint = self.directory / "operator.sock"
        self.recovery_endpoint.unlink(missing_ok=True)
        self.recovery.bind(str(self.recovery_endpoint))
        os.chmod(self.recovery_endpoint, 0o600)
        self.recovery.listen(4)
        self.recovery_slots = threading.BoundedSemaphore(4)
        threading.Thread(target=self.accept_recovery, daemon=True).start()
        self.start_safety()
        desktop_session.subscribe(self.portal.bus, self.session_event)
        self.cadence.keep_fast()

    def in_use(self):
        """Work that has not ended. A connection whose task ended is not."""
        return bool(self.grants.view.get('requests') or self.covered is not None or self.work.active
                    or self.locked_use.setup_process or self.activity_setup or self.portal.state == 'pending')

    def check(self, fast):
        """The checks due at this tick. Idle ticks run all of them."""
        self.poll_activity()
        if not fast or time.monotonic() - self.monitored >= .95:
            self.monitor()

    def checks_answered(self, since):
        return (self.session_started >= since
                and (not self.safety_available or self.safety_observed >= since)
                and (not self.access_on or self.activity.answered(since))
                and self.locked_use.answered(since))

    def settle(self, since):
        """The checks started at `since` answered, or took too long. A console
        state nobody confirmed since then is unknown, not the one before."""
        if (self.session_started < since
                or time.monotonic() - self.session_observed > self.cadence.lifetime(2)):
            self.forget_session()
            self.changed()
        self.refresh_availability()

    def forget_session(self):
        self.unlocked=False;self.locked=False;self.session_identity=None

    def woke(self):
        self.observe_session(again=True)
        self.check(False)
        self.operator_changed()

    def session_event(self):
        """Lock, unlock, switch or wake: look now, not at the next check."""
        if self.cadence.polling:self.observe_session(again=True)
        self.cadence.keep_fast()

    @property
    def access_on(self):
        return any(row.get('mode', 'off') != 'off' and not row.get('expired')
                   for row in self.grants.view.get('surfaces', {}).values())

    @property
    def session_known(self):
        return (self.session_identity is not None and
                time.monotonic() - self.session_observed <= self.cadence.lifetime(2))

    @property
    def notice_healthy(self):
        return self.safety_available and time.monotonic() - self.safety_observed <= self.cadence.lifetime(2)

    def activity_state(self):
        """Input is not observed while idle, which is not a fault to show."""
        value = self.activity.state(self.session_identity)
        if self.access_on and not self.cadence.settled and value['installed'] and self.activity_ready:
            value.update(healthy=True, problem=None)
        return value

    def policy_changed(self,desktop_changed):
        if desktop_changed:self.work.cancel()
        if self.covered is not None and not self.covered_intent_active():
            self.covered.stop()
        if hasattr(self,'browser'):self.browser.cancel_invalid()
        self.changed()

    def policy_event(self,event):
        if event.get('type')=='access.event':
            if not self.journal.event('access.'+str(event.get('event','unknown'))):
                self.policy_failed('audit_storage_unavailable');return
            self.browser.event(event)
            self.grants.refresh();self.changed()
        else:self.browser.event(event)

    def policy_failed(self,code):
        self.inhibit.set();self.work.cancel()
        if self.covered is not None:self.covered.stop()
        if hasattr(self,'browser'):
            self.browser.invalidate()
            for client in list(self.browser.peers):self.browser.disconnect(client)
        if code=='audit_storage_unavailable':
            # Keep the shared core so every active or queued owner observes
            # this terminal reason. Native authority refuses new opens and
            # dispatch while audit storage stays unavailable.
            if self.policy.alive:
                try:self.grants.end_all(code)
                except PolicyError:pass
        elif self.policy.alive:self.policy._fail(code)
        self.journal.diagnostic('resident.policy',code)
        self.changed()
        if code!='audit_storage_unavailable':
            # A lost policy process cannot be rebound in place. End this
            # resident; the supervisor restarts it and restores its access.
            # Unavailable audit storage would recur, so it stays degraded.
            self.scheduler.post(lambda:self.shutdown() or False)

    def changed(self):
        if not self.notice_pending:
            self.notice_pending=True;self.scheduler.post(self.publish)

    def publish(self):
        self.notice_pending=False
        if self.stopped:return False
        try:return self.publish_notice()
        except Exception:
            # Never re-stamp a status that failed to refresh as current.
            self.grants.status_current=False;raise
        finally:self.publish_operator_state()

    def publish_notice(self):
        if hasattr(self,'browser'):self.browser.sync()
        value=self.grants.state()
        callers={channel.intent:'Local process '+str(channel.pid)+' (identity unverified)' for channel in self.channels}
        profiles={row['profileId']:row.get('name','Browser profile')+' · '+row['profileId'][-8:] for row in self.browser.profiles()}
        value={**value,'requests':[{**row,'caller':callers.get(row.get('intentId'),'Local process (identity unverified)'),
            'profileNames':[profiles.get(identifier,'Unavailable profile · '+identifier[-8:]) for identifier in row.get('profileIds',[])]}
            for row in value.get('requests',[])]}
        # The notice proves liveness repeatedly only while this is set.
        value['polling']=self.cadence.polling
        with self.safety_condition:
            self.safety_state=value;self.safety_condition.notify()
        return False

    def publish_operator_state(self):
        """Encode the operator status reply on the coordinator. The operator
        reader answers status polls from it without waiting for coordinator
        work, which can include synchronous calls into the policy process.
        Each reply carries its age, so a stalled coordinator is visible, and
        the generation it was built under. A failed rebuild keeps the previous
        reply, whose age then grows until the supervisor restarts the resident."""
        try:
            # A query-only reply may have changed the generation after the
            # last full projection; never pair it with an older status.
            state=self.state(fresh=self.policy.alive and not self.grants.status_current)
            state.pop('stops',None)  # Read live when each reply is sent.
            generation=self.grants.generation
            encoded=encode({"ok":True,"coordinatorGeneration":generation,"state":state})
            if not encoded.endswith(b'}}\n'):raise ValueError('operator_state_encoding')
            self.operator_state=(time.monotonic(),encoded[:-3],generation)
        except Exception:
            pass

    def poll_activity(self):
        if self.stopped or not self.policy.alive:
            return
        # An idle sample only asks whether the observer is there.
        self.activity.refresh(self.cadence.polling and self.access_on, self.session_identity)

    def activity_changed(self, generation, deliberate):
        if not self.policy.alive:
            return
        if generation:
            self.grants.fact('input', False)
        if deliberate:
            self.grants.input()
        status = self.activity.state(self.session_identity)
        if generation or deliberate or status != self.activity_status:
            self.activity_status = status
            self.refresh_availability()
            self.changed()
        self.cadence.observed()

    def refresh_availability(self):
        if not self.policy.alive:return
        state=self.grants.view
        self.grants.locked=self.locked;self.grants.session=self.session_identity
        self.grants.browser_while_locked=self.browser_preference.enabled
        known=self.session_known
        self.grants.browser_bound=known and desktop_session.same_logon(self.configuration_sessions['browser'],self.session_identity)
        # Input is unknown while idle and until the first checks after it.
        settled=self.cadence.settled
        input_ready=settled and known and self.activity.healthy(self.session_identity)
        if settled:self.activity_ready=input_ready
        self.grants.fact('input',input_ready)
        notice_health=self.notice_healthy
        healthy=notice_health and self.journal.health['available'] and not self.grants.updating
        self.grants.ready=bool(self.unlocked and healthy)
        # Presentability is true before the first request; a hidden idle window
        # must not make Core skip its warning. Once a task exists, an actually
        # unmapped notice is a readiness floor until GTK acknowledges it.
        notice_ready=not self.unlocked or not state.get('requests') or self.notice_visible
        for surface in ('desktop','browser'):
            bound=known and desktop_session.same_logon(self.configuration_sessions[surface],self.session_identity)
            covered = self.covered is not None
            if surface == 'desktop':
                route = (self.covered_intent_active() and not self.covered.cancelled.is_set()) if covered else (
                    self.unlocked and notice_ready or self.locked and self.locked_use.ready)
            else:
                route = self.unlocked and not covered and notice_ready or (
                    (self.locked or covered) and self.browser_preference.enabled)
            ready=healthy and bound and route
            if surface=='desktop' and self.portal.state=='pending':ready=False
            self.grants.fact(surface,(bool(ready),bool(self.unlocked and not covered and notice_health)))
        self.browser.sync()

    def apply_session(self,unlocked,locked,identity,elsewhere=False):
        # Another login session on the screen pauses access; consent stays
        # bound to the approving login and resumes when it returns. Never
        # revoke consent from an observation alone.
        elsewhere=elsewhere or desktop_session.console_elsewhere(self.configuration_sessions.values(),identity)
        if elsewhere!=self.grants.console_elsewhere:
            self.grants.console_elsewhere=elsewhere
            self.journal.event('access.console_elsewhere' if elsewhere else 'access.console_returned')
        was_unlocked = self.unlocked
        self.unlocked,self.locked,self.session_identity=unlocked,locked,identity
        self.session_observed=time.monotonic()
        if self.covered is not None and not desktop_session.same_logon(self.covered.identity, identity):
            self.covered.stop()
        if unlocked and self.covered is None:
            self.locked_use.manual_unlock()
        elif was_unlocked and locked and self.covered is None and self.policy.alive:
            # A normal grant can pause on a physical lock. Re-admission must
            # go through a new offer before it can reach the protected route.
            self.grants.fact('desktop',(False,False))
        if not unlocked and self.portal.state!='off':self.portal.close()
        self.refresh_availability()

    def observe_session(self,again=False):
        """`again`: an observation already under way began too early to count."""
        if self.stopped:return
        if self.session_pending:
            self.session_again=self.session_again or again;return
        self.session_pending=True;self.session_again=False
        started=time.monotonic()
        def observed(unlocked,locked,identity,elsewhere=False):
            self.session_pending=False;self.session_started=started
            try:self.apply_session(unlocked,locked,identity,elsewhere)
            finally:
                if self.session_again:self.observe_session()
                self.cadence.observed()
        try:desktop_session.observe(self.portal.bus,observed)
        except GLib.Error:observed(False,False,None)

    def monitor(self):
        if self.stopped:return
        self.monitored=time.monotonic()
        if time.monotonic()-self.session_observed>self.cadence.lifetime(2):
            self.forget_session()
        self.observe_session()
        if self.policy.alive:
            self.locked_use.refresh()
            self.refresh_availability();self.grants.refresh()
            self.refresh_cover()
        self.changed()

    def desktop_state(self):
        """Common desktopState from the bound GNOME/logind observation."""
        if self.locked:return 'locked'
        if self.covered is not None and not self.covered.active.is_set():return 'unknown'
        if self.unlocked:return 'unlocked'
        return 'no_session' if self.session_identity is None else 'unknown'

    def locked_desktop_refusal(self, channel=None):
        """A positively observed lock refuses Desktop work; Browser-only
        access may continue when its locked preference is active."""
        if self.covered is not None:
            return None if channel is self.covered_owner else 'covered_console_owned'
        if not self.locked:return None
        if channel is not None and channel.prepared:return None
        return 'desktop_locked_browser_only' if self.grants.browser_only_while_locked else 'desktop_unavailable'

    def desktop_open_refusal(self, channel):
        if self.covered is not None:
            return 'covered_console_owned'
        if channel.prepared:
            return None if self.locked_use.ready else 'prepared_console_unavailable'
        if self.locked and self.locked_use.ready:
            return 'prepared_console_required'
        return None

    def covered_intent_active(self):
        return self.covered_owner is not None and any(
            row.get('intentId') == self.covered_owner.intent
            and row.get('sessionId') == self.covered_session and row.get('state') == 'active'
            for row in self.grants.view.get('requests', ()))

    def activate_cover(self, channel, view):
        if self.covered is not None:
            raise ValueError('covered_console_owned')
        if not self.locked:
            if not self.unlocked:raise ValueError('desktop_unavailable')
            channel.started_unlocked = True
            return
        if not channel.prepared:raise ValueError('prepared_console_required')
        if channel.started_unlocked:raise ValueError('task_did_not_start_locked')
        if not self.locked_use.ready or not self.activity.healthy(self.session_identity):
            raise ValueError('prepared_console_unavailable')
        self.covered_owner = channel
        self.covered_session = view['sessionId']
        self.covered = channel.covered = CoveredSession(self.session_identity,
            lambda: (not self.inhibit.is_set() and not channel.authority()
                     and (not self.covered.active.is_set() or self.locked_use.permission_ready)),
            self.locked_use.authenticate,
            lambda: self.scheduler.post(self.cover_changed),
            time.monotonic()+min(900,max(0,view['activeRemainingSeconds'])))
        self.covered.start()

    def cover_changed(self):
        task = self.covered
        if task is None:return False
        if task.cancelled.is_set() and self.covered_owner.label in self.grants.owners and self.policy.alive:
            self.grants.end(self.covered_owner.label, 'locked_use_guard_failed')
        if task.finished.is_set():
            self.locked_use.ended(task)
            if task.relock_verified:
                if task.cover is not None and task.cover.begin_attempted:
                    self.unlocked,self.locked = False,True
                self.covered = self.covered_owner = self.covered_session = None
        self.refresh_availability()
        self.changed()
        return False

    def refresh_cover(self):
        if self.covered is not None:
            if self.covered_intent_active():self.covered.pulse()
            else:self.covered.stop()

    def browser_while_locked_state(self):
        # Only Ask first needs a person, whose approval needs an unlocked
        # console; Automatic Browser work proceeds while locked.
        mode=self.grants.view.get('surfaces',{}).get('browser',{}).get('mode')
        return dict(supported=True,enabled=self.browser_preference.enabled,
            active=self.grants.browser_only_while_locked,requiresUnlockedApproval=mode=='ask',route='chrome.extension/cdp')

    def common_deployment(self):
        value=self.grants.deployment()
        return {key:value[key] for key in ('policy','availability','browserOnlyWhileLocked','consoleElsewhere')}

    def native_authority(self,_surfaces):
        if not self.policy.alive:return 'control_policy_unavailable'
        if not self.journal.health['available']:return 'audit_storage_unavailable'
        return None

    def emergency_fence(self):
        self.stops+=1
        self.inhibit.set();self.work.cancel()
        if self.covered is not None:self.covered.stop()
        self.locked_use.cancel_setup.set()
        for authority in list(self.browser.authorities.values()):authority['revoked'].set()

    def stop_access(self,reason='stopped_by_person',*,preserve_startup=False):
        self.emergency_fence()
        try:
            if not preserve_startup and not self.policy.alive:
                self.startup_access_path.unlink(missing_ok=True)
            self.grants.stop(reason,preserve_startup=preserve_startup)
        except PolicyError:
            if not preserve_startup:
                self.startup_access_path.unlink(missing_ok=True)
            raise
        finally:
            self.browser.stop_access()
            self.changed()

    def configure_surface(self, surface, mode, duration_ms, profiles, *, restoring=False):
        if restoring and (self.inhibit.is_set() or not self.notice_capability()['available']):
            raise ValueError('Native safety controls are unavailable')
        known = self.session_known
        console_ready = self.unlocked or restoring and self.locked
        if mode != 'off' and (not known or not console_ready or self.grants.updating
                or self.locked_use.setup_process or self.covered is not None or not self.journal.health['available']):
            raise ValueError('The local GNOME session is unavailable for enabling access')
        if surface == 'browser':
            self.browser.configure(profiles, duration_ms, mode != 'off')
        try:
            self.grants.configure(surface, mode, duration_ms, profiles, restoring=restoring)
        except PolicyError:
            if surface == 'browser':
                self.browser.stop_access()
            raise
        if mode != 'off':
            if not restoring:
                self.inhibit.clear()
            self.configuration_sessions[surface] = self.session_identity
        self.refresh_availability()
        self.changed()

    def state(self,fresh=False):
        admission=self.grants.state() if fresh else self.grants.snapshot()
        stops=self.stops
        return dict(deployment=self.grants.deployment(),accessPolicy=admission,admission=admission,
            nativeApproval=True,presentation=self.presentation.state(),platform='linux',
            manualUntilStoppedSupported=True,pauseSupported=True,
            providerWork=dict(busy=self.work.active is not None),
            sessionObservation=dict(ageSeconds=time.monotonic()-self.session_observed,refreshing=self.session_pending),
            polling=self.cadence.polling,
            safetyAvailable=self.safety_available,physicalActivity=self.activity_state(),
            nativeNotice=self.notice_capability(),
            activityObserver={**self.activity_state(),
                'setupState':'authorizing' if self.activity_setup else 'idle','setupError':self.activity_setup_error},
            permissions=dict(accessibility=self.unlocked,screenRecording=self.portal.ready),
            portal=dict(state=self.portal.state,error=self.portal.error,pointer=bool(self.portal.devices&2),keyboard=bool(self.portal.devices&1)),
            browser=self.browser.state(),browserWhileLocked=self.browser_while_locked_state(),desktopState=self.desktop_state(),
            lockedUse=self.locked_use.state(),
            socket=str(self.endpoint),startOnLogin=self.startup.enabled,stopShortcutAvailable=self.shortcut.available,
            stopShortcut='Ctrl+Alt+Shift+.',activity=[],logging=self.journal.health,stops=stops)

    def notice_capability(self):
        return dict(route='freedesktop_notifications_wayland_controls',requiresNotificationActions=True,
            available=self.notice_healthy)

    def operator(self, command):
        method = command.get("method")
        expected = command.get("expectedGeneration")
        if expected is not None and expected != self.grants.generation:
            raise ValueError("Operator authority changed before dispatch")
        if method == "presentation.status":
            return {"ok": True, "presentation": self.presentation.state(), "runtimeId": os.getpid()}
        if method == "presentation":
            if self.grants.pending:
                raise ValueError("Finish pending approval before changing presentation")
            return {"ok": True, "presentation": self.presentation.set(command.get("profile")), "runtimeId": os.getpid()}
        if method == "update_sync":
            return {"ok": True, "checkRequested": self.updates.sync(command.get("state"))}
        if method == "state":
            return {"ok": True, "state": self.state(command.get("fresh") is True)}
        if method == "logs.query":
            return {"ok": True, "history": self.journal.query(command.get("offset", 0), command.get("operation", ""), command.get("outcome", ""), command.get("stream", "audit"))}
        if method == "logs.debug":
            self.journal.debug(command.get("enabled") is True)
            return {"ok": True}
        if method == "logs.preview":
            return {"ok": True, "preview": self.journal.preview()}
        if method == "logs.export":
            return {"ok": True, "path": self.journal.export()}
        if method == "logs.location":
            return {"ok": True, "path": str(self.journal.root)}
        if method == "logs.diagnostic":
            self.journal.diagnostic("desktop.supervisor", command.get("code", "unknown"))
            return {"ok": True}
        if method in {'surface.configure','configure_surface'}:
            surface=command.get('surface');mode=command.get('mode')
            if surface not in ('desktop','browser') or mode not in ('off','ask','automatic'):raise ValueError('Choose a surface mode')
            duration=command.get('duration',900)
            if type(duration) is not int or duration<0 or duration>28800:raise ValueError('Invalid duration')
            duration_ms=None if command.get('lifetime')=='until_stopped' else max(60,duration)*1000
            profiles=command.get('browserProfileIds',[]) if surface=='browser' else []
            if not isinstance(profiles,list) or any(not isinstance(p,str) for p in profiles):raise ValueError('Choose exact profiles')
            self.configure_surface(surface, mode, duration_ms, profiles)
        elif method == 'access_startup':
            enabled = command.get('enabled')
            if type(enabled) is not bool or enabled and (not self.unlocked or self.grants.updating or self.covered is not None):
                raise ValueError('Use the unlocked console before enabling startup access')
            self.grants.send('startup.set', enabled=enabled)
        elif method == 'access_startup_restore':
            if not self.cadence.settled:
                raise ValueError('Startup access waits until the console or its safety controls change')
            surface = command.get('surface')
            choices = self.policy.call(dict(method='access.startup.pending'))['choices']
            for choice in choices:
                if choice['surface'] == surface:
                    self.configure_surface(surface, choice['mode'], None, choice['profileIds'], restoring=True)
                    self.cadence.keep_fast()  # Access is on now, which is use.
                    break
        elif method in {'arm','decision'}:raise ValueError('Use surface modes and one live task')
        elif method=='stop':self.stop_access()
        elif method=='stop_for_update':self.stop_access('update_in_progress',preserve_startup=True)
        elif method in {'surface.pause','pause_surface'}:
            duration=command.get('duration')
            if duration is not None and (type(duration) is not int or not 1<=duration<=28800):raise ValueError('Invalid pause')
            self.grants.pause(command.get('surface'),seconds=duration)
        elif method in {'surface.resume','resume_surface'}:
            self.grants.resume(command.get('surface'))
            self.grants.send('resume',surface=command.get('surface'),reason='physical_takeover')
        elif method=='access_preferences':
            value=self.grants.send('preferences',preferences=command.get('preferences'))
            self.access_preferences.set(value['preferences'])
        elif method in {'hold_control','intent.hold'}:
            self.grants.send('hold',intentId=command.get('intentId'));self.changed()
        elif method in {'postpone_control','intent.postpone'}:
            seconds=command.get('duration')
            if type(seconds) is not int or not 1<=seconds<=28800:raise ValueError('Choose a valid delay')
            self.grants.send('postpone',intentId=command.get('intentId'),milliseconds=seconds*1000);self.changed()
        elif method in {'intent.approve','approve_intent','approve_control','continue_control','intent.start','start_intent','start_control','intent.deny','deny_intent','cancel_control','intent.defer','defer_intent','pause_request'}:
            action={'approve_intent':'approve','approve_control':'approve','continue_control':'approve','start_control':'start','start_intent':'start','cancel_control':'deny','deny_intent':'deny','defer_intent':'defer','pause_request':'defer'}.get(method,method.split('.')[-1])
            fields=dict(intentId=command.get('intentId'))
            if action in ('defer','approve'):
                duration=command.get('duration',0 if action=='approve' else None)
                if action=='approve':
                    if type(duration) is not int or not 0<=duration<=28800:raise ValueError('Invalid delay')
                elif duration is not None and (type(duration) is not int or not 1<=duration<=28800):raise ValueError('Invalid deferral')
                fields['milliseconds']=None if duration is None else duration*1000
            self.grants.send(action,**fields);self.changed()
        elif method=='control_notice':
            seconds=command.get('noticeSeconds')
            if type(seconds) is not int or not 0<=seconds<=60:raise ValueError('Invalid warning')
            self.grants.send('notice',milliseconds=seconds*1000)
        elif method=='browser_while_locked':
            enabled=command.get('enabled')
            if type(enabled) is not bool or enabled and not self.unlocked:raise ValueError('Use the unlocked console')
            self.browser_preference.set(enabled);self.refresh_availability()
        elif method=='activity.setup':self.prepare_activity()
        elif method=='locked_use':self.locked_use.set_enabled(command.get('enabled'))
        elif method in {'pause','resume'}:
            if method=='pause':
                duration=command.get('duration')
                if duration is not None and (type(duration) is not int or not 1<=duration<=28800):raise ValueError('Invalid pause')
                self.grants.pause(seconds=duration)
            else:self.grants.resume();self.grants.send('resume',surface='all',reason='physical_takeover')
        elif method == "shortcut":
            self.shortcut.set(command.get("enabled"))
        elif method == "startup":
            self.startup.set(command.get("enabled"))
        elif method == "browser.setup":
            bundled = command.get("bundled") is True
            extension = self.browser.setup(copy_path=bundled)
            if not bundled:
                if not Gio.AppInfo.launch_default_for_uri(
                        "https://chromewebstore.google.com/detail/machine-control/epejchbeajneooefnklikkfhbaeadkpc", None):
                    raise ValueError("Browser registered; could not open the Chrome Web Store")
            return {"ok": True, "extensionPath": extension}
        elif method == "permission":
            if command.get("permission") == "lockedUse":
                self.locked_use.setup(remove=command.get("remove") is True)
                self.changed()
                return {"ok": True}
            if not self.unlocked or self.grants.updating:
                raise ValueError("Stop access before changing sharing")
            self.portal.connect()
        elif method == "permission.disconnect":
            self.stop_access()
            self.portal.close()
        elif method == "prepare_update":
            if any(row.get('mode','off')!='off' for row in self.grants.view.get('surfaces',{}).values()):
                raise ValueError('Turn access Off before updating')
            self.stop_access('update_in_progress',preserve_startup=True);self.grants.updating=True
            self.portal.close()
        elif method == "cancel_update":
            self.grants.updating = False
        elif method == "prepare_exit":
            self.stop_access('operator_quit',preserve_startup=True)
        elif method == "quit":
            self.shutdown()
        else:
            raise ValueError("Unknown operator command")
        self.changed()
        return {"ok": True}

    def prepare_activity(self):
        if not self.unlocked or self.grants.updating or self.activity_setup:
            raise ValueError('Use the unlocked console before installing the activity observer')
        process=subprocess.Popen(['/usr/bin/pkexec','/usr/bin/python3','-I','-B',
            str(Path(__file__).with_name('activity-install.py')),'install'],stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        self.activity_setup=process;self.activity_setup_error=None
        def wait():
            error=None
            try:
                output,_=process.communicate(timeout=180)
                if process.returncode or len(output)>1024 or json.loads(output).get('installed') is not True:
                    error='Activity observer installation was not confirmed'
            except (OSError,ValueError,subprocess.TimeoutExpired):
                error='Activity observer installation was not confirmed'
                try:process.terminate()
                except (OSError,PermissionError):pass
                try:process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    try:process.kill()
                    except (OSError,PermissionError):pass
                    process.wait()  # Retain the physical slot through privileged exit.
            def finished():
                if self.activity_setup is process:
                    self.activity_setup=None;self.activity_setup_error=error
                    if not self.stopped:self.refresh_availability();self.changed()
                return False
            self.scheduler.post(finished)
        threading.Thread(target=wait,daemon=True,name='mc-activity-setup').start()
        self.changed()

    def discovery(self,request,covered=False):
        operation=request.get('operation')
        result=self.provider.envelope(request,operation)
        result.update(delivery='not_applicable',effect='not_applicable')
        if operation in ('status','grant.status'):
            # Older readers use the spread deployment keys; the common
            # projection is desktopState plus the nested deployment.
            covered=self.covered is not None and self.covered.active.is_set()
            result['data']={**self.grants.deployment(),'admission':self.grants.state(),
                'desktopState':self.desktop_state(),'deployment':self.common_deployment(),
                'browserWhileLocked':self.browser_while_locked_state(),
                'lockedUse':self.locked_use.state(),
                'desktopProduct':True,'ready':self.grants.ready,'sourceRevision':self.identity.get('sourceRevision'),
                'semanticState':'ready' if self.unlocked and (self.covered is None or covered) else 'unavailable',
                'captureState':'ready' if covered or self.portal.ready else 'unavailable',
                'inputState':'ready' if covered or self.provider.input_ready() else 'unavailable',
                'browser':self.browser.state(),'physicalActivity':self.activity_state(),
                'nativeNotice':self.notice_capability(),
                'admissionChannel':dict(schema='machine-control-admission-channel/v2',
                    ownerBinding='live_same_user_transport',callerAssurance='unverified_same_user')}
        else:
            result['data']=dict(provider='linux-desktop',profile='gnome_wayland',privilege='ordinary_user',
                operations=sorted(OBSERVE|CONTROL|BROWSER|{'browser.profiles','update.check','update.status'}),
                browser=self.browser.state(),capture=dict(route='user/linux.portal-pipewire',state=self.portal.state,scope='shared_screen'),
                input=dict(route='user/linux.portal-notify',authorization='portal_consent',coordinateSpace='portal_shared_screen'),
                physicalActivity=self.activity_state(),nativeNotice=self.notice_capability(),
                protectedDesktop=False,hostInterference='none',
                operatorProtection=dict(processTree=True,approvalPrompt='physical_input_and_gnome_shell_semantics_withheld_while_pending'))
            if covered:
                result['data'].update(
                    capture=dict(route='user/linux.gnome-covered-offscreen',state='ready',scope='covered_desktop'),
                    input=dict(route='user/linux.gnome-covered-virtual',authorization='covered_console_owner',
                               coordinateSpace='gnome_stage_logical'),
                    protectedDesktop=True)
        return result

    def handle(self,request,caller,complete,caller_pid=None):
        request['requestId']=request.get('requestId') or uuid.uuid4().hex
        operation=request.get('operation','')
        started=time.monotonic();finish=complete
        def complete(value):
            # The common client requires every v0 result to carry elapsedMs.
            value.setdefault('elapsedMs',int((time.monotonic()-started)*1000));finish(value)
        if operation in ('status','capabilities','grant.status'):
            complete(self.discovery(request));return
        if operation=='browser.profiles':self.browser.execute(request,complete);return
        if operation in ('update.check','update.status'):
            result=self.provider.envelope(request,operation);result['data']=self.updates.request(operation=='update.check');complete(result);return
        if operation=='grant.revoke':
            result=self.provider.envelope(request,operation);result['data']={**self.grants.deployment(),'revoked':False,'retained':'person_armed'};complete(result);return
        if operation=='grant.request':
            complete(self.provider.fail(request,operation,'legacy_grant_request_unsupported','Configure a surface mode and open one live task'));return
        result=self.provider.fail(request,operation,'control_session_required','Use one live surface task')
        surface='browser' if operation.startswith('browser.') else 'desktop'
        result['retrySafety']='safe_not_dispatched'
        result['data']=dict(requiredSurface=surface,requestOperation='control.open',
            controlSession=dict(schema='machine-control-admission/v2',surface=surface,profileSelection='exact'))
        complete(result)

    def dispatch(self,channel,request,fence,finish):
        operation=request['operation'];started=time.monotonic()
        def complete(value):
            value['generation']=self.grants.generation;value['elapsedMs']=int((time.monotonic()-started)*1000)
            refusal=self.grants.authorize(channel.label,fence['sessionId'],fence['resourceGenerations'],operation)
            if refusal:
                value.update(accepted=False,errorCode=refusal,uncertainty='interrupted_after_possible_dispatch',retrySafety='unsafe')
            if not self.journal.record(value):
                value.update(accepted=False,errorCode='audit_storage_unavailable',uncertainty='audit_result_not_persisted',retrySafety='unsafe')
            finish(value)
        if self.inhibit.is_set() or channel.authority():
            finish(self.provider.fail(request,operation,'owner_disconnected','Owner ended'));return
        if channel is self.covered_owner:
            task = self.covered
            deadline = time.monotonic() + 18
            def guarded():
                refusal = self.grants.authorize(channel.label,fence['sessionId'],fence['resourceGenerations'],operation)
                if (refusal or self.covered is not task or not task.permitted()
                        or time.monotonic() >= deadline):
                    finish(self.provider.fail(request,operation,refusal or 'locked_use_guard_failed',
                        'Covered Desktop preparation ended'))
                    return False
                if not task.active.is_set():
                    return True
                if not self.journal.begin(operation,request['requestId'],self.grants.generation,channel.pid):
                    finish(self.provider.fail(request,operation,'audit_storage_unavailable','Audit unavailable'))
                    return False
                if operation == 'capabilities':
                    try:task.require_active()
                    except UnlockRefused:
                        complete(self.provider.fail(request,operation,'locked_use_guard_failed','Cover ended'))
                    else:complete(self.discovery(request,covered=True))
                    return False
                self.provider_work(request,complete,channel,fence,covered=task)
                return False
            if guarded():self.scheduler.timer(100,guarded)
            return
        if not self.journal.begin(operation,request['requestId'],self.grants.generation,channel.pid):
            finish(self.provider.fail(request,operation,'audit_storage_unavailable','Audit unavailable'));return
        if operation=='capabilities':complete(self.discovery(request));return
        if operation.startswith('browser.'):
            def validate():
                return (channel.authority() or ('console_session_elsewhere' if self.grants.console_elsewhere else None)
                        or self.grants.authorize(channel.label,fence['sessionId'],fence['resourceGenerations'],operation))
            authority=dict(owner=channel.label,session=fence['sessionId'],profiles=channel.profiles,pid=channel.pid,
                validate=validate,alive=lambda:not channel.closed.is_set() and process_token(channel.pid)==channel.start)
            self.browser.execute(request,complete,authority);return
        # Fresh native session read before occupying the one provider slot.
        # Observation and Node ownership are revalidated before any effect.
        def observed(unlocked,locked,identity,elsewhere=False):
            self.apply_session(unlocked,locked,identity,elsewhere)
            refusal=channel.authority()
            if not refusal and self.grants.console_elsewhere:refusal='console_session_elsewhere'
            if not refusal:refusal=self.locked_desktop_refusal(channel)
            if not refusal and not unlocked:refusal='desktop_unavailable'
            refusal=refusal or self.grants.authorize(channel.label,fence['sessionId'],fence['resourceGenerations'],operation)
            if refusal:
                finish(self.provider.fail(request,operation,refusal,'Desktop owner unavailable'));return
            self.provider_work(request,complete,channel,fence)
        try:desktop_session.observe(self.portal.bus,observed)
        except GLib.Error:observed(False,False,None)

    def start_safety(self):
        environment=notice_environment.prepare(os.environ)
        self.safety = subprocess.Popen(["/usr/bin/python3", str(Path(__file__).with_name("notice.py"))],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=sys.stderr, env=environment)

        def write():
            while not self.stopped:
                with self.safety_condition:
                    self.safety_condition.wait_for(lambda: self.safety_state is not None or self.stopped)
                    value, self.safety_state = self.safety_state, None
                if self.stopped:
                    return
                try:
                    self.safety.stdin.write(encode(value))
                    self.safety.stdin.flush()
                except OSError:
                    return

        def read():
            try:
                while True:
                    value = read_frame(self.safety.stdout)
                    if value and value.get("method")=="stop":self.emergency_fence()
                    if value is None:
                        break
                    stops = self.stops
                    def intent(value=value, stops=stops):
                        method = value.get("method")
                        if method == "ready":
                            self.safety_available = True;self.safety_observed=time.monotonic()
                            self.monitor()
                        elif method == "alive":
                            self.notice_alive(value)
                        elif method in {"stop", "pause", "resume", "surface.pause", "surface.resume", "intent.approve", "intent.start", "intent.deny", "intent.defer", "intent.hold", "intent.postpone"}:
                            def act(overtaken):
                                try:self.perform(value, stops, overtaken)
                                except ValueError:pass
                            self.run_operator(value, act)
                        elif method == "settings":
                            subprocess.Popen([self.executable, "--instance", self.instance, "--settings"],
                                             stdout=subprocess.DEVNULL, stderr=sys.stderr)
                        return False
                    self.scheduler.post(intent)
            finally:
                self.safety.wait()
                def lost():
                    self.safety_available = False
                    self.stop_access("safety_unavailable",preserve_startup=True)
                    self.refresh_availability()
                    return False
                self.scheduler.post(lost)
        threading.Thread(target=write, daemon=True).start()
        threading.Thread(target=read, daemon=True).start()

    def notice_alive(self, value):
        now = time.monotonic()
        previous = (self.notice_healthy, self.notice_visible)
        self.safety_observed = now
        self.safety_available = value.get('available') is True
        self.notice_visible = value.get('visible') is True
        if (self.safety_available, self.notice_visible) != previous:
            self.refresh_availability()
            self.changed()
        self.cadence.observed()

    def accept_recovery(self):
        while not self.stopped:
            try:
                client, _ = self.recovery.accept()
            except OSError:
                return
            if not self.recovery_slots.acquire(blocking=False):
                client.close()
                continue
            threading.Thread(target=self.recovery_client, args=(client,), daemon=True).start()

    def recovery_client(self, client):
        try:
            _pid, uid, _gid = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != os.getuid():
                return
            client.settimeout(3)
            request = read_frame(SocketFrames(client))
            if not request or request.get("method") not in {"presentation", "presentation.status", "stop"}:
                return
            if request.get("method") == "stop":
                self.emergency_fence()
            event = threading.Event()
            reply = []
            cancelled = threading.Event()
            def run(_overtaken):
                if cancelled.is_set():
                    return
                try:
                    reply.append(self.operator(request))
                except Exception as error:
                    reply.append({"ok": False, "error": str(error)})
                event.set()
            self.scheduler.post(lambda: self.run_operator(request, run) or False)
            if event.wait(3):
                client.sendall(encode(reply[0]))
            else:
                cancelled.set()
        except (OSError, ValueError):
            pass
        finally:
            client.close()
            self.recovery_slots.release()

    def provider_work(self, request, finish, channel, fence, covered=None):
        operation = request["operation"]
        grant = self.grants.grant
        ticket = Ticket(self.grants.generation, grant["expires"] if grant else None)
        channel.ticket=ticket
        def authority():
            if channel.closed.is_set() or self.inhibit.is_set() or process_token(channel.pid)!=channel.start:
                raise Cancelled('Owner ended')
            value=self.policy.call(dict(method='access.authorize',owner=channel.label,fence=fence,operation=operation))
            if value.get('refusal'):raise Cancelled('Shared authority ended')
            if covered:covered.require_active()
            elif self.covered is not None:raise Cancelled('Covered Desktop is reserved')
        ticket.authority=authority
        ticket.request_id = request["requestId"]
        replied = False
        timer = None

        def completed(value, error):
            nonlocal replied
            if replied:
                return
            replied = True
            if channel.ticket is ticket:channel.ticket=None
            if timer:
                self.scheduler.remove(timer)
            stale = ticket.generation != self.grants.generation
            if error or stale or ticket.cancelled.is_set() or time.monotonic() >= ticket.deadline:
                observed = value
                value = self.provider.fail(request, operation, "operation_cancelled", "Work ended or authority changed")
                if observed:
                    value.update(actualRoute=observed.get("actualRoute", value["actualRoute"]),
                                 fidelity=observed.get("fidelity", value["fidelity"]))
                elif operation.startswith("input."):
                    value.update(actualRoute="user/linux.portal-notify", fidelity="foreground_input")
                if ticket.dispatched:
                    value.update(delivery="unknown", effect="unknown", uncertainty="cancelled_after_dispatch",
                                 retrySafety="unsafe_delivery_unknown")
            finish(value)

        def run(active):
            active.check()
            if self.provider.generation != active.generation:
                self.provider.generation = active.generation
                self.provider.snapshots.clear()
            self.provider.ticket = active
            self.provider.covered = covered
            self.portal.ticket = active
            try:
                if covered:
                    authority()
                return self.provider.handle(request)
            finally:
                self.provider.ticket = self.portal.ticket = None
                self.provider.covered = None

        if not self.work.submit(ticket, run, completed):
            if channel.ticket is ticket:channel.ticket=None
            finish(self.provider.fail(request, operation, "provider_busy", "Provider work is still running"))
            return

        def deadline():
            if not replied:
                ticket.cancelled.set()
                completed(None, Cancelled())
            return False
        timer = self.scheduler.timer(20000, deadline)

    def accept(self):
        while not self.stopped:
            try:
                client, _ = self.socket.accept()
            except OSError:
                break
            if not self.slots.acquire(blocking=False):
                client.close()
                continue
            threading.Thread(target=self.client, args=(client,), daemon=True).start()

    def client(self,client):
        channel=None;peer=None;event=threading.Event()
        try:
            pid,uid,_gid=struct.unpack('3i',client.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if uid!=os.getuid():return
            with self.client_lock:
                if self.stopped:return
                self.clients.add(client)
            start=process_token(pid)
            if start is None:return
            client.settimeout(3);reader=SocketFrames(client);request=read_frame(reader)
            if request is None:return
            if request.get('operation')=='browser.register':
                result=[]
                def register():
                    result.append(self.browser.register(client,pid));event.set();return False
                self.scheduler.post(register)
                if not event.wait(5) or not result or result[0] is None:return
                peer=result[0]
                while not self.stopped and not peer.closed.is_set():
                    # Disconnecting or stopping shuts the socket down, which ends this wait.
                    if not reader.buffer:select.select([client],[],[])
                    value=read_frame(reader,16*1024*1024)
                    if value is None:break
                    if not peer.inbound.acquire(timeout=1):break
                    self.scheduler.post(self.browser.message,client,value,peer.inbound.release)
                return
            if request.get('operation')=='control.open':
                channel=Channel(self,client,pid,start)
                self.scheduler.post(lambda:self.channels.add(channel) or False)
                while not self.stopped and not channel.closed.is_set():
                    if not channel.incoming.acquire(timeout=1):break
                    def delivered(value=request):
                        def serve():
                            try:channel.handle(value)
                            finally:channel.incoming.release()
                        self.cadence.fresh(serve)
                        return False
                    self.scheduler.post(delivered)
                    # Closing the channel or stopping shuts the socket down.
                    if not reader.buffer:select.select([client],[],[])
                    request=read_frame(reader)
                    if request is None:break
                return
            result=[]
            def complete(value):result.append(value);event.set()
            def serve():self.handle(request,'local process',complete,caller_pid=pid)
            self.scheduler.post(lambda:self.cadence.fresh(serve) or False)
            deadline=time.monotonic()+55
            while not event.wait(.1):
                if time.monotonic()>=deadline or select.select([client],[],[],0)[0]:return
            if result:client.sendall(encode(result[0]))
        except (OSError,ValueError,PolicyError):pass
        finally:
            if channel:channel.close()
            if peer:self.scheduler.post(self.browser.disconnect,client)
            with self.client_lock:self.clients.discard(client)
            client.close();self.slots.release()

    def operator_changed(self):
        """Wake a supervisor that asked for it; it then reads the state."""
        if self.operator_changes:
            try:self.write_operator(b'{"event":"changed"}\n')
            except (OSError, ValueError):pass

    def write_operator(self, frame):
        with self.operator_lock:
            self.operator_pipe.write(frame)

    def perform(self, command, stops, overtaken=False):
        """`stops` was read when the command arrived. A command that takes
        access away never waits, so it may overtake a waiting command, which
        must not undo it."""
        if command.get("method") not in READS and not at_once(command):
            if self.stops != stops:
                raise ValueError("Access was stopped before this command ran")
            if overtaken:
                raise ValueError("Access was paused or turned off before this command ran")
        return self.operator(command)

    def run_operator(self, command, act):
        """Run an operator command on the coordinator, waiting for fresh
        checks where it depends on them. `act(overtaken)` performs it."""
        if command.get("method") in READS and command.get("fresh") is not True:
            act(False)
        elif at_once(command):
            if withdraws(command):self.withdrawals += 1
            act(False);self.cadence.keep_fast()
        else:
            withdrawals = self.withdrawals
            def run():act(self.withdrawals != withdrawals)
            if command.get("method") == "access_startup_restore":self.run_restore(run)
            else:self.cadence.fresh(run)

    def restore_facts(self):
        """What decides whether startup access can be restored."""
        profiles = tuple(sorted(
            (row.get('profileId'), bool(row.get('connected')), bool(row.get('enabled')))
            for row in self.browser.profiles() if isinstance(row, dict)
        ))
        return (self.session_known, self.unlocked, self.locked, self.session_identity,
                self.notice_healthy, self.journal.health['available'], self.inhibit.is_set(),
                self.grants.updating, self.covered is not None, bool(self.locked_use.setup_process),
                profiles)

    def run_restore(self, act):
        """The supervisor repeats a restore at each of its polls until it
        succeeds. That is not use: a repeat neither prolongs the fast checks
        nor, until something it depends on has changed, starts them."""
        if not self.cadence.polling and self.restore_tried == self.restore_facts():
            act()  # Refused by operator(): the observations are idle ones.
            return
        def attempt():
            self.restore_tried = self.restore_facts()
            act()
        self.cadence.fresh(attempt, use=False)

    def current_operator_state(self):
        """The last published state. An idle coordinator publishes seldom, so
        ask it to publish again before the answer gets old. If it does not
        answer, the old state is returned with its true, growing age."""
        cached = self.operator_state
        if cached is not None and time.monotonic() - cached[0] > 1.5:
            if self.operator_refresh is None or self.operator_refresh.is_set():
                self.operator_refresh = done = threading.Event()
                def refresh():
                    try:self.publish_operator_state()
                    finally:done.set()
                    return False
                self.scheduler.post(refresh)
            self.operator_refresh.wait(.5)
            cached = self.operator_state
        return cached

    def operator_reader(self):
        while not self.stopped:
            try:
                command = read_frame(self.operator_pipe)
                if command and command.get("method")=="stop":self.emergency_fence()
                if command is None:
                    break
                polled = command.get("method") == "state" and command.get("fresh") is not True
                cached = self.current_operator_state() if polled else None
                # A reply built under an older generation is never served: the
                # supervisor would see its generation go backwards.
                if cached is not None and cached[2] == self.grants.generation:
                    published, prefix, _ = cached
                    age = int((time.monotonic() - published) * 1000)
                    self.write_operator(prefix + b',"stateAgeMs":%d,"stops":%d}}\n' % (age, self.stops))
                    continue
                complete = threading.Event()
                replies = []
                stops = self.stops

                def run(overtaken, command=command, replies=replies, complete=complete, stops=stops):
                    try:
                        reply = self.perform(command, stops, overtaken)
                    except Exception as error:
                        reply = {"ok": False, "error": str(error)}
                    reply["coordinatorGeneration"] = self.grants.generation
                    # The next status poll must not predate this command. A
                    # superseded status is rebuilt by the publish() this
                    # command's change already queued, never before replying.
                    if self.grants.status_current or not self.policy.alive:
                        self.publish_operator_state()
                    replies.append(reply)
                    complete.set()

                # A caller asking for fresh state gets it after fresh checks.
                self.scheduler.post(lambda command=command, run=run: self.run_operator(command, run) or False)
                complete.wait()
                self.write_operator(encode(replies[0]))
            except (ValueError, OSError):
                break
        self.scheduler.post(lambda: self.shutdown() or False)

    def shutdown(self):
        if self.stopped:
            return
        self.stopped = True
        self.inhibit.set()
        def close(name, action):
            try:action()
            except Exception:
                # Simultaneous process-family termination can end Node before
                # its Stop reply. No failed resource may strand the remaining
                # listeners, peers or children. Diagnostics carry no payload.
                try:self.journal.diagnostic('resident.cleanup',name)
                except Exception:pass
        if self.covered is not None:close('cover',self.covered.stop)
        close('cadence',self.cadence.stop)
        close('locked-use-setup',self.locked_use.cancel_setup.set)
        close('audit',lambda:self.journal.event('resident.stop'))
        close('work',self.work.stop)
        close('access',lambda:self.grants.stop('operator_disconnected',preserve_startup=True))
        close('policy',self.policy.stop)
        close('portal',self.portal.close)
        close('browser',self.browser.close)
        for channel in list(self.channels):close('channel',channel.close)
        close('media',self.portal.media_work.stop)
        def clients():
            # A reader that blocked before its channel or peer was recorded.
            with self.client_lock:
                for client in self.clients:
                    try:client.shutdown(socket.SHUT_RDWR)
                    except OSError:pass
        close('clients',clients)
        close('activity',self.activity.close)
        close('listener',self.socket.close)
        close('endpoint',lambda:self.endpoint.unlink(missing_ok=True))
        close('operator-listener',self.recovery.close)
        close('operator-endpoint',lambda:self.recovery_endpoint.unlink(missing_ok=True))
        close('presentation',self.presentation.close)
        def notice():
            with self.safety_condition:self.safety_condition.notify_all()
            if self.safety.poll() is None:self.safety.terminate()
            try:self.safety.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.safety.kill();self.safety.wait(timeout=1)
        close('notice',notice)
        close('operator-pipe',lambda:self.operator_pipe.stop())
        self.loop.quit()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--call", help="One agent request on stdin")
    args = parser.parse_args()
    if args.call:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(610)
            client.connect(args.call)
            client.sendall(encode(json.loads(sys.stdin.read())))
            with client.makefile("rb") as reader:
                sys.stdout.buffer.write(reader.read())
        return
    pipe = OperatorPipe(sys.stdin.fileno(), sys.stdout.fileno())
    hello = read_frame(pipe)
    if not hello or hello.get("method") != "hello" or hello.get("processId") != os.getppid():
        raise ValueError("Inherited operator handshake required")
    desktop = Desktop(os.getppid(), hello["executable"], hello.get("instance", "desktop"), hello.get("presentation"), pipe)
    for sig in [signal.SIGTERM, signal.SIGINT]:
        desktop.scheduler.signal(sig, lambda: desktop.shutdown() or False)
    threading.Thread(target=desktop.accept, daemon=True).start()
    reader = threading.Thread(target=desktop.operator_reader, daemon=True)
    reader.start()
    desktop.write_operator(encode({"ok": True}))
    # Only for a supervisor that asked: others expect one line per command.
    desktop.operator_changes = hello.get("changes") is True
    try:
        desktop.loop.run()
    finally:
        desktop.shutdown()
        # Bounded: a command the ended loop never ran leaves it waiting.
        reader.join(1)


if __name__ == "__main__":
    main()
