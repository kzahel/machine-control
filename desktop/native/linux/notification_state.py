"""Native notification identity/actions only; all access policy stays in Node."""
import json
import os
import select
import uuid


class Notification:
    def __init__(self,owner,notify,close,emit,show):
        self.owner,self.notify,self.close,self.emit,self.show=owner,notify,close,emit,show
        self.identifier=0;self.binding=None;self.actions={};self.message=None
        self.dismissed=None;self.acted=False;self.opened=False;self.stopped=False;self.intent=None;self.state=None

    def update(self,binding,summary,body,choices,intent,state):
        binding=(binding,json.dumps(choices,sort_keys=True,separators=(',',':'),allow_nan=False))
        if binding!=self.binding:
            identifier=self.identifier;self.identifier=0
            if identifier:self.close(identifier)
            self.binding=binding;self.actions={('stop' if method=='stop' else uuid.uuid4().hex):(method,fields) for _,method,fields in choices}
            self.message=None;self.acted=False;self.opened=False;self.stopped=False;self.dismissed=None
        self.intent,self.state=intent,state
        if self.dismissed==binding:return
        message=(summary,body)
        if self.identifier and self.message==message:return
        actions=['default','Open task controls']
        for token,(label,_,_) in zip(self.actions,choices):actions.extend((token,label))
        identifier=self.notify(self.identifier,summary,body,actions)
        if type(identifier) is not int or identifier<=0 or self.identifier and identifier!=self.identifier:
            raise ValueError('Native notification identity changed')
        self.identifier=identifier;self.message=message

    def action(self,sender,identifier,key):
        if sender!=self.owner or not self.identifier or identifier!=self.identifier:return
        if key=='default':self.opened=True;self.show();return
        selected=self.actions.get(key)
        if selected is None:return
        # One decision per published binding. Late/double actions never replay.
        method,fields=selected
        if method=='panel.show':self.opened=True;self.show();return
        if method=='stop':
            if not self.stopped:self.stopped=True;self.emit(method,**fields)
            return
        if self.acted:return
        self.acted=True;self.emit(method,**fields)

    def closed(self,sender,identifier,reason):
        if sender!=self.owner or not self.identifier or identifier!=self.identifier:return
        self.identifier=0;self.message=None;self.dismissed=self.binding

    def acknowledged(self):
        # A deliberately dismissed notice was presented. Dismissal is no
        # permission decision and must not create a shared-resource deferral.
        return bool(self.identifier or self.binding is not None and self.dismissed==self.binding)

    def return_to_banner(self):
        # GNOME can close a notification when its Open action activates the
        # panel. Explicitly hiding that panel must restore native controls
        # before reporting it unmapped. Retire any old ID against late closes.
        identifier=self.identifier;self.identifier=0
        self.message=None;self.dismissed=None;self.opened=False
        if identifier:self.close(identifier)

    def withdraw(self):
        identifier=self.identifier
        self.identifier=0;self.binding=None;self.actions={};self.message=None
        self.dismissed=None;self.intent=None;self.state=None;self.acted=False;self.opened=False;self.stopped=False
        if identifier:self.close(identifier)


def primary_request(requests):
    # An imminent handoff must not hide behind another surface's Ask first
    # task. This selects presentation only; Node still owns every deadline.
    priority={'announcing':0,'waiting_for_approval':1,'active':2,'paused':3,
              'waiting_for_availability':4,'waiting_for_resource':5,'offered':6}
    return min(requests,key=lambda row:priority.get(row.get('state'),9)) if requests else None


def other_announcements(requests,selected):
    import math
    rows=[row for row in requests if row is not selected and row.get('state')=='announcing']
    lines=[]
    for row in rows[:2]:
        remaining=row.get('noticeRemainingSeconds')
        delay=str(math.ceil(remaining))+' seconds' if isinstance(remaining,(int,float)) else 'shortly'
        lines.append('Also starting '+', '.join(row.get('surfaces',[]))+' in '+delay+': '+row.get('reason',''))
    if len(rows)>2:lines.append(str(len(rows)-2)+' more tasks are starting. Open Settings for details.')
    return lines


def can_continue(row):
    reasons=row.get('blockingReasons',[])
    return row.get('state')=='paused' and bool(reasons) and set(reasons)<={'task_held','scheduled','physical_takeover'}


class Heartbeat:
    """Prove liveness repeatedly only while the resident is in use. Otherwise
    each status answers once; process exit is reported by the kernel."""
    def __init__(self,add,remove,beat):
        self.add,self.remove,self.beat=add,remove,beat
        self.timer=None
    def status(self,polling):
        if polling and self.timer is None:self.timer=self.add(500,self.tick)
        elif not polling and self.timer is not None:self.remove(self.timer);self.timer=None
        elif polling:return
        self.beat()
    def tick(self):
        self.beat();return True


def read_statuses(descriptor,stop,received):
    """Deliver each status line until end of input, an invalid line, or a byte
    on `stop`. Blocks without a timeout."""
    os.set_blocking(descriptor,False);buffer=bytearray()
    while stop not in select.select([descriptor,stop],[],[])[0]:
        try:chunk=os.read(descriptor,8192)
        except BlockingIOError:continue
        if not chunk:return
        buffer.extend(chunk)
        while b'\n' in buffer:
            line,_,remaining=buffer.partition(b'\n');buffer=bytearray(remaining)
            if len(line)>65535:return
            value=json.loads(line)
            if not isinstance(value,dict) or value.get('schema')!='machine-control-admission/v2':return
            received(value)
        if len(buffer)>65535:return
