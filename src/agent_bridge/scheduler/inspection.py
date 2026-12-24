"""One fixed, read-only resource/model inspection in an approved checkout."""
import csv
import io
import os
from pathlib import Path
import re
import subprocess
import threading
import time

from ..protocol.core import Fault, digest, need, safe_path
from ..protocol.progress import Producer
from . import inventory, resources

SMI_ARGS = ['/usr/bin/nvidia-smi', '--query-gpu=index,uuid,memory.total,memory.used,memory.free,utilization.gpu',
            '--format=csv,noheader,nounits']


def command():
    """Drain bounded pipes and stop only this query subprocess on timeout/overflow."""
    with subprocess.Popen(SMI_ARGS, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env={'PATH':'/usr/bin:/bin', 'LANG':'C'}) as proc:
        outputs, overflow = [b'', b''], threading.Event()
        def drain(stream, index):
            data = stream.read(65537)
            outputs[index] = data[:65536]
            if len(data) > 65536:
                overflow.set()
        readers = [threading.Thread(target=drain, args=(stream, i), daemon=True)
                   for i,stream in enumerate((proc.stdout, proc.stderr))]
        for thread in readers:
            thread.start()
        until = time.monotonic()+5
        while proc.poll() is None and not overflow.is_set() and time.monotonic() < until:
            time.sleep(.02)
        expired = proc.poll() is None and not overflow.is_set()
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for thread in readers:
            thread.join(1)
        need(not any(t.is_alive() for t in readers) and not overflow.is_set(), 'gpu_output_limit')
        if expired:
            raise TimeoutError()
        return proc.returncode, outputs[0], outputs[1]


def gpu_sample(run=command):
    row = dict(state='unavailable', reason='gpu_query_failed', observed_at=int(time.time()), devices=None,
               scope='container', reservation=False)
    try:
        code, raw, error = run()
        need(len(raw) <= 65536 and len(error) <= 65536, 'gpu_output_limit')
        if code:
            row['reason'] = ('policy_blocked' if b'gpu_administration_requires_trusted_maintenance' in error
                             else 'driver_unavailable' if code == 9 else 'gpu_query_failed')
            if row['reason'] == 'policy_blocked':
                row['state'] = 'blocked'
            row['exit_code'] = code
            return row
        devices, seen = [], set()
        for fields in csv.reader(io.StringIO(raw.decode('ascii'))):
            need(len(fields) == 6 and len(devices) < 32, 'invalid_gpu_output')
            index, uuid, total, used, free, util = [x.strip() for x in fields]
            need(re.fullmatch('GPU-[0-9a-fA-F-]{16,64}', uuid) is not None, 'invalid_gpu_identity')
            index,total,used,free,util = map(resources.number, (index,total,used,free,util))
            need(uuid not in seen and index not in {d['index'] for d in devices}
                 and total > 0 and used+free <= total and util <= 100, 'invalid_gpu_output')
            seen.add(uuid)
            devices.append(dict(index=index, identity=digest(uuid.lower().encode()), total_mib=total,
                                used_mib=used, free_mib=free, utilization=util))
        need(bool(devices), 'empty_gpu_view')
        row.update(state='observed', reason='sampled', devices=devices)
    except (OSError, ValueError, Fault) as exc:
        row['reason'] = ('timeout' if isinstance(exc, TimeoutError) else 'access_denied'
                         if isinstance(exc, PermissionError) else 'gpu_observation_unverified')
    return row


def inspect(model=None, headers=False, kv=None, result_directory=None, *, scope=None):
    stages = []
    progress = Producer(stages.append)
    progress('observing_resources')
    facts = resources.observe()
    gpu = gpu_sample()
    result = dict(schema='bridge-inspection/1', resources=facts, gpu=gpu, model=None,
                  storage={}, submitted=False, reservation=False)
    if model is not None:
        reader = inventory.Reader(progress=progress)
        try:
            binding = scope() if scope else None
        except (OSError, ValueError, Fault, IndexError):
            binding = None
        row = result['model'] = inventory.scan(model, headers=headers, reader=reader, scope=binding)
        # Per-file preparation manifests remain with the node-local consumer.
        prepared = row.pop('preparation', None)
        if prepared:
            from ..protocol.core import encoded
            row['preparation_sha256'] = digest(encoded(prepared))
            if scope:
                try:
                    row['loader'] = inventory.Loader(model, prepared, scope).dry_run(reader)
                    state, reason = 'passed', 'opened_shards_match'
                except (OSError, ValueError, Fault, IndexError) as exc:
                    state = 'unavailable'
                    reason = str(exc) if isinstance(exc, Fault) else 'loader_unverified'
                    row['loader'] = dict(state=state, reason=reason, model_loaded=False)
                row['checks'].append(dict(id='loader_recheck', state=state, reason=reason,
                                          observed_at=int(time.time())))
                row['bytes_read'] = reader.used
    for role, path in (('model', model), ('kv_cache', kv), ('results', result_directory)):
        if path is None:
            result['storage'][role] = dict(state='not_requested', reason='path_unspecified')
            continue
        try:
            checked = safe_path(Path(path))
            need(checked.exists(), 'storage_path_missing')
            result['storage'][role] = resources.storage(str(checked), resources.mounts(resources.read_text('/proc/self/mountinfo')))
        except (OSError, ValueError, Fault):
            result['storage'][role] = dict(state='unavailable', reason='storage_unverified')
    # Fixed probes report facts. An executor must separately apply its required checks.
    result['progress'] = dict(events=stages[-8:], omitted_events=max(0,len(stages)-8),
                              terminal='completed', last_stage='inspection_finished', latest=progress.latest)
    return result
