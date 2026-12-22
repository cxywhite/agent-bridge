"""Select a registered idle GPU at dispatch time; never manage foreign jobs."""
import os
from pathlib import Path
import re
import stat
import subprocess
import time
import xml.etree.ElementTree as ET


SMI = '/usr/bin/nvidia-smi'
UUID = re.compile(r'GPU-[0-9a-fA-F-]{16,64}\Z')
GIB = 1024 ** 3
MAX_SNAPSHOT_AGE = 5.0


class Rejected(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Rejected(message)


def safe_dir(path):
    path = Path(path).absolute()
    require('..' not in path.parts, 'parent_traversal')
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077, 'private_lock_directory_required')
        return fd
    except BaseException:
        os.close(fd)
        raise


def gpu_uuid(value):
    require(type(value) is str and UUID.fullmatch(value), 'invalid_gpu_uuid')
    return value


def byte_quantity(text):
    match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)\s*(KiB|MiB|GiB|B)', text or '')
    require(match is not None, 'invalid_memory_quantity')
    return int(float(match[1]) * {'B': 1, 'KiB': 1024, 'MiB': 1024**2, 'GiB': GIB}[match[2]])


def parse_snapshot(xml, sampled_monotonic, sampled_unix):
    require(len(xml) <= 4 * 1024**2, 'gpu_query_output_budget')
    root = ET.fromstring(xml)
    devices, errors = [], []
    for index, node in enumerate(root.findall('gpu')):
        try:
            uuid = gpu_uuid(node.findtext('uuid'))
            minor = int(node.findtext('minor_number'))
            require(0 <= minor < 256, 'invalid_device_minor')
            processes = node.find('processes')
            process_count = None
            if processes is not None and not (processes.text or '').strip():
                entries = list(processes)
                if all(child.tag == 'process_info' for child in entries):
                    process_count = len(entries)
            utilization = node.findtext('utilization/gpu_util', '')
            match = re.fullmatch(r'([0-9]+)\s*%', utilization)
            utilization = int(match[1]) if match else None
            total = byte_quantity(node.findtext('fb_memory_usage/total'))
            free = byte_quantity(node.findtext('fb_memory_usage/free'))
            used = byte_quantity(node.findtext('fb_memory_usage/used'))
            reserved = byte_quantity(node.findtext('fb_memory_usage/reserved', '0 B'))
            require(0 <= free <= total and total > 0 and
                    abs(total - free - used - reserved) <= 4 * 1024**2, 'invalid_memory_state')
            mig = node.findtext('mig_mode/current_mig')
            devices.append(dict(index=index, uuid=uuid, minor=minor, name=node.findtext('product_name'),
                                total_bytes=total, free_bytes=free, used_bytes=used,
                                reserved_bytes=reserved, utilization=utilization,
                                process_count=process_count, compute_mode=node.findtext('compute_mode'),
                                mig_enabled=mig not in ('Disabled', 'N/A', '[N/A]')))
        except (ValueError, TypeError, Rejected) as exc:
            errors.append(dict(index=index, reason=str(exc)))
    require(len({d['uuid'] for d in devices}) == len(devices), 'duplicate_gpu_identity')
    require(len({d['minor'] for d in devices}) == len(devices), 'duplicate_device_minor')
    return dict(sampled_monotonic=sampled_monotonic, sampled_unix=sampled_unix, devices=devices, errors=errors)


def read_snapshot():
    sampled = time.monotonic()
    result = subprocess.run([SMI, '-q', '-x'], stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=5, check=False,
                            env={'PATH': '/usr/bin:/bin', 'LANG': 'C'})
    require(result.returncode == 0, 'gpu_query_failed:' + str(result.returncode))
    # Process names from the system query are neither inspected nor persisted.
    return parse_snapshot(result.stdout, sampled, time.time())


def host_memory_available():
    values = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        fields = line.split()
        if fields[0] in ('MemAvailable:', 'MemTotal:'):
            values[fields[0][:-1]] = int(fields[1]) * 1024
    require(set(values) == {'MemAvailable', 'MemTotal'}, 'host_memory_query_failed')
    return values


