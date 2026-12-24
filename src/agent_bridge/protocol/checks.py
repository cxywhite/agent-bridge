"""Bounded check facts. Trust and readiness are assigned by the caller's verifier."""
import re
import time

from .core import encoded, need

SCHEMA = 'bridge-checks/1'
STATES = {'passed', 'failed', 'blocked', 'unavailable', 'partial', 'unsupported', 'not_requested'}


def validate(items, *, source='agent_reported'):
    need(type(items) is list and len(items) <= 64 and len(encoded(items)) <= 24576,
         'check_limit')
    seen, result = set(), []
    for row in items:
        need(type(row) is dict and set(row) == {'id', 'state', 'reason', 'observed_at'}, 'invalid_check')
        for key in ('id', 'reason'):
            need(type(row[key]) is str and re.fullmatch('[a-z][a-z0-9_]{0,63}', row[key]), 'invalid_check_code')
        need(row['id'] not in seen and row['state'] in STATES, 'invalid_check_state')
        seen.add(row['id'])
        stamp = row['observed_at']
        need(stamp is None or type(stamp) is int and 0 <= stamp <= 2**53, 'invalid_check_time')
        result.append(dict(row, evidence=source, verified=False))
    return result


def decision(items, required, *, trusted_ids=(), now=None, max_age=5):
    """Only a trusted caller supplies verified IDs after checking their bound receipts."""
    now = time.time() if now is None else now
    need(type(required) in (tuple, list) and 0 < len(required) <= 64
         and len(set(required)) == len(required), 'invalid_required_checks')
    need(type(max_age) in (int, float) and 0 < max_age <= 3600, 'invalid_check_age')
    by_id = {r['id']: r for r in items}
    need(len(by_id) == len(items), 'duplicate_check')
    gaps = []
    for key in required:
        row = by_id.get(key)
        if row is None:
            reason = 'missing'
        elif row['state'] != 'passed':
            reason = row['state']
        elif key not in trusted_ids:
            reason = 'unverified'
        elif type(row['observed_at']) is not int or not 0 <= now-row['observed_at'] <= max_age:
            reason = 'stale'
        else:
            continue
        gaps.append(dict(id=key, reason=reason))
    return dict(decision_ready=not gaps, missing=gaps, reservation=False)
