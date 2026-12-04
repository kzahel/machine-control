"""Native facts/projections over v2. Consent, queues and time live in Node."""
import json
import time
import uuid
from policy import PolicyError

SCHEMA='machine-control-admission/v2'
# Native refusals that end an owned intent with their own terminal reason
# rather than a caller-looking `cancelled` (shared core allowlist).
END_REASONS=frozenset({'audit_storage_unavailable','locked_use_guard_failed'})


class Access:
    def __init__(self,host,changed,diagnostic=None):
        self.host,self.changed=host,changed
        self.diagnostic=diagnostic
        self.policy_failure=None
        self.owners={};self.facts={};self.fingerprint=None
        self.generation=uuid.uuid4().hex
        self.desktop_consent=uuid.uuid4().hex
        self.updating=False;self.ready=False;self.locked=False;self.session=None
        self.browser_while_locked=False;self.browser_bound=False
        # Another login session holds the screen: consent pauses, never revokes.
        self.console_elsewhere=False
        self.view=self.offline()
        # Last full status projection. The coordinator refreshes it about once
        # a second (publish) and after each change, so presentation never waits.
        self.status=None;self.status_current=False

    def offline(self):
        value=dict(schema=SCHEMA,available=False,errorCode='control_policy_unavailable',
            noticeSeconds=10,revision=0,requests=[],active=0,
            surfaces={surface:dict(mode='off',ready=False,expired=False,pauses=[],profileIds=[],
                consentRemainingSeconds=0,noticeVisible=False) for surface in ('desktop','browser')})
        if self.policy_failure is not None:value['policyFailure']=self.policy_failure.copy()
        return value

    def observe(self,value):
        if not isinstance(value.get('surfaces'),dict):return value
        desktop=value['surfaces'].get('desktop',{})
        sessions=sorted(row['sessionId'] for row in value.get('requests',[]) if
                        'desktop' in row.get('surfaces',[]) and row.get('sessionId'))
        fingerprint=json.dumps(dict(mode=desktop.get('mode'),ready=desktop.get('ready'),
            expired=desktop.get('expired'),pauses=[(row.get('scope'),row.get('reason')) for row in desktop.get('pauses',[])],
            sessions=sessions),sort_keys=True)
        revision=self.view.get('revision')
        self.view=value
        desktop_changed=self.fingerprint!=fingerprint
        if 'experienceVersion' in value:self.status=value;self.status_current=True
        elif desktop_changed or revision!=value.get('revision'):self.status_current=False
        if desktop_changed:
            self.fingerprint=fingerprint;self.generation=uuid.uuid4().hex
        if desktop_changed or revision!=value.get('revision'):self.changed(desktop_changed)
        return value

    def send(self,method,**fields):
        value=self.call(method,**fields)
        if 'intentId' in value:
            self.call('query')
        return value

    def call(self,method,**fields):
        try:value=self.host.call(dict(method='access.'+method,**fields))
        except PolicyError as error:
            if method in ('query','state') and self.policy_failure is None:
                code=str(error)
                if code=='ipc_pending_capacity':reason=code
                elif code in ('ipc_reply_timeout','ipc_write_timeout'):reason='ipc_timeout'
                elif code in ('ipc_invalid_frame','ipc_invalid_json','ipc_invalid_event','ipc_unknown_reply'):reason='ipc_invalid_reply'
                elif code.startswith('ipc_') or code in ('resident_stopping','control_policy_unavailable'):reason='ipc_unavailable'
                else:reason='policy_refused'
                self.policy_failure=dict(stage=method,reason=reason)
                self.status_current=False
                if self.diagnostic:self.diagnostic('resident.admission.'+method,reason)
            raise
        if self.policy_failure is not None and self.policy_failure['stage']==method:
            self.policy_failure=None
        return self.observe(value)

    def state(self):
        if not self.host.alive:return self.offline()
        try:
            self.refresh()
            return self.send('state')
        except PolicyError:
            if self.policy_failure is not None:return self.offline()
            raise

    def snapshot(self):
        """The last full projection; the first call populates it directly."""
        if not self.host.alive or self.policy_failure is not None:return self.offline()
        return self.status if self.status is not None else self.state()

    def refresh(self):
        for owner,record in list(self.owners.items()):
            refusal=record['authority']()
            if refusal is not None:self.end(owner,refusal)
        return self.send('query')

    def end(self,owner,refusal):
        """End an owned intent, keeping a specific safety reason when the
        shared core accepts it; any other refusal ends as `cancelled`."""
        fields=dict(owner=owner,intentId=self.owners[owner]['intent'])
        if refusal in END_REASONS:fields['reason']=refusal
        self.send('cancel',**fields)

    def end_all(self,refusal):
        for owner in list(self.owners):self.end(owner,refusal)

    def fact(self,key,value):
        if self.facts.get(key)==value:return
        self.facts[key]=value
        if key=='input':self.send('input-ready',ready=value)
        else:self.send('ready',surface=key,ready=value[0],noticeVisible=value[1])

    def configure(self,surface,mode,duration,profiles=(),*,restoring=False):
        self.send('configure',surface=surface,configuration=dict(mode=mode,durationMs=duration,
            profileIds=list(profiles) if surface=='browser' else []),restoring=restoring)
        if surface=='desktop':self.desktop_consent=uuid.uuid4().hex

    def submit(self,owner,request,authority):
        self.send('open',owner=owner)
        try:
            value=self.send('submit',owner=owner,request=request)
            self.owners[owner]=dict(intent=value['intentId'],authority=authority)
            return value
        except BaseException:
            if self.host.alive:self.send('close',owner=owner)
            raise

    def inspect(self,owner,heartbeat=False):
        self.refresh()
        return self.send('inspect',owner=owner,intentId=self.owners[owner]['intent'],heartbeat=heartbeat)

    def accept(self,owner,generation):
        self.refresh()
        return self.send('accept',owner=owner,intentId=self.owners[owner]['intent'],offerGeneration=generation)

    def authorize(self,owner,session,generations,operation=None):
        if owner not in self.owners or not self.host.alive:return 'owner_disconnected'
        refusal=self.owners[owner]['authority']()
        if refusal:return refusal
        try:
            return self.send('authorize',owner=owner,fence=dict(intentId=self.owners[owner]['intent'],
                sessionId=session,resourceGenerations=generations),operation=operation).get('refusal')
        except PolicyError:return 'control_policy_unavailable'

    def cancel(self,owner):
        if owner in self.owners:self.send('cancel',owner=owner,intentId=self.owners[owner]['intent'])

    def close(self,owner):
        # Only owners that completed submit exist in the policy host; a refused
        # or already-closed channel has nothing to close there.
        if self.owners.pop(owner,None) is not None and self.host.alive:self.send('close',owner=owner)

    def stop(self,_reason='stopped',*,preserve_startup=False):
        if self.host.alive:self.send('stop',preserveStartup=preserve_startup)
        else:self.view=self.offline();self.generation=uuid.uuid4().hex;self.changed(True)

    def pause(self,surface='all',reason='manual',seconds=None):
        self.send('pause',surface=surface,reason=reason,milliseconds=None if seconds is None else seconds*1000)

    def resume(self,surface='all'):
        for reason in ('manual','operator_deferral'):
            self.send('resume',surface=surface,reason=reason)

    def input(self):
        for surface in ('desktop','browser'):self.send('input',surface=surface,kind='key')

    @property
    def grant(self):
        desktop=self.view.get('surfaces',{}).get('desktop',{})
        if desktop.get('mode','off')=='off' or desktop.get('expired'):return None
        remaining=desktop.get('consentRemainingSeconds')
        return dict(id=self.desktop_consent,scopes=['observe','control'],
            expires=None if remaining is None else time.monotonic()+remaining)

    @property
    def pending(self):
        return next((row for row in self.view.get('requests',[]) if row.get('state')=='waiting_for_approval'),None)
    @property
    def paused(self):return bool(self.view.get('surfaces',{}).get('desktop',{}).get('pauses'))
    @property
    def browser_only_while_locked(self):
        """Browser consent given on this console stays usable while it is locked."""
        browser=self.view.get('surfaces',{}).get('browser',{})
        return bool(self.locked and self.browser_while_locked and self.browser_bound and
                    browser.get('mode','off')!='off' and not browser.get('expired'))

    def availability(self):
        """Common Desktop availability: pauses plus readiness, as on macOS/Windows."""
        desktop=self.view.get('surfaces',{}).get('desktop')
        if not self.host.alive or not isinstance(desktop,dict):reasons=['control_policy_unavailable']
        else:
            reasons=sorted({row['reason'] for row in desktop.get('pauses',[]) if isinstance(row.get('reason'),str)}|
                           (set() if desktop.get('ready') else {'resource_unavailable'}))
        return dict(paused=bool(reasons),blockingReasons=reasons)

    def deployment(self):
        grant=self.grant
        projected=None if grant is None else dict(grantId=grant['id'],scopes=grant['scopes'],
            lifetime='until_stopped' if grant['expires'] is None else 'timed',
            remainingSeconds=None if grant['expires'] is None else max(0,grant['expires']-time.monotonic()),
            origin='person',binding='desktop_surface_consent_projection')
        # protectedOperations and the top-level grant/paused keys remain for
        # older readers; policy/availability/browserOnlyWhileLocked are common.
        return dict(policy=dict(grantMode='surface_modes',preset='workstation',protectedAdministration=False,
                protectedOperations=False),
            grant=projected,pendingRequest=None,armed=None,paused=self.paused,generation=self.generation,
            availability=self.availability(),browserOnlyWhileLocked=self.browser_only_while_locked,
            consoleElsewhere=self.console_elsewhere)
