"""Shared offline test helpers: cached product module loaders and byte-proxy fixture."""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
from types import SimpleNamespace

PROJECT = Path(__file__).resolve().parent.parent
SID = "01a1aaab-9df0-7f00-b89f-ea44e281133f"
OTHER = "01a1aaab-9df0-7f00-b89f-ea44e281133e"


def load_module(name: str, path: Path):
    """Load and cache a product module by synthetic name, adding PROJECT to sys.path once."""
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    if str(PROJECT) not in sys.path:
        sys.path.insert(0, str(PROJECT))
    loader = SourceFileLoader(name, str(path))
    module = module_from_spec(spec_from_loader(name, loader))
    sys.modules[name] = module
    try:
        loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def load_harness():
    return load_module("harness_runtime", PROJECT / "harness_runtime.py")


def load_cli():
    return load_module("harness_cli_under_test", PROJECT / "harness")


def load_library():
    return load_module("harness_library", PROJECT / "harness_library.py")


def load_api():
    return load_module("harness_api", PROJECT / "harness_api.py")


def load_proxy():
    return load_module("_harness_qualified_proxy", PROJECT / "harness_proxy.py")


PROXY_SERVER = r"""
import base64, hashlib, json, os, struct, sys, time
mode = MODE
assert sys.argv[1:] == ['app-server','proxy','--sock',SOCKET]
source = sys.stdin.buffer
sink = sys.stdout.buffer
header = b''
while not header.endswith(b'\r\n\r\n'):
    header += source.read(1)
if mode == 'timeout':
    time.sleep(5)
    sys.exit()
key = [line.split(b':',1)[1].strip() for line in header.split(b'\r\n') if line.lower().startswith(b'sec-websocket-key:')][0]
accept = base64.b64encode(hashlib.sha1(key+b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
if mode == 'badaccept': accept = b'wrong'
sink.write(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: '+accept+b'\r\n\r\n'); sink.flush()
def frame(op,payload,fin=True):
    n=len(payload)
    h=bytes([(128 if fin else 0)|op])
    h += bytes([n]) if n<126 else b'\x7e'+struct.pack('!H',n) if n<65536 else b'\x7f'+struct.pack('!Q',n)
    sink.write(h+payload); sink.flush()
def read():
    h=source.read(2)
    if not h: return None
    a,b=h
    assert b&128, 'client frames must be masked'
    n=b&127
    if n==126: n=struct.unpack('!H',source.read(2))[0]
    elif n==127:n=struct.unpack('!Q',source.read(8))[0]
    mask=source.read(4); data=source.read(n)
    return a&15,bytes(x^mask[i%4] for i,x in enumerate(data))
def send(v):frame(1,json.dumps(v).encode())
msg=json.loads(read()[1]); assert msg['method']=='initialize'
assert msg['params']['capabilities']['experimentalApi'] is True
send({'id':msg['id'],'result':{}})
assert json.loads(read()[1])['method']=='initialized'
msg=json.loads(read()[1])
if mode in ('control-large-history','control-status-history'):
    compacted=False
    observed=0
    requests=[]
    for _ in range(100):
        requests.append(msg)
        method=msg['method']; params=msg['params']
        if method=='thread/loaded/list':result={'data':['11111111-1111-4111-8111-111111111111']}
        elif method=='thread/read':result={'thread':{'id':params['threadId'],'turns':[],'status':{'type':'idle'}}}
        elif method=='thread/compact/start':
            assert not compacted
            compacted=True
            result={}
        elif method=='thread/turns/list':
            observed += int(compacted)
            new=observed>=3
            row={'id':'new' if new else 'old','status':'completed','completedAt':5,'items':[]}
            if params['itemsView']=='full':
                row['items']=[{'type':'contextCompaction','id':'compact'}] if new else [{'type':'agentMessage','text':'h'*4194305}]
            result={'data':[row]}
            if mode=='control-status-history':
                index=int(params.get('cursor','0'))
                target=index==8
                row={'id':'target' if target else 'unrelated-'+str(index),'status':'completed','completedAt':5,'items':[]}
                if params['itemsView']=='full':row['items']=[{'type':'contextCompaction','id':'compact'}] if target else [{'type':'agentMessage','text':'h'*4194305}]
                result={'data':[row],'nextCursor':str(index+1) if index<12 else None}
        else:raise AssertionError(method)
        with open(RECORD,'w') as out:json.dump(requests,out)
        send({'id':msg['id'],'result':result})
        next_frame=read()
        if next_frame is None:sys.exit()
        msg=json.loads(next_frame[1])
    raise AssertionError('request bound')
if mode.startswith('typed'):
    with open(RECORD,'w') as out:json.dump(msg,out)
    if mode=='typed-compact':
        send({'method':'item/completed','params':{'threadId':msg['params']['threadId'],'turnId':'turn','item':{'type':'contextCompaction','id':'compact','private':'never-return'}}})
        send({'method':'turn/completed','params':{'threadId':msg['params']['threadId'],'turn':{'id':'turn','status':'completed','items':[{'text':'private-native-content'}]}}})
    if mode=='typed-lost':sys.exit()
    if mode=='typed-error':send({'id':msg['id'],'error':{'code':-32600,'message':'private provider detail'}})
    elif mode=='typed-approval':
        send({'id':77,'method':'item/commandExecution/requestApproval','params':{}})
        extra=read()
        if extra:open(RECORD+'.reply','w').write(repr(extra))
    elif msg['method']=='turn/start':send({'id':msg['id'],'result':{'turn':{'id':'new-turn'}}})
    elif msg['method']=='turn/steer':send({'id':msg['id'],'result':{'turnId':msg['params']['expectedTurnId']}})
    elif msg['method']=='thread/resume':send({'id':msg['id'],'result':{'thread':{'id':msg['params']['threadId']}}})
    else:send({'id':msg['id'],'result':{}})
    sys.exit()
assert msg['method']=='thread/loaded/list'
if mode=='native':
    send({'id':77,'method':'item/commandExecution/requestApproval','params':{}})
    extra=read()
    if extra:open(RECORD,'w').write(repr(extra))
elif mode=='oversized':
    sink.write(b'\x81\x7f'+struct.pack('!Q',4194305));sink.flush()
elif mode=='binary':frame(2,b'{}')
elif mode=='continuation':frame(0,b'{}')
elif mode=='error':send({'id':msg['id'],'error':{'message':'private vendor detail'}})
elif mode=='eof':sys.exit()
elif mode=='fragment':
    payload=json.dumps({'id':msg['id'],'result':{'data':['exact-id'],'nextCursor':None}}).encode()
    frame(1,payload[:8],False);frame(9,b'ping')
    assert read()==(10,b'ping')
    frame(0,payload[8:])
elif mode=='notices':
    for i in range(129):send({'method':'notice','params':{}})
else:send({'id':msg['id'],'result':{'data':['exact-id'],'nextCursor':None}})
"""