def eligible(device, registered, request, snapshot, required_bytes, now=None):
    now = time.monotonic() if now is None else now
    if not 0 <= now - snapshot['sampled_monotonic'] <= MAX_SNAPSHOT_AGE:
        return 'stale_snapshot'
    if device['uuid'] != registered['uuid'] or device['minor'] != registered['minor']:
        return 'device_identity_changed'
    if request['gpu'] != 'auto' and request['gpu'] != device['uuid']:
        return 'not_requested_device'
    if device['mig_enabled']:
        return 'mig_not_registered'
    if device['compute_mode'] not in ('Default', 'Exclusive_Process'):
        return 'compute_mode_unavailable'
    if type(device['process_count']) is not int or type(device['utilization']) is not int:
        return 'activity_unknown'
    if device['process_count'] != 0 or not 0 <= device['utilization'] <= 5:
        return 'device_busy'
    # Container process lists can be empty even when another tenant owns most VRAM.
    # Driver-reserved memory is separate from application allocations.
    total, free, used, reserved = (device.get(k) for k in
                                   ('total_bytes', 'free_bytes', 'used_bytes', 'reserved_bytes'))
    if (not all(type(v) is int and v >= 0 for v in (total, free, used, reserved))
            or total <= 0 or free > total or abs(total - free - used - reserved) > 4 * 1024**2):
        return 'memory_unknown'
    if used > 512 * 1024**2:
        return 'memory_in_use'
    if device['free_bytes'] < required_bytes:
        return 'insufficient_free_memory'
    return None


class Reservation:
    def __init__(self, fd, device, required):
        self.fd, self.device = fd, device
        self.assignment = dict(gpu_uuid=device['uuid'], gpu_index=device['index'],
                               device_minor=device['minor'], selected_at=time.time(),
                               required_gpu_bytes=required, observed_free_bytes=device['free_bytes'],
                               observed_process_count=device['process_count'], selection='dispatch-time')

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()

    def release(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def reserve(request, registry, lock_root, *, required_bytes, source=read_snapshot, last_used=None, scan_cache=None):
    """Check, lock, recheck. Return a reservation or a structured waiting reason."""
    require(type(required_bytes) is int and required_bytes > 0, 'node_gpu_budget_required')
    require(Path(lock_root).is_absolute(), 'absolute_lock_directory_required')
    registered = {gpu_uuid(g['uuid']): g for g in registry}
    require(registered and len(registered) == len(registry), 'invalid_registered_pool')
    require(all(type(g['minor']) is int and 0 <= g['minor'] < 256 for g in registry)
            and len({g['minor'] for g in registry}) == len(registry), 'invalid_registry_minors')
    if request['gpu'] != 'auto':
        require(request['gpu'] in registered, 'gpu_not_registered')
    last_used = last_used or {}
    reasons = {}
    # A device becoming busy does not fail the experiment. Rescan for another device.
    for _ in range(3):
        try:
            cached = scan_cache.get('snapshot') if scan_cache is not None else None
            if cached is not None and 0 <= time.monotonic() - cached['sampled_monotonic'] <= MAX_SNAPSHOT_AGE:
                snapshot = cached
            else:
                snapshot = source()
                if scan_cache is not None:
                    scan_cache['snapshot'] = snapshot
        except (OSError, ValueError, ET.ParseError, subprocess.SubprocessError):
            return None, dict(state='waiting_for_gpu', reason='query_unavailable')
        candidates = []
        for device in snapshot['devices']:
            if device['uuid'] not in registered:
                continue
            reason = eligible(device, registered[device['uuid']], request, snapshot, required_bytes)
            if reason:
                reasons[device['uuid']] = reason
            else:
                candidates.append(device)
        candidates.sort(key=lambda d: (last_used.get(d['uuid'], 0), -d['free_bytes'], d['index']))
        if not candidates:
            break
        # Locking lives on the Linux node only. Importing this module never opens a device.
        import fcntl
        directory = safe_dir(lock_root)
        try:
            for candidate in candidates:
                fd = os.open(candidate['uuid'] + '.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or info.st_uid != os.geteuid() or info.st_mode & 0o077):
                    os.close(fd)
                    raise Rejected('unsafe_gpu_lock')
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    os.close(fd)
                    reasons[candidate['uuid']] = 'owned_by_another_pool_job'
                    continue
                except BaseException:
                    os.close(fd)
                    raise
                try:
                    second = source()
                    if scan_cache is not None:
                        scan_cache['snapshot'] = second
                    current = next((d for d in second['devices'] if d['uuid'] == candidate['uuid']), None)
                    reason = 'device_disappeared' if current is None else eligible(current, registered[candidate['uuid']], request, second, required_bytes)
                    if reason is None:
                        return Reservation(fd, current, required_bytes), dict(state='reserved')
                    reasons[candidate['uuid']] = reason
                except (OSError, ValueError, ET.ParseError, subprocess.SubprocessError):
                    reasons[candidate['uuid']] = 'recheck_failed'
                except BaseException:
                    os.close(fd)
                    raise
                os.close(fd)
        finally:
            os.close(directory)
    return None, dict(state='waiting_for_gpu', devices=reasons)
