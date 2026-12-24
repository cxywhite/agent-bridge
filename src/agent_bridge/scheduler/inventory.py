"""Bounded metadata inspection and checked file handles for registered loaders."""
from contextlib import contextmanager
import math
import os
from pathlib import Path
import stat
import time

from ..protocol.core import Fault, digest, encoded, need, relative, safe_path, strict_json_loads

MAX_READ = 8 * 1048576
MAX_HEADER = 1048576
MAX_FILES = 512
WIDTHS = dict(BOOL=1, U8=1, I8=1, I16=2, U16=2, F16=2, BF16=2, I32=4,
              U32=4, F32=4, I64=8, U64=8, F64=8, F8_E4M3=1, F8_E5M2=1)


def identity(info):
    need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'inventory_file_type')
    # Windows path stat and descriptor stat can disagree on creation vs change time.
    return dict(size=info.st_size, mtime_ns=info.st_mtime_ns,
                ctime_ns=info.st_ctime_ns if os.name == 'posix' else None,
                device=info.st_dev, inode=info.st_ino)


class Reader:
    def __init__(self, max_bytes=MAX_READ, seconds=10, progress=None):
        self.remaining, self.used = max_bytes, 0
        self.deadline = time.monotonic() + seconds
        self.progress = progress or (lambda *_: None)

    def read(self, path, limit, *, prefix=False):
        need(time.monotonic() <= self.deadline, 'inventory_time_limit')
        path = safe_path(path)
        before = path.stat()
        need(stat.S_ISREG(before.st_mode), 'inventory_file_type')
        want = min(before.st_size, limit) if prefix else before.st_size
        need(want <= limit and want <= self.remaining, 'inventory_read_limit')
        with path.open('rb') as stream:
            need(os.path.samestat(before, os.fstat(stream.fileno())), 'inventory_file_changed')
            data = stream.read(want)
            after = os.fstat(stream.fileno())
        current = path.stat()
        need(len(data) == want and identity(before) == identity(after) == identity(current),
             'inventory_file_changed')
        self.remaining -= len(data)
        self.used += len(data)
        return data, before


def recheck(folder, prepared, *, max_age=300, scope=None, reader=None):
    """Small startup check. The loader still checks each opened shard against files."""
    folder = safe_path(Path(folder))
    need(prepared['schema'] == 'bridge-model-preparation/1' and type(max_age) is int
         and 0 < max_age <= 3600 and 0 <= time.time()-prepared['observed_at'] <= max_age,
         'model_preparation_expired')
    need(prepared['directory_id'] == digest(str(folder).encode()), 'model_preparation_scope')
    current = folder.stat()
    need(prepared.get('scope') == scope and prepared.get('directory_identity') == [current.st_dev, current.st_ino],
         'model_preparation_scope')
    reader = reader or Reader()
    initial = reader.used
    for name,key in (('config.json','config_sha256'), ('model.safetensors.index.json','index_sha256')):
        if prepared[key] is not None:
            data,_ = reader.read(folder/name, MAX_HEADER)
            need(digest(data) == prepared[key], 'model_metadata_changed')
        else:
            try:
                (folder/name).lstat()
            except FileNotFoundError:
                continue
            raise Fault('model_metadata_changed')
    return dict(state='metadata_current', bytes_read=reader.used-initial, content_verified=False)


def check_opened(name, info, prepared):
    """Apply to fstat of an already-open loader file. This is not a content hash."""
    row = prepared['files'].get(name)
    need(row is not None and row == identity(info),
         'model_shard_changed')
    return True


