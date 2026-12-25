'Independent data channel, transfer plans and original-ID recovery.'
import base64, hashlib, os, subprocess, uuid
from pathlib import Path
from agent_bridge.sessions import client_v2
from agent_bridge.protocol.core import CHUNK, Fault, digest, encoded, need, new_json, read_json, relative, safe_path, uid, write_frame, read_frame
from agent_bridge.sessions.broker import ssh_command
from .progress import Progress, confirmed, emit_stderr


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

    def call(self, request, *, progress=None, size=0):
        write_frame(self.process.stdin, request)
        if progress:
            progress.sent += size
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


def tracked(root, args):
    tid = uid(args.transfer_id or str(uuid.uuid4()))
    meter = Progress(tid, emit_stderr if args.action != 'transfer-status' else None)
    folder = safe_path(root / 'transfers' / tid)
    try:
        if args.action == 'upload':
            record = plan(root, args.source, tid)
        else:
            record = read_json(folder / 'plan.json')
            need(record['transfer_id'] == tid, 'transfer_plan_mismatch')
        manifest = record['manifest']
        meter.bind(folder, manifest)
        if args.action == 'transfer-status':
            meter.enter('connect')
            with DataClient(runtime_config(root)) as wire:
                meter.enter('status')
                result = wire.call(dict(action='status', transfer_id=tid))
                meter.observe(result, manifest)
        else:
            result = upload(root, record, pause_after=getattr(args, 'pause_after_chunks', None),
                            progress=meter)
        return dict(result, progress=meter.report(final=True))
    except (OSError, EOFError, Fault, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        exc.transfer_id = tid
        exc.stage = 'local_input' if meter.phase in ('plan', 'source_verify') else 'transport'
        exc.submission = 'not_submitted' if meter.phase in ('plan', 'connect') else 'unknown'
        if hasattr(meter, 'total'):
            exc.transfer_progress = meter.report(final=True, failed=True)
        raise


def upload(root, record, transport=None, pause_after=None, progress=None):
    config = runtime_config(root)
    source = allowed_source(config, record['source'])
    tid = uid(record['transfer_id'])
    manifest = record['manifest']
    own = transport is None
    if progress:
        progress.enter('connect')
        progress.report()
    wire = transport or DataClient(config)
    chunks = 0
    try:
        if progress:
            progress.enter('begin')
        state = wire.call(dict(action='begin', transfer_id=tid, manifest=manifest))
        if progress:
            progress.observe(state, manifest)
        else:
            confirmed(state, tid, manifest)
        if state['status'] == 'verified':
            save_receipt(root, tid, state)
            return state
        for i, item in enumerate(manifest['files']):
            if progress:
                progress.enter('source_verify')
                progress.report()
            relative(item['name'])
            path = source if record['source_is_file'] else source / item['name']
            need(file_hash(path) == item['sha256'], 'source_changed_after_plan')
            offset = state['offsets'][i]
            if progress:
                progress.enter('transfer_ack')
            with path.open('rb') as stream:
                stream.seek(offset)
                while (raw := stream.read(CHUNK)):
                    need(offset + len(raw) <= item['size'], 'source_changed_after_plan')
                    request = dict(action='chunk', transfer_id=tid, file=i, offset=offset,
                                   data=base64.b64encode(raw).decode(), sha256=digest(raw))
                    result = wire.call(request, progress=progress, size=len(raw)) if progress else wire.call(request)
                    need(result.get('status') == 'chunk_verified' and type(result.get('offset')) is int
                         and result['offset'] == offset + len(raw), 'upload_chunk_offset_mismatch')
                    offset = result['offset']
                    chunks += 1
                    if progress:
                        progress.ack(len(raw))
                    if pause_after and chunks >= pause_after:
                        return dict(status='paused', transfer_id=tid, offset=offset)
                need(offset == item['size'], 'source_changed_after_plan')
        if progress:
            progress.enter('commit')
            progress.report()
        receipt = wire.call(dict(action='commit', transfer_id=tid))
        need(receipt.get('status') == 'verified', 'receipt_manifest_mismatch')
        if progress:
            progress.observe(receipt, manifest)
            progress.enter('receipt')
        else:
            confirmed(receipt, tid, manifest)
        save_receipt(root, tid, receipt)
        return receipt
    finally:
        if own:
            wire.close()


def save_receipt(root, tid, receipt):
    p = root / 'transfers' / tid / 'receipt.json'
    if p.exists():
        need(read_json(p) == receipt, 'receipt_changed')
    else:
        new_json(p, receipt)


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
