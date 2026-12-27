#!/usr/bin/env python3
"""Read-only user-space GPU state observer. Standard library + system NVML only."""
import argparse
import collections
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import selectors
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import uuid

MAX_BYTES = 2 * 1024 * 1024
MAX_CLIENTS = 16
HISTORY_SIZE = 256


def encode(obj):
    raw = json.dumps(obj, separators=(',', ':'), allow_nan=False).encode() + b'\n'
    if len(raw) > MAX_BYTES:
        raise ValueError('response_limit')
    return raw


def private_dir(raw):
    p = Path(raw).absolute()
    if '..' in p.parts:
        raise ValueError('parent_path')
    for component in (*reversed(p.parents), p):
        if component.is_symlink():
            raise ValueError('symlink_directory')
    if not p.is_dir():
        raise ValueError('private_directory_required')
    st = p.stat()
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        raise ValueError('state_requires_owner_only_directory')
    return p


def socket_address(state):
    # The kernel releases this abstract socket when the service exits.
    return '\0gpu-observer-v1-' + str(os.getuid()) + '-' + hashlib.sha256(str(Path(state).absolute()).encode()).hexdigest()[:24]


def process_identity(pid, scope, boot_id):
    if scope != 'host':
        return dict(identity='nvml-pid-only', start_ticks=None)
    try:
        raw = Path('/proc', str(pid), 'stat').read_text()
        fields = raw[raw.rindex(')') + 2:].split()
        start = int(fields[19])
        return dict(identity=f'{boot_id}:{pid}:{start}', start_ticks=start)
    except (OSError, ValueError, IndexError):
        return dict(identity='nvml-pid-only', start_ticks=None)


class MemoryV2(C.Structure):
    _fields_ = [('version', C.c_uint), ('total', C.c_ulonglong),
                ('reserved', C.c_ulonglong), ('free', C.c_ulonglong), ('used', C.c_ulonglong)]


def device_memory(lib, handle):
    """Require a separate driver reservation. Never infer it from a legacy used count."""
    query = getattr(lib, 'nvmlDeviceGetMemoryInfo_v2', None)
    if query is None:
        raise ValueError('nvml_v2_memory_unavailable')
    memory = MemoryV2(version=C.sizeof(MemoryV2) | (2 << 24))
    rc = query(handle, C.byref(memory))
    if rc:
        raise RuntimeError(f'nvmlDeviceGetMemoryInfo_v2:nvml_rc={rc}')
    if not (0 < memory.total <= 2**60 and
            memory.used + memory.free + memory.reserved == memory.total):
        raise ValueError('nvml_v2_memory_inconsistent')
    return dict(total=memory.total, used=memory.used, free=memory.free,
                reserved=memory.reserved, source='nvml_v2')


def probe(scope):
    class Util(C.Structure):
        _fields_ = [('gpu', C.c_uint), ('memory', C.c_uint)]
    class Process(C.Structure):
        _fields_ = [('pid', C.c_uint), ('usedGpuMemory', C.c_ulonglong), ('gpuInstanceId', C.c_uint), ('computeInstanceId', C.c_uint)]
    lib = C.CDLL('libnvidia-ml.so.1')
    def call(name, *args):
        rc = getattr(lib, name)(*args)
        if rc:
            raise RuntimeError(f'{name}:nvml_rc={rc}')
    call('nvmlInit_v2')
    try:
        boot_id = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        count = C.c_uint(); call('nvmlDeviceGetCount_v2', C.byref(count))
        if count.value > 32:
            raise ValueError('gpu_count_limit')
        gpus = []
        for index in range(count.value):
            handle = C.c_void_p(); call('nvmlDeviceGetHandleByIndex_v2', C.c_uint(index), C.byref(handle))
            uid = C.create_string_buffer(96); name = C.create_string_buffer(128)
            call('nvmlDeviceGetUUID', handle, uid, C.c_uint(len(uid)))
            call('nvmlDeviceGetName', handle, name, C.c_uint(len(name)))
            util = Util(); errors = []; processes = {}
            try:
                mem = device_memory(lib, handle)
            except Exception as e:
                mem = None; errors.append(str(e))
            try:
                call('nvmlDeviceGetUtilizationRates', handle, C.byref(util)); utilization = util.gpu
            except Exception:
                utilization = None
            mig = C.c_uint(); pending = C.c_uint()
            mig_rc = lib.nvmlDeviceGetMigMode(handle, C.byref(mig), C.byref(pending)) if hasattr(lib, 'nvmlDeviceGetMigMode') else 3
            if mig_rc not in (0, 3) or (mig_rc == 0 and mig.value != 0):
                errors.append('MIG_or_partition_scope_requires_adapter')
            for kind, symbol in [('compute', 'nvmlDeviceGetComputeRunningProcesses_v2'), ('graphics', 'nvmlDeviceGetGraphicsRunningProcesses_v2')]:
                try:
                    n = C.c_uint(256); array = (Process * 256)()
                    call(symbol, handle, C.byref(n), array)
                    if n.value > 256:
                        raise ValueError('process_count_limit')
                    for row in array[:n.value]:
                        pid = int(row.pid)
                        item = processes.setdefault(pid, dict(pid=pid, **process_identity(pid, scope, boot_id), kinds=[], used_memory_bytes=None))
                        item['kinds'].append(kind)
                        value = int(row.usedGpuMemory)
                        if value != 2**64-1:
                            item['used_memory_bytes'] = max(item['used_memory_bytes'] or 0, value)
                except Exception as e:
                    errors.append(str(e))
            gpus.append(dict(index=index, uuid=uid.value.decode(), name=name.value.decode(), memory=mem, utilization_pct=utilization,
                             processes=sorted(processes.values(), key=lambda x:x['pid']), errors=errors, mig_mode=mig.value if mig_rc == 0 else None))
        return dict(ok=True, scope=scope, boot_id=boot_id, gpus=gpus, observed_at=time.time())
    finally:
        lib.nvmlShutdown()


