"""Bounded Linux resource facts, shared by observation and admission."""
import os
import math
from pathlib import Path, PurePosixPath
import re
import time

from ..protocol.core import Fault, digest, need


def read_text(path):
    with Path(path).open('rb') as stream:
        data = stream.read(262145)
    need(len(data) <= 262144, 'resource_output_limit')
    return data.decode('utf-8')


def unescape(value):
    return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value)


def mounts(raw):
    result = []
    need(len(raw.encode()) <= 262144, 'mount_output_limit')
    for line in raw.splitlines():
        left, right = line.split(' - ', 1)
        a, b = left.split(), right.split()
        need(len(a) >= 6 and len(b) >= 3, 'invalid_mount')
        result.append(dict(root=unescape(a[3]), path=unescape(a[4]), fs=b[0],
                           source=unescape(b[1]), options=b[2].split(',')))
    return result


def number(value):
    need(re.fullmatch('[0-9]{1,20}', value) is not None, 'invalid_resource_number')
    return int(value)


def _location(entries, memberships, controller):
    candidates = []
    legacy = any(controller in line.split(':', 2)[1].split(',') for line in memberships.splitlines())
    for line in memberships.splitlines():
        _, controllers, path = line.split(':', 2)
        for mount in entries:
            v2 = not legacy and mount['fs'] == 'cgroup2' and controllers == ''
            v1 = mount['fs'] == 'cgroup' and controller in controllers.split(',') and controller in mount['options']
            if not (v1 or v2):
                continue
            group, root = PurePosixPath(path), PurePosixPath(mount['root'])
            need(group.is_absolute() and '..' not in group.parts, 'invalid_cgroup_path')
            if group.is_relative_to(root):
                relative = group.relative_to(root)
            elif group == PurePosixPath('/'):
                relative = PurePosixPath('.')
            else:
                continue
            candidates.append((mount, PurePosixPath(mount['path']) / relative, v2))
    need(len(candidates) == 1, 'cgroup_location_unknown')
    return candidates[0]


def memory(entries, memberships, read):
    mount, current, v2 = _location(entries, memberships, 'memory')
    top = PurePosixPath(mount['path'])
    remaining, high, checked = [], [], 0
    while current.is_relative_to(top):
        limit_name, usage_name = ('memory.max', 'memory.current') if v2 else ('memory.limit_in_bytes', 'memory.usage_in_bytes')
        raw = read(str(current / limit_name)).strip()
        usage = number(read(str(current / usage_name)).strip())
        limit = None if raw == 'max' and v2 else number(raw)
        if not v2 and limit >= 2**60:
            limit = None
        if limit is not None:
            remaining.append(max(0, limit-usage))
        if v2:
            try:
                pressure = read(str(current / 'memory.high')).strip()
                if pressure != 'max':
                    high.append(max(0, number(pressure)-usage))
            except OSError:
                pass
        checked += 1
        need(checked <= 64, 'cgroup_depth_limit')
        if current == top:
            break
        current = current.parent
    return dict(state='finite' if remaining else 'unlimited_visible',
                available_bytes=min(remaining) if remaining else None,
                high_remaining_bytes=min(high) if high else None, levels=checked,
                scope='visible_cgroup_hierarchy', ancestors_complete=False)


def cpu(entries, memberships, read, affinity):
    mount, current, v2 = _location(entries, memberships, 'cpu')
    top, quotas, checked = PurePosixPath(mount['path']), [], 0
    while current.is_relative_to(top):
        if v2:
            quota, period = read(str(current / 'cpu.max')).strip().split()
        else:
            quota = read(str(current / 'cpu.cfs_quota_us')).strip()
            period = read(str(current / 'cpu.cfs_period_us')).strip()
        period = number(period)
        need(period > 0, 'invalid_cpu_period')
        if quota not in ('max', '-1'):
            quotas.append(number(quota) / period)
        checked += 1
        need(checked <= 64, 'cgroup_depth_limit')
        if current == top:
            break
        current = current.parent
    return dict(state='observed', affinity=affinity, quota_cores=min(quotas) if quotas else None,
                available_cores=min([affinity, *quotas]), scope='visible_cgroup_hierarchy')


def observe(read=read_text, affinity=None):
    stamp = int(time.time())
    result = dict(schema='bridge-resources/1', observed_at=stamp,
                  memory=dict(state='unknown', available_bytes=None),
                  cpu=dict(state='unknown', available_cores=None), host_available_bytes=None)
    try:
        host = dict(line.split(':', 1) for line in read('/proc/meminfo').splitlines())
        result['host_available_bytes'] = number(host['MemAvailable'].strip().split()[0]) * 1024
        entries = mounts(read('/proc/self/mountinfo'))
        membership = read('/proc/self/cgroup')
    except (OSError, ValueError, KeyError, Fault):
        result['reason'] = 'resource_view_unavailable'
        return result
    for key, collect in (('memory', lambda: memory(entries, membership, read)),
                         ('cpu', lambda: cpu(entries, membership, read,
                              len(os.sched_getaffinity(0)) if affinity is None else affinity))):
        try:
            result[key] = collect()
        except (OSError, ValueError, KeyError, IndexError, Fault, AttributeError) as exc:
            result[key]['reason'] = 'access_denied' if isinstance(exc, PermissionError) else 'cgroup_unverified'
    return result


