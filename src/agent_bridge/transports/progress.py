"""Bounded v2 client observations. No checkpoint is ever an instruction to resume."""
import math
import os
import sys
import time

from agent_bridge.protocol.core import Fault, digest, encoded, need, safe_path, strict_json_loads

LIMIT = 512 * 1024
PHASES = ('plan', 'connect', 'begin', 'source_verify', 'transfer_ack', 'commit', 'status', 'receipt')


def confirmed(row, tid, manifest):
    """Only trust progress for the exact local plan, including on status and lost commit."""
    files = manifest['files']
    need(row.get('transfer_id') == tid and row.get('manifest_sha256') == digest(encoded(manifest)),
         'receipt_manifest_mismatch')
    if row.get('status') == 'verified':
        total = sum(f['size'] for f in files)
        need(row.get('manifest') == manifest and row.get('files') == len(files)
             and row.get('bytes') == total, 'receipt_manifest_mismatch')
        return total
    offsets = row.get('offsets')
    need(row.get('status') == 'receiving' and type(offsets) is list and len(offsets) == len(files)
         and all(type(n) is int and 0 <= n <= f['size'] for n, f in zip(offsets, files)),
         'invalid_upload_offset')
    return sum(offsets)


class Progress:
    def __init__(self, tid, emit=None):
        self.tid, self.emit = tid, emit
        self.start = self.since = time.monotonic()
        self.started_at = time.time()
        self.phase = 'plan'
        self.elapsed = dict.fromkeys(PHASES, 0.0)
        self.sent = self.acked = self.chunks = 0
        self.previous = self.offset = self.at = self.path = None
        self.verified = False
        self.last = -math.inf
        self.cache = 'unavailable'
        self.overhead = 0.0

    def bind(self, folder, manifest):
        self.total = sum(f['size'] for f in manifest['files'])
        self.key = digest(encoded(manifest))
        try:
            self.path = safe_path(folder / 'progress-v1.jsonl')
            if self.path.exists():
                with self.path.open('rb') as f:
                    data = f.read(LIMIT + 1)
                need(len(data) <= LIMIT, 'oversize_progress')
                for line in reversed(data.splitlines()):
                    try:
                        key, n, at, observed, phase = strict_json_loads(line)
                        if (key == self.key and type(n) is int and 0 <= n <= self.total
                                and type(at) in (float, int) and type(observed) in (float, int)
                                and 0 < at <= observed <= time.time() and phase in PHASES):
                            self.previous = n, at, observed, phase
                            break
                    except (Fault, ValueError, TypeError, RecursionError):
                        continue
            self.cache = 'available'
        except (Fault, OSError):
            self.path = None

    def enter(self, phase):
        now = time.monotonic()
        self.elapsed[self.phase] += now - self.since
        self.phase, self.since = phase, now

    def observe(self, state, manifest):
        self.offset = confirmed(state, self.tid, manifest)
        self.at = time.time()
        self.verified = state['status'] == 'verified'

    def ack(self, count):
        self.offset += count
        self.at = time.time()
        self.acked += count
        self.chunks += 1
        self.report()

    def report(self, final=False, failed=False):
        now = time.monotonic()
        if not final and now - self.last < 1:
            return
        self.last = now
        stamp = time.time()
        if self.at is not None and self.path:
            raw = encoded([self.key, self.offset, self.at, stamp, self.phase]) + b'\n'
            try:
                with safe_path(self.path).open('ab') as stream:
                    if os.fstat(stream.fileno()).st_size + len(raw) <= LIMIT:
                        stream.write(raw)
                        self.cache = 'recorded'
                    else:
                        self.cache = 'full'
            except (OSError, Fault):
                self.cache = 'unavailable'
        times = self.elapsed.copy()
        times[self.phase] += now - self.since
        active = times['transfer_ack']
        n, at = self.offset, self.at
        cached = at is None and self.previous is not None
        if cached:
            n, at = self.previous[:2]
        row = dict(phase=self.phase, total_bytes=self.total, sent_bytes=self.sent,
                   confirmed_bytes=n, confirmed_at=at, cached=cached, stale=failed or cached,
                   age_seconds=round(max(0, stamp-at), 3) if at else None,
                   previous_phase=self.previous[3] if self.previous else None,
                   checkpoint_gap_seconds=round(self.started_at-self.previous[2], 3) if self.previous else None,
                   verified=self.verified, new_confirmed_bytes=self.acked, acknowledged_chunks=self.chunks,
                   effective_Bps=round(self.acked/active) if active and self.acked else None,
                   elapsed_seconds=round(now-self.start, 6),
                   seconds={k:round(v, 6) for k,v in times.items()},
                   remote_readback_seconds=None, disconnect_seconds=None, checkpoint=self.cache,
                   reporting_seconds=round(self.overhead, 6))
        if not final and self.emit:
            try:
                self.emit(dict(transfer_id=self.tid, progress=row))
            except OSError:
                self.emit = None
        self.overhead += time.monotonic()-now
        return row


def emit_stderr(event):
    print(encoded(event).decode(), file=sys.stderr, flush=True)