def validate_sample(d):
    if not isinstance(d, dict) or not isinstance(d.get('ok'), bool):
        raise ValueError('sample_schema')
    if d['ok']:
        gs = d.get('gpus')
        if not isinstance(gs, list) or len(gs) > 32 or len({g['uuid'] for g in gs}) != len(gs):
            raise ValueError('gpu_schema')
        for g in gs:
            if len(g['processes']) > 256 or not isinstance(g['errors'], list):
                raise ValueError('process_schema')
    encode(d)
    return d


class State:
    def __init__(self, node, scope, history=()):
        self.node = node; self.scope = scope; self.epoch = uuid.uuid4().hex; self.version = 0
        self.history = collections.deque(history, maxlen=HISTORY_SIZE)
        self.episodes = {}; self.sample = dict(ok=False, error='not_sampled', gpus=[])
        self.last_mono = None; self.signature = None; self.samples = 0; self.probe_ms = None
    def update(self, sample, mono, wall, probe_ms):
        self.samples += 1; self.sample = validate_sample(sample); self.last_mono = mono; self.probe_ms = probe_ms
        current = {}
        if sample['ok']:
            for gpu in sample['gpus']:
                for proc in gpu['processes']:
                    key = (sample.get('boot_id'), gpu['uuid'], proc['pid'], proc['identity'])
                    old = self.episodes.get(key)
                    used = proc['used_memory_bytes']
                    row = dict(old) if old else dict(gpu_uuid=gpu['uuid'], pid=proc['pid'], identity=proc['identity'], first_seen=wall,
                                                   last_seen=wall, samples=0, min_memory_bytes=used, max_memory_bytes=used,
                                                   start_time_known=False)
                    row['last_seen'] = wall; row['samples'] += 1
                    if used is not None:
                        row['min_memory_bytes'] = min(used, row['min_memory_bytes']) if row['min_memory_bytes'] is not None else used
                        row['max_memory_bytes'] = max(used, row['max_memory_bytes']) if row['max_memory_bytes'] is not None else used
                    current[key] = row
        # Query failure closes observation, not GPU use; never infer a release across a gap.
        for key, old in self.episodes.items():
            if key not in current:
                g = next((g for g in sample.get('gpus', []) if g['uuid'] == old['gpu_uuid']), None)
                ended = dict(old, observed_end=wall, end_reason='absent_at_next_sample' if sample['ok'] and g is not None and not g['errors'] else 'observation_gap')
                self.history.append(ended)
        self.episodes = current
        sig = json.dumps([(g['uuid'], [(p['pid'], p['identity']) for p in g['processes']], g['errors'],
                           None if g['memory'] is None else g['memory']['used']//(256*1024**2)) for g in sample.get('gpus', [])], sort_keys=True) if sample['ok'] else str(sample.get('error'))
        if sig != self.signature:
            self.signature = sig; self.version += 1
    def snapshot(self, active=False, include_history=False):
        age = None if self.last_mono is None else max(0, time.monotonic()-self.last_mono)
        stale = age is None or age > 90 or not self.sample['ok']
        gpus = []
        for original in self.sample.get('gpus', []):
            gpu = dict(original); memory = gpu['memory']
            gpu['state'] = ('unknown' if stale or gpu['errors'] or memory is None or gpu['utilization_pct'] is None
                            else 'occupied' if gpu['processes'] else
                            'memory_in_use' if memory['used'] > 512*1024**2 else 'idle_candidate')
            gpus.append(gpu)
        result = dict(schema='gpu-observer/1', node=self.node, epoch=self.epoch, version=self.version, scope=self.scope,
                      observation_scope='NVML-visible devices; container visibility may be partial' if self.scope=='container' else 'host NVML devices',
                      observed_at=self.sample.get('observed_at'), age_seconds=age, stale=stale, gpus=gpus,
                      error=self.sample.get('error'), active_waiter=active, samples=self.samples, last_probe_ms=self.probe_ms,
                      policy=dict(idle_candidate_is_reservation=False, task_dispatch=False),
                      fresh_for_seconds=max(0,90-(age or 0)) if not stale else 0,
                      history_count=len(self.history), active_episode_count=len(self.episodes))
        if include_history:
            result.update(history=list(self.history), active_episodes=list(self.episodes.values())[:256], active_episodes_truncated=len(self.episodes)>256)
        return result


def request_valid(d):
    if not isinstance(d,dict) or d.get('op') not in ('snapshot','wait'):
        raise ValueError('operation_not_allowed')
    if set(d)-{'op','epoch','after','timeout','history'}:raise ValueError('unknown_fields')
    if type(d.get('history',False)) is not bool:raise ValueError('history_boolean')
    if d['op'] == 'snapshot' and set(d) - {'op', 'history'}:
        raise ValueError('invalid_snapshot_fields')
    if d['op']=='wait':
        if type(d.get('after')) is not int or not 0<=d['after']<=2**63-1:raise ValueError('invalid_cursor')
        if not isinstance(d.get('epoch'),str) or len(d['epoch'])>64:raise ValueError('invalid_epoch')
        if type(d.get('timeout',55)) not in (int,float) or not 1<=d.get('timeout',55)<=60:raise ValueError('invalid_timeout')
    return d


def serve(args):
    os.nice(10)
    state_dir=private_dir(args.state)
    state=State(args.node,args.scope); selector=selectors.DefaultSelector()
    server=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);server.setblocking(False)
    server.bind(socket_address(state_dir));server.listen(MAX_CLIENTS);selector.register(server,selectors.EVENT_READ,'listener')
    clients={}; mailbox=queue.Queue(maxsize=1); collecting=False; next_sample=0.; stopping=False
    def stop(*unused):
        nonlocal stopping
        stopping=True
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    def collect():
        start=time.monotonic()
        try:
            env={k:v for k,v in os.environ.items() if k not in ('LD_PRELOAD','PYTHONPATH','PYTHONHOME')}
            cp=subprocess.run([sys.executable,'-I','-B',str(Path(__file__).resolve()),'probe','--scope',args.scope],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=8,env=env)
            if len(cp.stdout)>MAX_BYTES:raise RuntimeError('probe_response_limit')
            sample=validate_sample(json.loads(cp.stdout))
        except Exception as e:sample=dict(ok=False,error=type(e).__name__+':'+str(e)[:160],gpus=[],observed_at=time.time())
        mailbox.put((sample,(time.monotonic()-start)*1000))
    def close(sock):
        selector.unregister(sock);clients.pop(sock,None);sock.close()
    try:
        while not stopping:
            now=time.monotonic()
            if not mailbox.empty():
                sample,ms=mailbox.get_nowait();state.update(sample,now,time.time(),ms);collecting=False
                active=any(c.get('request',{}).get('op')=='wait' for c in clients.values())
                next_sample=now+(args.active_interval if active else args.idle_interval)
            active=any(c.get('request',{}).get('op')=='wait' for c in clients.values())
            if active and state.last_mono is not None:next_sample=min(next_sample,state.last_mono+args.active_interval)
            if not collecting and now>=next_sample:
                collecting=True;threading.Thread(target=collect,daemon=True).start()
            for sock,c in list(clients.items()):
                req=c.get('request')
                ready=req is not None and (req['op']=='snapshot' or req['epoch']!=state.epoch or req['after']!=state.version or now>=c['deadline'])
                if ready and 'out' not in c:
                    c['out']=encode(state.snapshot(active,req.get('history',False)));c['deadline']=now+5
                    selector.modify(sock,selectors.EVENT_WRITE,c)
                elif now>=c['deadline'] and (req is None or 'out' in c):close(sock)
            for key,mask in selector.select(timeout=0.5):
                sock=key.fileobj
                if key.data=='listener':
                    peer,_=server.accept();peer.setblocking(False)
                    _,uid,_=struct.unpack('3i',peer.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                    if uid!=os.getuid() or len(clients)>=MAX_CLIENTS:peer.close();continue
                    c=dict(buf=b'',deadline=time.monotonic()+3);clients[peer]=c;selector.register(peer,selectors.EVENT_READ,c);continue
                c=clients.get(sock)
                if c is None:continue
                try:
                    if mask&selectors.EVENT_WRITE:
                        sent=sock.send(c['out']);c['out']=c['out'][sent:]
                        if not c['out']:close(sock)
                    elif mask&selectors.EVENT_READ:
                        data=sock.recv(2049)
                        if not data:close(sock);continue
                        c['buf']+=data
                        if len(c['buf'])>2048 or 'request' in c:close(sock);continue
                        if b'\n' in c['buf']:
                            req=request_valid(json.loads(c['buf']));c['request']=req;c['deadline']=time.monotonic()+req.get('timeout',55)
                except (OSError, ValueError, KeyError, TypeError, RecursionError):
                    if sock in clients:close(sock)
    finally:
        for sock in list(clients):close(sock)
        selector.close();server.close()
    return 0


def rpc(state,request):
    sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);sock.settimeout(request.get('timeout',5)+5)
    try:
        sock.connect(socket_address(private_dir(state)))
        _, uid, _ = struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid != os.getuid():
            raise ValueError('observer_uid_mismatch')
        sock.sendall(encode(request_valid(request)))
        out = b''
        while b'\n' not in out:
            block=sock.recv(65536)
            if not block:break
            out+=block
            if len(out)>MAX_BYTES:raise ValueError('response_limit')
        return json.loads(out)
    finally:sock.close()


def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest='command',required=True)
    pp=sub.add_parser('probe');pp.add_argument('--scope',choices=['host','container'],default='container')
    once = sub.add_parser('once', help='Print one Observer v1 snapshot and exit')
    once.add_argument('--node', required=True)
    once.add_argument('--scope', choices=['host','container'], default='container')
    for name in ('serve','snapshot','wait','watch'):
        s=sub.add_parser(name);s.add_argument('--state',required=True)
        if name=='serve':
            s.add_argument('--node',required=True);s.add_argument('--scope',choices=['host','container'],default='container')
            s.add_argument('--idle-interval',type=float,default=30);s.add_argument('--active-interval',type=float,default=5)
        else:
            s.add_argument('--history',action='store_true')
            if name=='wait':s.add_argument('--epoch',required=True);s.add_argument('--after',type=int,required=True);s.add_argument('--timeout',type=float,default=55)
            if name=='watch':s.add_argument('--duration',type=float,default=300)
    a=p.parse_args()
    if sys.platform != 'linux':
        raise ValueError('linux_observer_required')
    if a.command in ('probe','serve','once') and a.scope=='host' and (Path('/.dockerenv').exists() or Path('/run/.containerenv').exists()):
        raise ValueError('host_scope_requested_inside_container')
    if a.command == 'once':
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', a.node):
            raise ValueError('invalid_node')
        state = State(a.node, a.scope)
        start = time.monotonic()
        sample = probe(a.scope)
        state.update(sample, time.monotonic(), time.time(), (time.monotonic() - start) * 1000)
        sys.stdout.buffer.write(encode(state.snapshot()))
        return 0
    if a.command=='probe':
        try:r=probe(a.scope)
        except Exception as e:r=dict(ok=False,error=type(e).__name__+':'+str(e)[:160],gpus=[],observed_at=time.time())
        print(encode(r).decode(),end='');return 0 if r['ok'] else 2
    if a.command=='serve':
        if not 5<=a.active_interval<=a.idle_interval<=300 or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', a.node):raise ValueError('invalid_configuration')
        return serve(a)
    if a.command=='watch':
        if not 1<=a.duration<=3600:raise ValueError('duration_1_to_3600')
        end=time.monotonic()+a.duration;last=None
        while time.monotonic()<end:
            req={'op':'snapshot'} if last is None else dict(op='wait',epoch=last['epoch'],after=last['version'],timeout=max(1,min(55,end-time.monotonic())))
            current=rpc(a.state,req)
            print(encode(current).decode(),end='',flush=True)
            last=current
        return 0
    req=dict(op=a.command,history=a.history)
    if a.command=='wait':req.update(epoch=a.epoch,after=a.after,timeout=a.timeout)
    request_valid(req);print(encode(rpc(a.state,req)).decode(),end='');return 0

if __name__=='__main__':
    try:sys.exit(main())
    except Exception as e:print(json.dumps({'ok':False,'error':type(e).__name__+':'+str(e)[:200]}));sys.exit(2)