def admits(request, facts=None, *, maintenance=None, identity=None):
    facts = observe() if facts is None else facts
    if (type(request.get('memory_mib')) is not int or request['memory_mib'] <= 0
            or type(request.get('cpu_cores', 1)) is not int or request.get('cpu_cores', 1) <= 0):
        return False
    mem, cores = facts['memory'], facts['cpu']
    # Only the trusted local supervisor can supply a current, identity-bound budget.
    # Neither an Agent report nor task text is a maintenance receipt.
    available, cpu_limit = mem.get('available_bytes'), cores.get('available_cores')
    if maintenance is not None:
        now = time.time()
        if (type(maintenance) is not dict or set(maintenance) !=
                {'schema','identity','observed_at','valid_until','memory_bytes','cpu_cores'}
                or maintenance['schema'] != 'bridge-maintenance-budget/1'
                or type(identity) is not str or not identity or maintenance['identity'] != identity
                or any(type(maintenance[k]) is not int for k in
                       ('observed_at','valid_until','memory_bytes','cpu_cores'))
                or not 0 <= now-maintenance['observed_at'] <= 5
                or not now < maintenance['valid_until'] <= maintenance['observed_at']+60
                or not 0 < maintenance['memory_bytes'] <= 2**60
                or not 0 < maintenance['cpu_cores'] <= 4096):
            return False
        available = min(available,maintenance['memory_bytes']) if available is not None else maintenance['memory_bytes']
        cpu_limit = min(cpu_limit,maintenance['cpu_cores']) if cpu_limit is not None else maintenance['cpu_cores']
    elif mem['state'] != 'finite':
        return False
    high = mem.get('high_remaining_bytes')
    if high is not None:
        if type(high) is not int or high < 0 or type(available) is not int:
            return False
        available = min(available, high)
    values = (available, facts.get('host_available_bytes'), cpu_limit)
    if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values):
        return False
    return (0 <= time.time()-facts['observed_at'] <= 5
            and min(values[:2]) >= 2 * request['memory_mib'] * 1048576
            and values[2] >= request.get('cpu_cores', 1))


class Supervisor:
    """One trusted transport scope per verified docker exec, never from job input."""
    def __init__(self, scope, identity):
        self.scope, self.identity = scope, identity
        self.started = time.monotonic(), time.time()

    def receipt(self, facts):
        s, now = self.scope, time.time()
        elapsed = time.monotonic()-self.started[0]
        if (type(s) is not dict or set(s) != {'schema','identity','observed_at','valid_until',
                'memory_bytes','levels','version','finite'} or s['schema'] != 'bridge-host-scope/1'
                or type(self.identity) is not str or not re.fullmatch('[0-9a-f]{64}', self.identity)
                or s['identity'] != self.identity or type(s['finite']) is not bool
                or any(type(s[k]) is not int for k in ('levels','version','observed_at','valid_until','memory_bytes'))
                or not (1 <= s['levels'] <= 65 and s['version'] in (1,2))
                or not 0 <= self.started[1]-s['observed_at'] <= 5
                or elapsed < 0 or abs(now-self.started[1]-elapsed) > .25
                or not s['observed_at'] <= now < s['valid_until'] <= s['observed_at']+(5 if s['finite'] else 60)
                or not 0 < s['memory_bytes'] <= 8192*1048576
                or facts['memory']['state'] not in ('finite','unlimited_visible')
                or facts['cpu']['state'] != 'observed'
                or type(facts.get('host_available_bytes')) is not int):
            return None
        # A fresh local read may only tighten the independently established ceiling.
        limit = min(s['memory_bytes'], facts['host_available_bytes']//2)
        high = facts['memory'].get('high_remaining_bytes')
        if high is not None:
            limit = min(limit, high)
        return dict(schema='bridge-maintenance-budget/1', identity=self.identity,
                    observed_at=int(now), valid_until=s['valid_until'], memory_bytes=limit, cpu_cores=1)

    def allows(self, request, facts=None):
        facts = observe() if facts is None else facts
        row = self.receipt(facts)
        return row is not None and admits(request, facts, maintenance=row, identity=self.identity)

    def report(self, facts):
        row = self.receipt(facts)
        if row is None:
            return dict(state='unavailable', reason='host_scope_unverified', eligible_mib=None)
        limit = row['memory_bytes']
        if facts['memory']['available_bytes'] is not None:
            limit = min(limit, facts['memory']['available_bytes'])
        return dict(state='verified', method='host_cgroup_and_pressure', levels=self.scope['levels'],
                    finite=self.scope['finite'], version=self.scope['version'], valid_until=row['valid_until'],
                    observed_at=self.scope['observed_at'], ceiling_bytes=limit, eligible_mib=limit//(2*1048576),
                    cpu_cores=1, reservation=False)


def storage(path, entries):
    """No device probing. Source equality is local metadata evidence only."""
    target = PurePosixPath(path)
    need(target.is_absolute() and '..' not in target.parts, 'invalid_storage_path')
    choices = [m for m in entries if target.is_relative_to(PurePosixPath(m['path']))]
    need(bool(choices), 'mount_unavailable')
    mount = max(choices, key=lambda m: len(PurePosixPath(m['path']).parts))
    return dict(state='observed', filesystem=mount['fs'],
                source_id=digest((mount['fs']+'\0'+mount['source']).encode()),
                shared=mount['fs'] in ('nfs', 'nfs4', 'cifs', 'smb3'), medium='unknown',
                observed_at=int(time.time()), scope='mount_metadata')
