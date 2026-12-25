"""Bounded JSON-line native/client transport; no authorization in framing."""
import json
import os
import select
from policy import decode

LIMIT=65536


def read_frame(stream,limit=LIMIT):
    body=stream.readline(limit+1)
    if not body:return None
    if len(body)>limit or not body.endswith(b'\n'):raise ValueError('frame_too_large')
    return decode(body)


def encode(value):
    return json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()+b'\n'


class SocketFrames:
    def __init__(self,client):self.receive=client.recv;self.buffer=bytearray()
    def readline(self,limit):
        while b'\n' not in self.buffer:
            if len(self.buffer)>=limit:raise ValueError('frame_too_large')
            chunk=self.receive(min(65536,limit-len(self.buffer)))
            if not chunk:return b''
            self.buffer.extend(chunk)
        line,_,self.buffer=self.buffer.partition(b'\n')
        if len(line)+1>limit:raise ValueError('frame_too_large')
        return bytes(line)+b'\n'


class OperatorPipe:
    """The supervisor's inherited pipes, read and written without sys.stdin or
    sys.stdout. A thread blocked in one of those holds its lock, and Python
    aborts when it exits meanwhile."""
    def __init__(self,reader,writer):
        self.reader,self.writer=reader,writer
        self.stopped,self.stopper=os.pipe()
        self.readline=SocketFrames(self).readline

    def recv(self,count):
        """Blocks until input or `stop`, which reads as the end of input."""
        if self.stopped in select.select([self.reader,self.stopped],[],[])[0]:return b''
        return os.read(self.reader,count)

    def write(self,frame):
        rest=memoryview(frame)
        while rest:rest=rest[os.write(self.writer,rest):]

    def stop(self):os.write(self.stopper,b'\0')
