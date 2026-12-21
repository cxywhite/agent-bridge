'Independent data channel, transfer plans and original-ID recovery.'
import base64, hashlib, os, subprocess, uuid
from pathlib import Path
from agent_bridge.sessions import client_v2
from agent_bridge.protocol.core import CHUNK, Fault, digest, encoded, need, new_json, read_json, relative, safe_path, uid, write_frame, read_frame
from agent_bridge.sessions.broker import ssh_command


def file_hash(path):
    h = hashlib.sha256()
    with safe_path(path).open('rb') as stream:
        for raw in iter(lambda: stream.read(1048576), b''):
            h.update(raw)
    return h.hexdigest()


def runtime_config(root):
    config = read_json(root / 'config.json')
    binding = client_v2.load_binding(root, config)
    if binding:
        config = dict(config, v2_binding=binding)
    return config


class DataClient:

    def __init__(self, config):
        self.process = subprocess.Popen(ssh_command(config, 'data'), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if config.get('v2_binding'):
            try:
                identity = self.call(dict(action='hello-data', pair_id=config['pair_id']))
                expected = config['v2_binding']
                need(identity.get('protocol') == 'windows-worker-data-v2', 'data_protocol_mismatch')
                need(identity.get('pair_id') == config['pair_id'] and all((identity.get(k) == expected[k] for k in ['target_label', 'container_id_sha256', 'policy_ref'])), 'data_target_binding_mismatch')
            except Exception:
                self.close()
                raise

    def call(self, request):
        write_frame(self.process.stdin, request)
        result = read_frame(self.process.stdout)
        if 'error' in result:
            raise Fault(result['error'])
        return result

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.terminate()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def allowed_source(config, path):
    p = safe_path(path)
    roots = [safe_path(x) for x in config['allowed_local_roots']]
    need(any((p == r or r in p.parents for r in roots)), 'local_path_outside_authorized_roots')
    need(p.is_dir() or p.is_file(), 'source_missing')
    return p


def plan(root, source, tid=None):
    config = read_json(root / 'config.json')
    source = allowed_source(config, source)
    tid = uid(tid or str(uuid.uuid4()))
    folder = root / 'transfers' / tid
    files = [source] if source.is_file() else sorted((p for p in source.rglob('*') if p.is_file()))
    need(0 < len(files) <= 1000, 'file_count_limit')
    manifest = []
    for p in files:
        safe_path(p)
        name = p.name if source.is_file() else p.relative_to(source).as_posix()
        relative(name)
        manifest.append(dict(name=name, size=p.stat().st_size, sha256=file_hash(p)))
    record = dict(transfer_id=tid, source=str(source), source_is_file=source.is_file(), manifest=dict(files=manifest))
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / 'plan.json').exists():
        need(read_json(folder / 'plan.json') == record, 'existing_transfer_source_changed')
    else:
        new_json(folder / 'plan.json', record)
    return record


def upload(root, record, transport=None, pause_after=None):
    config = runtime_config(root)
    source = allowed_source(config, record['source'])
    tid = uid(record['transfer_id'])
    manifest = record['manifest']
    own = transport is None
    wire = transport or DataClient(config)
    chunks = 0
    try:
        state = wire.call(dict(action='begin', transfer_id=tid, manifest=manifest))
        if state['status'] == 'verified':
            need(state.get('transfer_id') == tid and state.get('manifest_sha256') == digest(encoded(manifest)), 'receipt_manifest_mismatch')
            return state
        for i, item in enumerate(manifest['files']):
            path = source if record['source_is_file'] else source / item['name']
            need(file_hash(path) == item['sha256'], 'source_changed_after_plan')
            offset = state['offsets'][i]
            need(type(offset) is int and 0 <= offset <= item['size'], 'invalid_upload_offset')
            with path.open('rb') as stream:
                stream.seek(offset)
                while (raw := stream.read(CHUNK)):
                    result = wire.call(dict(action='chunk', transfer_id=tid, file=i, offset=offset, data=base64.b64encode(raw).decode(), sha256=digest(raw)))
                    need(result.get('offset') == offset + len(raw), 'upload_chunk_offset_mismatch')
                    offset = result['offset']
                    chunks += 1
                    if pause_after and chunks >= pause_after:
                        return dict(status='paused', transfer_id=tid, offset=offset)
        receipt = wire.call(dict(action='commit', transfer_id=tid))
        need(receipt.get('transfer_id') == tid and receipt.get('status') == 'verified' and receipt['manifest_sha256'] == digest(encoded(manifest)), 'receipt_manifest_mismatch')
        folder = root / 'transfers' / tid
        p = folder / 'receipt.json'
        if p.exists():
            need(read_json(p) == receipt, 'receipt_changed')
        else:
            new_json(p, receipt)
        return receipt
    finally:
        if own:
            wire.close()


