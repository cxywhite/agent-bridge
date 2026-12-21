'Local receiving side for offline transfer tests.'
import os, uuid, base64, hashlib, re
from agent_bridge.protocol.core import CHUNK, FileLock, digest, encoded, need, new_bytes, new_json, read_json, relative, safe_path, uid, Fault


class DataStore:

    def __init__(self, root):
        self.root = safe_path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def handle(self, request):
        action, tid = (request.get('action'), uid(request['transfer_id']))
        base = self.root / tid
        if action == 'begin':
            manifest = request['manifest']
            need(set(manifest) == {'files'} and isinstance(manifest['files'], list) and (0 < len(manifest['files']) <= 1000), 'invalid_manifest')
            names = set()
            total = 0
            for f in manifest['files']:
                need(set(f) == {'name', 'size', 'sha256'}, 'invalid_manifest_file')
                relative(f['name'])
                folded = f['name'].casefold()
                need(folded not in names, 'duplicate_name')
                names.add(folded)
                need(type(f['size']) is int and 0 <= f['size'] <= 10 * 1024 ** 3 and re.fullmatch('[a-f0-9]{64}', f['sha256']), 'invalid_file_metadata')
                total += f['size']
            need(total <= 20 * 1024 ** 3, 'transfer_size_limit')
            import shutil
            safe_path(base).mkdir(exist_ok=True)
            with FileLock(base / 'transfer.lock'):
                if (base / 'manifest.json').exists():
                    need(read_json(base / 'manifest.json') == manifest, 'transfer_conflict')
                    current = self.status(base, manifest)
                    if current['status'] == 'verified':
                        return current
                    received = sum(current['offsets'])
                else:
                    received = 0
                need(shutil.disk_usage(self.root).free >= 2 * total - received + 268435456, 'receiver_space_reserve')
                if not (base / 'manifest.json').exists():
                    new_json(base / 'manifest.json', manifest)
                return self.status(base, manifest)
        need(base.is_dir() and (base / 'manifest.json').is_file(), 'transfer_not_found')
        with FileLock(base / 'transfer.lock'):
            manifest = read_json(base / 'manifest.json')
            if action == 'status':
                return self.status(base, manifest)
            if action == 'chunk':
                index, offset = (request['file'], request['offset'])
                need(type(index) is int and 0 <= index < len(manifest['files']) and (type(offset) is int) and (offset >= 0), 'invalid_chunk_location')
                raw = base64.b64decode(request['data'], validate=True)
                need(0 < len(raw) <= CHUNK and digest(raw) == request['sha256'], 'chunk_hash_mismatch')
                need(offset + len(raw) <= manifest['files'][index]['size'], 'chunk_out_of_bounds')
                folder = base / ('chunks-%04d' % index)
                safe_path(folder).mkdir(exist_ok=True)
                target = folder / ('%016d.bin' % offset)
                if target.exists():
                    need(safe_path(target).read_bytes() == raw, 'chunk_conflict')
                else:
                    need(self.offset(base, index) == offset, 'noncontiguous_chunk')
                    import shutil
                    need(shutil.disk_usage(self.root).free >= len(raw) + 268435456, 'receiver_space_reserve')
                    new_bytes(target, raw)
                return dict(status='chunk_verified', offset=offset + len(raw))
            if action == 'commit':
                if (base / 'receipt.json').exists():
                    return read_json(base / 'receipt.json')
                status = self.status(base, manifest)
                need(status['offsets'] == [f['size'] for f in manifest['files']], 'transfer_incomplete')
                import shutil
                need(shutil.disk_usage(self.root).free >= sum((f['size'] for f in manifest['files'])) + 268435456, 'receiver_space_reserve')
                attempt = base / ('ready-' + str(uuid.uuid4()))
                attempt.mkdir()
                for i, f in enumerate(manifest['files']):
                    out = attempt / f['name']
                    safe_path(out.parent).mkdir(parents=True, exist_ok=True)
                    h = hashlib.sha256()
                    size = 0
                    with out.open('xb') as stream:
                        for chunk in sorted((base / ('chunks-%04d' % i)).glob('*.bin')) if f['size'] else []:
                            raw = safe_path(chunk).read_bytes()
                            stream.write(raw)
                            h.update(raw)
                            size += len(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    need(size == f['size'] and h.hexdigest() == f['sha256'], 'final_hash_mismatch')
                    check = hashlib.sha256()
                    with out.open('rb') as verify:
                        for block in iter(lambda: verify.read(1048576), b''):
                            check.update(block)
                    need(check.hexdigest() == f['sha256'], 'final_readback_mismatch')
                receipt = dict(status='verified', transfer_id=tid, manifest_sha256=digest(encoded(manifest)), files=len(manifest['files']), bytes=sum((f['size'] for f in manifest['files'])), ready=attempt.name, manifest=manifest)
                new_json(base / 'receipt.json', receipt)
                return receipt
            if action == 'download':
                receipt = read_json(base / 'receipt.json')
                i = request['file']
                offset = request['offset']
                need(type(i) is int and 0 <= i < len(manifest['files']) and (type(offset) is int) and (0 <= offset <= manifest['files'][i]['size']), 'invalid_download_location')
                p = safe_path(base / receipt['ready'] / manifest['files'][i]['name'])
                with p.open('rb') as stream:
                    stream.seek(offset)
                    raw = stream.read(CHUNK)
                return dict(status='data', data=base64.b64encode(raw).decode(), sha256=digest(raw), offset=offset + len(raw))
            raise Fault('data_action_denied')

    def offset(self, base, index):
        offset = 0
        for p in sorted((base / ('chunks-%04d' % index)).glob('*.bin')):
            need(int(p.stem) == offset, 'chunk_gap')
            offset += safe_path(p).stat().st_size
        return offset

    def status(self, base, manifest):
        if (base / 'receipt.json').exists():
            return read_json(base / 'receipt.json')
        return dict(status='receiving', transfer_id=base.name, offsets=[self.offset(base, i) for i in range(len(manifest['files']))], manifest_sha256=digest(encoded(manifest)))