class ProxyBudget:
    def __init__(self, seconds=2):
        self.end = time.monotonic() + seconds

    def left(self, maximum=None):
        remaining = self.end - time.monotonic()
        return min(remaining, maximum) if maximum is not None else remaining


class ByteProxyFixture:
    """Isolated dummy Unix socket + fake-codex WebSocket server for offline proxy checks."""

    def __init__(self):
        self.proxy = load_proxy()
        self.h = load_harness()
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="hp-")
        self.root = Path(self.tmp.name)
        self.record = self.root / "record"
        self.sockpath = self.root / "exact.sock"
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.bind(str(self.sockpath))

    def close(self):
        self.socket.close()
        self.tmp.cleanup()

    def client(self, mode="ok", seconds=2, endpoint=None):
        endpoint = endpoint if endpoint is not None else "unix://" + str(self.sockpath)
        path = self.root / "fake-codex"
        path.write_text(
            "#!"
            + os.sys.executable
            + "\n"
            + PROXY_SERVER.replace("MODE", repr(mode))
            .replace("RECORD", repr(str(self.record)))
            .replace("SOCKET", repr(endpoint[len("unix://") :]))
        )
        path.chmod(0o700)
        harness = self.h

        class H:
            check_name = staticmethod(harness.check_name)
            check_setting = staticmethod(harness.check_setting)
            HarnessError = harness.HarnessError

            def cli(self, vendor):
                assert vendor == "codex"
                return str(path)

        return self.proxy.CodexProxy(H(), ProxyBudget(seconds), endpoint)