class Loader:
    """Node-local records only. The supervisor supplies a live mount and version binding."""
    def __init__(self, folder, prepared, scope):
        self.folder = safe_path(folder)
        self.prepared, self.scope = prepared, scope
        self.pin = digest(encoded(prepared))
        need(prepared.get('config_sha256') and 0 < len(prepared['files']) <= MAX_FILES,
             'model_preparation_incomplete')
        self._bound()

    def _bound(self):
        value = self.scope()
        need(type(value) is str and bool(value) and value == self.prepared['scope']
             and self.pin == digest(encoded(self.prepared)), 'model_preparation_scope')
        return value

    def verify(self, reader=None):
        reader = reader or Reader()
        result = recheck(self.folder, self.prepared, scope=self._bound(), reader=reader)
        for name in self.prepared['files']:
            need(time.monotonic() <= reader.deadline, 'inventory_time_limit')
            need(len(relative(name).parts)==1 and name.endswith('.safetensors'), 'shard_reference_scope')
            check_opened(name, safe_path(self.folder/name).lstat(), self.prepared)
        return result

    @contextmanager
    def open(self, name):
        need(name in self.prepared['files'] and len(relative(name).parts)==1
             and name.endswith('.safetensors'), 'shard_reference_scope')
        path = safe_path(self.folder/name)
        check_opened(name, path.lstat(), self.prepared)
        with path.open('rb', buffering=0) as stream:
            check_opened(name, os.fstat(stream.fileno()), self.prepared)
            yield stream
            check_opened(name, os.fstat(stream.fileno()), self.prepared)
            check_opened(name, safe_path(path).lstat(), self.prepared)

    def dry_run(self, reader):
        result = self.verify(reader)
        count = 0
        for name in self.prepared['files']:
            need(time.monotonic() <= reader.deadline, 'inventory_time_limit')
            with self.open(name):
                count += 1
        self._bound()
        return dict(result, opened=count, model_loaded=False)


def header(path, reader, expected):
    lead, before = reader.read(path, 8, prefix=True)
    need(len(lead) == 8, 'header_truncated')
    size = int.from_bytes(lead, 'little')
    need(2 <= size <= MAX_HEADER and 8+size <= before.st_size, 'header_size')
    raw, after = reader.read(path, size+8, prefix=True)
    need(identity(before) == identity(after) == expected and raw[:8] == lead, 'inventory_file_changed')
    data = strict_json_loads(raw[8:])
    need(type(data) is dict and 0 < len(data) <= 16384, 'invalid_tensor_header')
    intervals, tensors = [], set()
    for name, tensor in data.items():
        if name == '__metadata__':
            need(type(tensor) is dict and all(type(k) is type(v) is str for k,v in tensor.items()), 'invalid_tensor_metadata')
            continue
        need(type(tensor) is dict and set(tensor) == {'dtype', 'shape', 'data_offsets'}, 'invalid_tensor')
        dtype, shape, offsets = tensor['dtype'], tensor['shape'], tensor['data_offsets']
        need(type(dtype) is str and dtype in WIDTHS, 'unsupported_dtype')
        need(type(shape) is list and len(shape) <= 32 and all(type(x) is int and 0 <= x <= 2**40 for x in shape), 'invalid_tensor_shape')
        need(type(offsets) is list and len(offsets) == 2 and all(type(x) is int for x in offsets), 'invalid_tensor_offsets')
        a,b = offsets
        need(0 <= a <= b <= before.st_size-8-size and b-a == math.prod(shape)*WIDTHS[dtype], 'invalid_tensor_layout')
        intervals.append((a,b))
        tensors.add(name)
    need(bool(tensors), 'empty_tensor_header')
    cursor = 0
    for a,b in sorted(intervals):
        need(a == cursor, 'tensor_overlap_or_gap')
        cursor = b
    need(cursor == before.st_size-8-size, 'tensor_trailing_data')
    return tensors


