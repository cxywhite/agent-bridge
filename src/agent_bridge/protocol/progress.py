"""Business progress is an independent projection with bounded producers."""
import re
import time

from .core import need

LIMIT = 64


def validate(row):
    need(type(row) is dict and set(row) == {'stage', 'completed', 'total', 'observed_at', 'truncated'}, 'invalid_progress')
    need(type(row['stage']) is str and re.fullmatch('[a-z][a-z0-9_]{0,63}', row['stage']), 'invalid_progress_stage')
    n, total = row['completed'], row['total']
    need(type(n) is int and 0 <= n <= 10**9 and (total is None or type(total) is int and n <= total <= 10**9), 'invalid_progress_count')
    need(type(row['observed_at']) is int and 0 <= row['observed_at'] <= 2**53 and type(row['truncated']) is bool, 'invalid_progress_time')
    return dict(row)


class Producer:
    def __init__(self, emit, clock=time.monotonic):
        self.emit, self.clock = emit, clock
        self.count, self.previous, self.last = 0, None, float('-inf')
        self.latest = None

    def __call__(self, stage, completed=0, total=None):
        row = validate(dict(stage=stage, completed=completed, total=total,
                            observed_at=int(time.time()), truncated=False))
        self.latest = dict(row)
        if self.count >= LIMIT:
            return
        now = self.clock()
        signature = (stage, completed, total)
        if signature == self.previous or now-self.last < 1:
            return
        row['truncated'] = self.count == LIMIT-1
        self.emit(row)
        self.count += 1
        self.previous, self.last = signature, now
