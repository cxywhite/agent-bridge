"""One CLI lifetime, exact-program read sessions, and a shared Windows handshake gate."""
from contextlib import contextmanager
import os
import random
import re
import shlex
import subprocess
import threading
import time

from ..protocol.core import FileLock, Fault, digest, encoded, need, read_json, safe_path

# OpenSSH for Windows need not support ControlMaster. No local listener or
# credentials here. Every frame runs the original host checks in a fresh child.
READY = b'bridge-maintenance/1\n'
SERVER = r'''
import hashlib, signal, subprocess, sys
assert __debug__ and sys.flags.isolated and sys.dont_write_bytecode
stream = sys.stdin.buffer
out = sys.stdout.buffer
out.write(b'bridge-maintenance/1\n')
out.flush()
for seq in range(16):
    signal.alarm(12)
    header = stream.readline(100)
    if not header:
        break
    number, size, checksum = header.split()
    assert header.endswith(b'\n') and int(number)==seq and 0<int(size)<=840008
    frame = stream.read(int(size))
    signal.alarm(0)
    assert len(frame)==int(size) and hashlib.sha256(frame).hexdigest().encode()==checksum
    result = subprocess.run(['/usr/bin/python3','-I','-B','-c',HOST,*sys.argv[1:]],
                            input=frame, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=40)
    assert len(result.stdout)<=65536
    out.write(('%d %d %d\n'%(seq,result.returncode,len(result.stdout))).encode()+result.stdout)
    out.flush()
    if result.returncode:
        break
'''
ONCE = "import sys\nsys.stdout.buffer.write(b'bridge-maintenance/1\\n')\nsys.stdout.buffer.flush()\n"


def remaining(deadline):
    budget = deadline-time.monotonic()
    if budget <= 0:
        raise TimeoutError()
    return budget


def binding(alias, cid):
    return digest(encoded([alias, cid]))


def failure_hop(stderr, hops):
    """Only label explicit rejections with a consistent, observable handshake sequence."""
    s = stderr.lower()
    if b'exceeded maxstartups' not in s and b'maxstartups exceeded' not in s:
        return 'unknown'
    auth = s.count(b'authenticated to ')
    versions = s.count(b'remote protocol version ')
    proxy = b'proxyjump' in s and b'executing proxy command' in s
    if hops == 2 and proxy:
        if auth == versions == 0:
            return 'gateway'
        if auth == versions == 1:
            return 'destination'
    if hops == 1 and not proxy and auth == versions == 0:
        return 'direct'
    return 'unknown'


@contextmanager
def gate(folder, deadline):
    lock = FileLock(folder / 'handshake.lock')
    while True:
        remaining(deadline)
        try:
            lock.__enter__()
            break
        except Fault as exc:
            if str(exc) != 'already_running':
                raise
            time.sleep(min(.05, remaining(deadline)))
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


class Session:
    """Own a single SSH child. stdout is framed only for read-only requests."""
    def __init__(self, args, deadline):
        self.started = self.last = time.monotonic()
        self.seq = 0
        self.stderr = bytearray()
        remaining(deadline)
        self.child = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE,
                                      creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.reader = threading.Thread(target=self.drain, daemon=True)
        self.reader.start()

    def drain(self):
        with self.child.stderr as stream:
            while chunk := stream.read1(4096):
                self.stderr.extend(chunk)
                if len(self.stderr) > 65536:
                    del self.stderr[:-65536]

    def live(self):
        now = time.monotonic()
        return (self.child.poll() is None and self.seq < 16 and now-self.started < 60
                and now-self.last < 8)

    @contextmanager
    def bounded(self, deadline):
        # Terminate only the SSH child created here. Never signal the remote task.
        timer = threading.Timer(remaining(deadline), self.child.terminate)
        timer.daemon = True
        timer.start()
        try:
            yield
        finally:
            timer.cancel()
            timer.join()
            remaining(deadline)

    def open(self, deadline):
        with self.bounded(deadline):
            return self.child.stdout.readline(64) == READY

    def request(self, data, deadline, readonly):
        p = self.child
        with self.bounded(deadline):
            if not readonly:
                p.stdin.write(data)
                p.stdin.close()
                raw = p.stdout.read(65537)
                need(len(raw) <= 65536, 'execution_transport_reconcile')
                return p.wait(timeout=remaining(deadline)), raw
            header = f'{self.seq} {len(data)} {digest(data)}\n'.encode()
            p.stdin.write(header + data)
            p.stdin.flush()
            line = p.stdout.readline(64)
            if not line:
                raise ConnectionError()
            need(re.fullmatch(rb'[0-9]+ [0-9]+ [0-9]+\n', line), 'invalid_ssh_reply')
            seq, code, size = map(int, line.split())
            need(seq == self.seq and size <= 65536, 'invalid_ssh_reply')
            raw = p.stdout.read(size)
            need(len(raw) == size, 'incomplete_ssh_reply')
            self.seq += 1
            self.last = time.monotonic()
            return code, raw

    def close(self):
        p = self.child
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(timeout=.5)
        except subprocess.TimeoutExpired:
            p.terminate()
            try:
                p.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        p.stdout.close()
        self.reader.join(.25)