class FakeCodexProxy:
    """Configurable context-manager double for harness_proxy.CodexProxy."""

    def __init__(
        self,
        *,
        on_close=None,
        on_request=None,
        on_resume=None,
        on_submit=None,
        on_start=None,
        on_set_name=None,
        on_update_settings=None,
        on_compact=None,
        cleanup="ok",
        endpoint_identity=None,
    ):
        self._on_close = on_close
        self._on_request = on_request
        self._on_resume = on_resume
        self._on_submit = on_submit
        self._on_start = on_start
        self._on_set_name = on_set_name
        self._on_update_settings = on_update_settings
        self._on_compact = on_compact
        self.cleanup = cleanup
        if endpoint_identity is not None:
            self.endpoint_identity = endpoint_identity

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self._on_close is not None:
            self._on_close(*args)

    def request(self, method, params):
        if self._on_request is None:
            raise AssertionError("unexpected native method: " + method)
        return self._on_request(method, params)

    def resume_existing(self, thread_id):
        if self._on_resume is None:
            raise AssertionError("unexpected resume_existing")
        return self._on_resume(thread_id)

    def submit_text(self, thread_id, prompt, *, expected_turn_id, client_message_id, before_send):
        if self._on_submit is None:
            raise AssertionError("unexpected submit_text")
        return self._on_submit(
            thread_id,
            prompt,
            expected_turn_id=expected_turn_id,
            client_message_id=client_message_id,
            before_send=before_send,
        )

    def start_thread(self, model, effort, cwd, *, before_send):
        if self._on_start is None:
            raise AssertionError("unexpected start_thread")
        return self._on_start(model, effort, cwd, before_send=before_send)

    def set_name(self, thread_id, name, *, before_send):
        if self._on_set_name is None:
            raise AssertionError("unexpected set_name")
        return self._on_set_name(thread_id, name, before_send=before_send)

    def update_settings(self, thread_id, values, *, before_send):
        if self._on_update_settings is None:
            raise AssertionError("unexpected update_settings")
        return self._on_update_settings(thread_id, values, before_send=before_send)

    def compact(self, thread_id, *, before_send):
        if self._on_compact is None:
            raise AssertionError("unexpected compact")
        return self._on_compact(thread_id, before_send=before_send)


def fake_proxy_module(factory=None, *, proxy_cls=None, validate_endpoint=None, **kwargs):
    """Build a SimpleNamespace matching harness_proxy with real ProxyUnavailable."""
    real = load_proxy()
    if proxy_cls is None:
        if factory is not None:
            proxy_cls = factory
        else:
            on_open = kwargs.pop("on_open", None)
            identity = kwargs.pop("endpoint_identity", None)

            class BoundProxy(FakeCodexProxy):
                def __init__(self, h, budget, endpoint):
                    if on_open is not None:
                        on_open(h, budget, endpoint)
                    super().__init__(**kwargs)

            if identity is not None:
                BoundProxy.endpoint_identity = identity
            proxy_cls = BoundProxy
    return SimpleNamespace(
        CodexProxy=proxy_cls,
        ProxyUnavailable=real.ProxyUnavailable,
        validate_endpoint=validate_endpoint or real.validate_endpoint,
    )