def scan(folder, *, headers=False, max_bytes=MAX_READ, progress=None, scope=None, reader=None):
    need(type(headers) is bool and type(max_bytes) is int and 1 <= max_bytes <= MAX_READ, 'inventory_budget')
    reader = reader or Reader(max_bytes, progress=progress)
    result = dict(schema='bridge-model-inventory/1', observed_at=int(time.time()), checks=[],
                  bytes_read=0, shard_bytes=0, shards_checked=0, shards_expected=None,
                  weights_verified=False, model_loaded=False, scope='metadata', issues=[])

    def check(key, state, reason):
        result['checks'].append(dict(id=key, state=state, reason=reason, observed_at=result['observed_at']))

    stage = 'directory'
    try:
        folder = safe_path(Path(folder))
        need(folder.is_dir(), 'model_directory_missing')
        directory = folder.stat()
        check(stage, 'passed', 'directory_present')
        names = []
        with os.scandir(folder) as entries:
            for entry in entries:
                need(len(names) < 2048 and time.monotonic() <= reader.deadline, 'directory_limit')
                names.append(entry.name)
        stage = 'config'
        if 'config.json' in names:
            raw,_ = reader.read(folder/'config.json', 262144)
            cfg = strict_json_loads(raw)
            need(type(cfg) is dict, 'invalid_model_config')
            result['config_sha256'] = digest(raw)
            check(stage, 'passed', 'config_parsed')
        else:
            check(stage, 'unavailable', 'config_missing')
        stage = 'index'
        weight_map = None
        if 'model.safetensors.index.json' in names:
            raw,_ = reader.read(folder/'model.safetensors.index.json', MAX_HEADER)
            idx = strict_json_loads(raw)
            need(type(idx) is dict and type(idx.get('weight_map')) is dict, 'invalid_weight_index')
            weight_map = idx['weight_map']
            need(0 < len(weight_map) <= 32768, 'weight_index_limit')
            need(all(type(k) is str and k and type(v) is str for k,v in weight_map.items()), 'invalid_weight_index')
            files = sorted(set(weight_map.values()))
            for name in files:
                need(len(relative(name).parts) == 1 and name.endswith('.safetensors'), 'shard_reference_scope')
            result['index_sha256'] = digest(raw)
            check(stage, 'passed', 'index_parsed')
        elif 'model.safetensors' in names:
            files = ['model.safetensors']
            check(stage, 'not_requested', 'single_file_model')
        else:
            check(stage, 'unsupported', 'model_format_unsupported')
            return result
        need(len(files) <= MAX_FILES, 'shard_count_limit')
        result['shards_expected'] = len(files)
        result['unreferenced_safetensors'] = sum(n.endswith('.safetensors') and n not in files for n in names)
        bindings = {}
        stage, all_tensors = 'shards', set()
        for i,name in enumerate(files):
            need(time.monotonic() <= reader.deadline, 'inventory_time_limit')
            path = safe_path(folder/name)
            st = path.stat()
            need(stat.S_ISREG(st.st_mode) and st.st_size > 0, 'shard_empty_or_invalid')
            result['shard_bytes'] += st.st_size
            result['shards_checked'] += 1
            bindings[name] = identity(st)
            if headers:
                stage = 'header_layout'
                tensors = header(path, reader, bindings[name])
                need(not all_tensors & tensors, 'duplicate_tensor')
                if weight_map is not None:
                    need(tensors == {key for key,value in weight_map.items() if value == name}, 'tensor_index_mismatch')
                all_tensors.update(tensors)
                stage = 'shards'
            reader.progress('checking_model_shards', i+1, len(files))
        check('shards', 'passed', 'referenced_files_nonempty')
        check('header_layout', 'passed' if headers else 'not_requested',
              'tensor_layout_verified' if headers else 'metadata_only')
        need(os.path.samestat(directory, safe_path(folder).stat()), 'model_preparation_scope')
        result['preparation'] = dict(schema='bridge-model-preparation/1',
            observed_at=result['observed_at'], directory_id=digest(str(folder).encode()),
            directory_identity=[directory.st_dev, directory.st_ino], scope=scope,
            config_sha256=result.get('config_sha256'), index_sha256=result.get('index_sha256'),
            files=bindings, content_verified=False)
    except (Fault, OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError) as exc:
        code = str(exc) if isinstance(exc, Fault) else ('access_denied' if isinstance(exc, PermissionError)
               else 'file_missing' if isinstance(exc, FileNotFoundError) else 'inventory_unavailable')
        state = 'partial' if 'limit' in code else 'unsupported' if code == 'unsupported_dtype' else 'unavailable'
        check(stage, state, code)
    finally:
        result['bytes_read'] = reader.used
    return result
