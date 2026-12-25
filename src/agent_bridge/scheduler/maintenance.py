"""Fixed Windows maintenance transport. The supplied program comes from the checked client."""
import hashlib
import random
import re
import shlex
import subprocess
import time
from contextlib import contextmanager

from ..protocol.core import Fault, need

_pool = None


@contextmanager
def client(folder, mode):
    """One owner per Windows CLI. Discovery threads share the same small pool."""
    global _pool
    from . import ssh_pool
    need(_pool is None, 'maintenance_client_busy')
    _pool = ssh_pool.configured(folder, mode)
    try:
        yield
    finally:
        current, _pool = _pool, None
        if current:
            current.close()


def observation():
    return getattr(_pool.local, 'stats', None) if _pool else None


def sample_start(start, wall):
    sent = getattr(_pool.local, 'sent', None) if _pool else None
    if sent and sent[0] >= start and sent[1] >= wall:
        return sent[0], min(sent[1], wall + (sent[0]-start))
    return start, wall


def managed(alias, cid):
    from .ssh_pool import binding
    return _pool is not None and binding(alias, cid) in _pool.routes


# Only the selected container's membership and its ancestors are inspected. No
# cgroup paths, other containers, SSH diagnostics or host identifiers are returned.
HOST = r'''
import hashlib, json, os, re, subprocess, sys, time
from pathlib import Path

def read(path):
    with path.open('rb') as handle:
        raw = handle.read(262145)
    assert len(raw) <= 262144
    return raw.decode().strip()

def budget(ident, pid, docker_limit):
    stamp = int(time.time())
    assert docker_limit >= 0 and os.readlink('/proc/self/ns/cgroup') == 'cgroup:[4026531835]'
    mounts = [line.split(' - ', 1) for line in read(Path('/proc/self/mountinfo')).splitlines()]
    member = Path('/proc', pid, 'cgroup')
    original = read(member)
    groups = [line.split(':', 2) for line in original.splitlines()]
    legacy = any('memory' in row[1].split(',') for row in groups)
    paths = [path for _, controllers, path in groups
             if ('memory' in controllers.split(',') if legacy else not controllers)]
    path, = paths
    root, = [Path(left.split()[4]) for left, right in mounts if left.split()[3] == '/' and
             (right.startswith('cgroup ') and 'memory' in right.split()[2].split(',')
              if legacy else right.startswith('cgroup2 '))]
    assert root == Path('/sys/fs/cgroup/memory' if legacy else '/sys/fs/cgroup')
    group = Path(path)
    assert group.is_absolute() and '..' not in group.parts and group.name in (ident, 'docker-'+ident+'.scope')
    here = root / group.relative_to('/')
    assert here.resolve() == here and 2 <= len(group.parts) <= 65
    remaining = []
    levels = 0
    while here != root or legacy:
        raw = read(here / ('memory.limit_in_bytes' if legacy else 'memory.max'))
        used = int(read(here / ('memory.usage_in_bytes' if legacy else 'memory.current')))
        assert used >= 0
        if not legacy:
            high = read(here / 'memory.high')
            if high != 'max':
                remaining.append(max(0, int(high)-used))
        if raw != 'max' or legacy:
            limit = int(raw)
            assert limit >= 0
            if not legacy or limit < 2**60:
                remaining.append(max(0, limit-used))
        if not levels and docker_limit > 0:
            remaining.append(max(0, docker_limit-used))
        levels += 1
        if here == root:
            break
        here = here.parent
    assert levels and read(member) == original
    available, = [int(line.split()[1])*1024 for line in read(Path('/proc/meminfo')).splitlines()
                  if re.fullmatch(r'MemAvailable:\s+\d+\s+kB', line)]
    # The largest registered task requests 4 GiB. Charge double its request,
    # leave at least half of current system headroom outside this admission.
    ceiling = min([8192*1048576, available//2] + remaining)
    assert int(time.time()) - stamp in range(5)
    return dict(schema='bridge-host-scope/1', identity=expected, observed_at=stamp,
                valid_until=stamp+(5 if remaining else 60), memory_bytes=ceiling,
                levels=levels, version=1 if legacy else 2, finite=bool(remaining))

expected, program_sha, request_budget = sys.argv[1:]
assert re.fullmatch('[0-9a-f]{64}',expected) and request_budget in ('0','1')
program = sys.stdin.buffer.readline(16)
assert re.fullmatch(rb'[1-9][0-9]{0,5}\n',program)
size = int(program)
assert size <= 120000
program = sys.stdin.buffer.read(size)
assert len(program)==size and hashlib.sha256(program).hexdigest()==program_sha
payload = sys.stdin.buffer.read(720001)
assert len(payload)<=720000
query = subprocess.run(['/usr/bin/docker','container','inspect','--format',
                        '{{.Id}} {{.State.Running}} {{.State.Pid}} {{.HostConfig.Memory}}','wt_work'],
                       capture_output=True,timeout=8)
assert query.returncode==0
ident, running, pid, limit = query.stdout.decode().strip().split()
if not (re.fullmatch('[0-9a-f]{64}',ident) and running=='true' and int(pid)>1
        and hashlib.sha256(ident.encode()).hexdigest()==expected):
    sys.exit(82)
scope = None
if request_budget=='1':
    try:
        scope = budget(ident,pid,int(limit))
    except (OSError, AssertionError, IndexError, ValueError):
        pass
# Retain the original container ID through exec even if the name is rebound.
prefix = 'maintenance_scope='+repr(scope)+'\nmaintenance_identity='+repr(expected)+'\n'
q = subprocess.run(['/usr/bin/docker','exec','-i',ident,'/usr/bin/python3','-I','-B','-c',
                    prefix+program.decode()],input=payload,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
if q.returncode==84:
    sys.exit(84)
if q.returncode or len(q.stdout)>65536:
    sys.exit(83)
sys.stdout.buffer.write(q.stdout)
'''