def download(root, tid, destination):
    config = runtime_config(root)
    tid = uid(tid)
    destination = safe_path(destination)
    roots = [safe_path(x) for x in config['allowed_local_roots']]
    need(any((r in destination.parents for r in roots)), 'download_outside_authorized_roots')
    need(not destination.exists(), 'download_target_exists')
    with DataClient(config) as wire:
        receipt = wire.call(dict(action='status', transfer_id=tid))
        need(receipt['status'] == 'verified', 'transfer_not_verified')
        need(receipt.get('transfer_id') == tid and receipt.get('manifest_sha256') == digest(encoded(receipt['manifest'])), 'receipt_manifest_mismatch')
        destination.mkdir()
        for i, item in enumerate(receipt['manifest']['files']):
            relative(item['name'])
            out = destination / item['name']
            out.parent.mkdir(parents=True, exist_ok=True)
            offset = 0
            with out.open('xb') as stream:
                while offset < item['size']:
                    data = wire.call(dict(action='download', transfer_id=tid, file=i, offset=offset))
                    raw = base64.b64decode(data['data'], validate=True)
                    need(raw and offset + len(raw) <= item['size'] and digest(raw) == data['sha256'] and (data['offset'] == offset + len(raw)), 'download_chunk_mismatch')
                    stream.write(raw)
                    offset = data['offset']
                stream.flush()
                os.fsync(stream.fileno())
            need(out.stat().st_size == item['size'] and file_hash(out) == item['sha256'], 'download_hash_mismatch')
        new_json(destination / 'transfer-receipt.json', receipt)
    return dict(status='download_verified', files=receipt['files'], bytes=receipt['bytes'])


class PublicationUncertain(Fault):

    def __init__(self, tid):
        super().__init__('publication_response_unknown_query_original_transfer')
        self.transfer_id = tid


def publish_result(root, relative_path, tid=None):
    name = relative(relative_path).as_posix()
    tid = uid(tid or str(uuid.uuid4()))
    folder = root / 'publications' / tid
    folder.mkdir(parents=True, exist_ok=True)
    intent = dict(transfer_id=tid, relative_path=name, target_label=read_json(root / 'protocol-v2.json')['target_label'])
    if (folder / 'intent.json').exists():
        need(read_json(folder / 'intent.json') == intent, 'publication_request_conflict')
    else:
        new_json(folder / 'intent.json', intent)
    try:
        with DataClient(runtime_config(root)) as wire:
            receipt = wire.call(dict(action='publish-task-file', **intent))
    except (OSError, EOFError):
        raise PublicationUncertain(tid) from None
    need(receipt.get('status') == 'verified' and receipt.get('transfer_id') == tid, 'publication_receipt_mismatch')
    if (folder / 'receipt.json').exists():
        need(read_json(folder / 'receipt.json') == receipt, 'publication_receipt_changed')
    else:
        new_json(folder / 'receipt.json', receipt)
    return receipt