class Pool:
    def __init__(self, folder, routes):
        self.folder = safe_path(folder)
        self.routes = routes
        self.guard = threading.Lock()
        self.sessions = {}
        self.local = threading.local()

    def close(self):
        with self.guard:
            for session in self.sessions.values():
                session.close()
            self.sessions.clear()

    def history(self, result=None):
        """Called under the cross-process gate. Only append bounded, anonymous events."""
        path = safe_path(self.folder/'handshakes.jsonl')
        cap = 256 * 1024
        if result is not None:
            raw = encoded(result) + b'\n'
            with path.open('ab') as f:
                if f.tell() + len(raw) <= cap:
                    f.write(raw)
            return
        if not path.exists():
            return 0
        from ..protocol.core import strict_json_loads
        with path.open('rb') as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size-2048))
            lines = f.read(2048).splitlines()
        count = 0
        for line in reversed(lines[-4:]):
            try:
                event = strict_json_loads(line)
                if event['result'] != 'ssh_maxstartups' or not 0 <= time.time()-event['at'] < 30:
                    break
                count += 1
            except (ValueError, TypeError, KeyError, Fault):
                break
        return count

    def connect(self, args, hops, deadline, readonly, classify, stats):
        for attempt in range(2):
            queued = time.monotonic()
            with gate(self.folder, deadline):
                pressure = self.history()
                if pressure or attempt:
                    delay = random.uniform(.6, 1) * 2**min(pressure, 2)
                    if delay >= remaining(deadline):
                        raise TimeoutError()
                    time.sleep(delay)
                start = time.monotonic()
                stats['gate_ms'] += round((start-queued)*1000)
                stats['attempts'] += 1
                session = Session(args, deadline)
                try:
                    ready = session.open(min(deadline, start+18))
                    if not ready:
                        session.close()
                    reason = 'ok' if ready else classify(session.stderr)
                    hop = 'unknown' if ready else failure_hop(session.stderr, hops)
                    elapsed = round((time.monotonic()-start)*1000)
                    stats['handshake_ms'] += elapsed
                    # Rounding up can put a rejection ahead of the next retry's clock.
                    self.history(dict(at=time.time(), result=reason, hop=hop, ms=elapsed))
                    if ready:
                        return session
                except BaseException:
                    session.close()
                    raise
                stats.update(failure_hop=hop, failure=reason)
                if (not readonly or attempt or reason not in
                        ('ssh_maxstartups', 'ssh_banner_closed', 'ssh_proxy_forward_failed')):
                    error = ConnectionError() if readonly else Fault('execution_transport_reconcile')
                    if readonly and reason == 'ssh_banner_timeout':
                        from .completion import BannerTimeout
                        error = BannerTimeout()
                    elif readonly and reason == 'timeout':
                        error = TimeoutError()
                    error.transport_code = reason
                    error.failure_hop = hop
                    raise error

    def run(self, prefix, host, identity, data, timeout, readonly, classify, hops):
        deadline = time.monotonic()+timeout
        need(0 < len(data) <= 840008, 'invalid_maintenance_frame')
        key = tuple(prefix), tuple(identity), digest(host.encode())
        program = 'HOST='+repr(host)+'\n'+SERVER if readonly else ONCE+host
        args = [*prefix, shlex.join(['/usr/bin/python3', '-I', '-B', '-c', program, *identity])]
        stats = dict(attempts=0, reused=False, gate_ms=0, handshake_ms=0, submission_retried=False)
        self.local.stats = stats
        with self.guard:
            session = self.sessions.pop(key, None) if readonly else None
        try:
            if session and not session.live():
                session.close()
                session = None
            if session:
                stats['reused'] = True
            else:
                session = self.connect(args, hops, deadline, readonly, classify, stats)
            # No request bytes have been sent before this point. Record both
            # clocks locally so the peer cannot advance a sample's expiry.
            self.local.sent = (time.monotonic(), time.time())
            code, raw = session.request(data, deadline, readonly)
            stats["request_ms"] = round((time.monotonic()-self.local.sent[0])*1000)
            if code == 82:
                raise Fault('wrong_execution_container')
            if code == 84:
                raise Fault('host_capacity_unverified')
            need(code == 0, 'execution_transport_reconcile')
            if readonly and session.live():
                with self.guard:
                    if key not in self.sessions and len(self.sessions) < 4:
                        self.sessions[key] = session
                        session = None
            return raw, stats.get('failure')
        finally:
            if session:
                session.close()


def configured(folder, mode):
    if mode == 'original' or (folder/'disabled.json').exists():
        return None
    enabled = folder/'enabled.json'
    if not enabled.exists() and mode != 'trial':
        return None
    routes = read_json(folder/'routes.json')
    need(type(routes) is dict and len(routes) == 2 and all(
        re.fullmatch('[a-f0-9]{64}', key) and type(value) is int for key, value in routes.items())
        and sorted(routes.values()) == [1, 2], 'invalid_ssh_policy')
    if mode != 'trial':
        need(read_json(enabled) == {'routes_sha256':digest(encoded(routes))}, 'ssh_policy_changed')
    return Pool(folder, routes)