def classify(stderr):
    """Return only fixed signals. Never persist paths, host details or key diagnostics."""
    raw = stderr.lower()
    if any(s in raw for s in (b'host key verification failed', b'host identification has changed',
                              b'permission denied', b'bad permissions', b'authentication failed')):
        return 'ssh_identity_rejected'
    if b'exceeded maxstartups' in raw or b'maxstartups exceeded' in raw:
        return 'ssh_maxstartups'
    if b'stdio forwarding failed' in raw or b'open failed: connect failed' in raw:
        return 'ssh_proxy_forward_failed'
    if b'kex_exchange_identification' in raw or b'banner exchange' in raw:
        if b'timed out' in raw:
            return 'ssh_banner_timeout'
        if b'connection closed' in raw or b'connection reset' in raw:
            return 'ssh_banner_closed'
    if b'timed out' in raw:
        return 'timeout'
    if b'connection closed' in raw or b'connection reset' in raw:
        return 'connection_closed'
    return 'connection_unavailable'


def invoke(alias, container_sha, program, payload, *, timeout, readonly, with_budget):
    raw = program.encode()
    identity = [container_sha, hashlib.sha256(raw).hexdigest(), '1' if with_budget else '0']
    data = str(len(raw)).encode() + b'\n' + raw + payload
    # OpenSSH only exposes the server's pre-authentication banner at debug level.
    # stderr is classified in memory and never included in a receipt or a log.
    args = ['C:/Windows/System32/OpenSSH/ssh.exe', '-vv', '-T', '-o', 'BatchMode=yes',
            '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no', '-o', 'ForwardAgent=no',
            '-o', 'ClearAllForwardings=yes', '-o', 'ConnectTimeout=8', alias]
    if _pool:
        from .ssh_pool import binding
        _pool.local.stats = None
        _pool.local.sent = None
        hops = _pool.routes.get(binding(alias, container_sha))
        if hops:
            return _pool.run(args, HOST, identity, data, timeout, readonly, classify, hops)
    args.append(shlex.join(['/usr/bin/python3', '-I', '-B', '-c', HOST, *identity]))
    start = time.monotonic()
    prior = None
    for attempt in range(2):
        remaining = timeout - (time.monotonic()-start) if attempt else timeout
        if remaining <= 0:
            raise TimeoutError()
        p = subprocess.run(args, input=data, capture_output=True, timeout=remaining)
        if p.returncode == 82:
            raise Fault('wrong_execution_container')
        if p.returncode == 84:
            raise Fault('host_capacity_unverified')
        if p.returncode == 255:
            reason = classify(p.stderr or b'')
            if not readonly:
                error = Fault('execution_transport_reconcile')
                error.transport_code = reason
                raise error
            if (not attempt and not p.stdout and time.monotonic()-start < 2
                    and reason in ('ssh_banner_closed', 'ssh_proxy_forward_failed', 'ssh_maxstartups')):
                prior = reason
                time.sleep(random.uniform(1.1, 1.8) if reason == 'ssh_maxstartups' else random.uniform(.5, 1))
                continue
            if reason == 'ssh_banner_timeout':
                from .completion import BannerTimeout
                raise BannerTimeout()
            if reason == 'timeout':
                raise TimeoutError()
            error = ConnectionError()
            error.transport_code = reason
            raise error
        need(p.returncode == 0 and len(p.stdout) <= 65536, 'execution_transport_reconcile')
        return p.stdout, prior
