'Bounded protocol, append-only evidence, durable operations and restricted data.'
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import threading
import time
import uuid
MAX_FRAME = 1048576
MAX_TEXT = 65536
CHUNK = 262144


class Fault(Exception):
    pass


def need(value, code):
    if not value:
        raise Fault(code)


def uid(value):
    need(isinstance(value, str) and str(uuid.UUID(value)) == value, 'invalid_id')
    return value


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def safe_path(path):
    path = Path(path).absolute()
    need('..' not in path.parts, 'path_traversal')
    for part in [*reversed(path.parents), path]:
        if part.exists() or part.is_symlink():
            info = part.lstat()
            need(not stat.S_ISLNK(info.st_mode) and (not getattr(info, 'st_file_attributes', 0) & 1024), 'path_alias')
            if stat.S_ISREG(info.st_mode):
                need(info.st_nlink == 1, 'hard_link')
    return path


def new_bytes(path, raw):
    path = safe_path(path)
    with path.open('xb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    need(path.read_bytes() == raw, 'write_readback')


def new_json(path, obj):
    new_bytes(path, encoded(obj) + b'\n')


def read_json(path):
    p = safe_path(path)
    need(p.stat().st_size <= MAX_FRAME, 'record_too_large')
    return strict_json_loads(p.read_bytes())


class FileLock:

    def __init__(self, path):
        self.path = safe_path(path)

    def __enter__(self):
        self.file = self.path.open('a+b')
        if os.fstat(self.file.fileno()).st_size == 0:
            self.file.write(b'1')
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise Fault('already_running')
        return self

    def __exit__(self, *_):
        self.file.close()


class Journal:

    def __init__(self, root, recover_empty_tail=False):
        self.root = safe_path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.guard = threading.RLock()
        self.events = []
        paths = sorted(self.root.glob('*.json'))
        for index, p in enumerate(paths):
            try:
                e = read_json(p)
            except json.JSONDecodeError:
                need(recover_empty_tail and safe_path(p).read_bytes() == b'', 'invalid_journal_record')
                recovery = safe_path(self.root.parent / 'event-recovery')
                receipt = recovery / p.name
                need(p.stem == '%012d' % (len(self.events) + 1), 'journal_gap')
                if receipt.exists():
                    e = read_json(receipt)
                else:
                    need(index == len(paths) - 1, 'unrecorded_empty_interior_event')
                    recovery.mkdir(exist_ok=True)
                    e = dict(seq=len(self.events) + 1, at=time.time(), kind='local_empty_tail_preserved', source_file=p.name, source_sha256=digest(b''), automatic_reexecution=False)
                    new_json(receipt, e)
                need(set(e) == {'seq', 'at', 'kind', 'source_file', 'source_sha256', 'automatic_reexecution'} and e['kind'] == 'local_empty_tail_preserved' and (e['source_file'] == p.name) and (e['source_sha256'] == digest(b'')) and (e['automatic_reexecution'] is False), 'invalid_empty_tail_recovery')
            need(e['seq'] == len(self.events) + 1, 'journal_gap')
            self.events.append(e)

    def add(self, kind, **fields):
        with self.guard:
            event = dict(seq=len(self.events) + 1, at=time.time(), kind=kind, **fields)
            new_json(self.root / ('%012d.json' % event['seq']), event)
            self.events.append(event)
            return event


class Engine:
    """Only explicit send dispatches. Recovery observes; it never re-executes."""

    def __init__(self, root, runner, binding=None):
        self.root = safe_path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.log = Journal(self.root / 'events')
        self.runner = runner
        self.binding = binding
        self.mutex = threading.RLock()
        self.subscribers = []
        self.operations = {}
        self.sessions = {}
        self.busy = {}
        for event in self.log.events:
            self._apply(event)
        for op, item in list(self.operations.items()):
            if item['status'] in ('accepted', 'running'):
                self._record('execution_unknown', operation_id=op, conversation_id=item['conversation_id'], reason='receiver_restarted')

    def _apply(self, event):
        op = event.get('operation_id')
        if not op:
            return
        if event['kind'] == 'progress':
            from .progress import validate
            value = validate(event['progress'])
            if op in self.operations and self.operations[op]['status'] in ('accepted', 'running'):
                self.operations[op]['progress_detail'] = value
                self.operations[op]['seq'] = event['seq']
            return
        if event['kind'] == 'accepted':
            self.operations[op] = dict(event, status='accepted')
        elif op in self.operations:
            self.operations[op].update(event, status=event['kind'])
        item = self.operations[op]
        conv = item['conversation_id']
        if event['kind'] in ('accepted', 'running', 'execution_unknown'):
            self.busy[conv] = op
        elif event['kind'] == 'agent_completed':
            self.sessions[conv] = event['agent_session']
            self.busy.pop(conv, None)

    def _record(self, kind, **fields):
        with self.mutex:
            event = self.log.add(kind, **fields)
            self._apply(event)
            for sink in list(self.subscribers):
                try:
                    sink(dict(event=event))
                except (OSError, EOFError):
                    self.subscribers.remove(sink)
            return event

    def view(self, op):
        uid(op)
        with self.mutex:
            item = self.operations.get(op)
            if item is None:
                return dict(status='not_found', operation_id=op)
            return {k: v for k, v in item.items() if k not in ('text', 'request_hash', 'envelope')}

    def submit(self, request):
        envelope = request.get('envelope')
        if envelope is not None:
            from .message_v2 import validate
            need(self.binding is not None, 'structured_receiver_not_configured')
            task = validate(envelope, self.binding['target_label'], self.binding['policy_ref'])
            need(not task['inputs'], 'structured_input_resolver_required')
            request = dict(operation_id=envelope['operationId'], conversation_id=envelope['conversationId'], text=task['objective'])
        op, conv = (uid(request['operation_id']), uid(request['conversation_id']))
        text = request['text']
        need(isinstance(text, str) and 0 < len(text.encode()) <= MAX_TEXT, 'invalid_text')
        signature = digest(encoded(envelope if envelope is not None else dict(conversation_id=conv, text=text)))
        with self.mutex:
            if op in self.operations:
                need(self.operations[op]['request_hash'] == signature, 'operation_conflict')
                return self.view(op)
            need(conv not in self.busy, 'conversation_busy_or_unknown')
            need(sum((x['status'] in ('accepted', 'running') for x in self.operations.values())) < 4, 'worker_capacity')
            extra = dict(envelope=envelope) if envelope is not None else {}
            self._record('accepted', operation_id=op, conversation_id=conv, request_hash=signature, text=text, **extra)
            previous = self.sessions.get(conv)
            threading.Thread(target=self._run, args=(op, conv, text, previous), daemon=True).start()
            return self.view(op)

    def _run(self, op, conv, text, previous):
        self._record('running', operation_id=op, conversation_id=conv)
        try:
            envelope = self.operations[op].get('envelope')
            if envelope is not None:
                from .message_v2 import render, outcome
                task = envelope['message']['parts'][1]['data']
                need(not task['inputs'], 'structured_input_resolver_required')
                text = render(task, [], self.root / 'results' / op)
            if hasattr(self.runner, 'run_with_progress'):
                from .progress import Producer
                progress = Producer(lambda row: self._record('progress', operation_id=op, progress=row))
                session, answer = self.runner.run_with_progress(op, conv, text, previous, progress)
            elif hasattr(self.runner, 'run_operation'):
                session, answer = self.runner.run_operation(op, conv, text, previous)
            else:
                session, answer = self.runner(text, previous)
            need(isinstance(session, str) and isinstance(answer, str) and (len(answer.encode()) <= MAX_TEXT * 2), 'invalid_agent_result')
            extra = dict(task_result=outcome(answer, task['response'])) if envelope is not None else {}
            self._record('agent_completed', operation_id=op, conversation_id=conv, agent_session=session, answer=answer, **extra)
        except Exception as error:
            reason = str(error) if re.fullmatch('[A-Z0-9_]{1,160}', str(error)) else type(error).__name__
            self._record('execution_unknown', operation_id=op, conversation_id=conv, reason=reason)

    def handle(self, request, sink):
        action = request.get('action')
        if action == 'hello':
            cursor = request.get('after', 0)
            need(type(cursor) is int and 0 <= cursor <= len(self.log.events), 'invalid_cursor')
            with self.mutex:
                for event in self.log.events[cursor:]:
                    sink(dict(event=event))
                if sink not in self.subscribers:
                    self.subscribers.append(sink)
            extra = {}
            if self.binding is not None:
                from .message_v2 import card
                extra['capabilities'] = card(self.binding)
                extra['capabilities']['response_formats'] = ['structured-outcome/1', 'structured-outcome/2']
                extra['capabilities']['features'] = [f for f in extra['capabilities']['features'] if f != 'artifact_receipts']
            return dict(protocol='windows-worker-v1', status='ready', cursor=len(self.log.events), **extra)
        if action == 'send-structured':
            return self.submit(request)
        if action == 'send':
            return self.submit(request)
        if action == 'query':
            return self.view(request['operation_id'])
        if action == 'ping':
            return dict(status='alive')
        raise Fault('action_denied')


def relative(name):
    need(isinstance(name, str) and 0 < len(name) <= 240 and ('\\' not in name) and (':' not in name) and ('\x00' not in name), 'invalid_relative_name')
    p = PurePosixPath(name)
    need(not p.is_absolute() and str(p) == name and all((x not in ('', '.', '..') and (not x.startswith('.')) and (not x.endswith((' ', '.'))) for x in p.parts)), 'invalid_relative_name')
    for part in p.parts:
        need(not re.match('(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\\.|$)', part), 'reserved_name')
        need(part.lower() not in ('id_rsa', 'id_ed25519', 'authorized_keys', 'credentials', 'token', 'secrets') and (not part.lower().endswith(('.key', '.pem', '.p12', '.pfx'))), 'credential_name_denied')
    return p


def read_frame(stream):
    raw = stream.readline(MAX_FRAME + 1)
    if not raw:
        raise EOFError()
    need(len(raw) <= MAX_FRAME and raw.endswith(b'\n'), 'invalid_frame')
    value = strict_json_loads(raw)
    need(isinstance(value, dict), 'invalid_object')
    return value


def write_frame(stream, value):
    raw = encoded(value) + b'\n'
    need(len(raw) <= MAX_FRAME, 'frame_too_large')
    stream.write(raw)
    stream.flush()


def strict_json_loads(raw):

    def pairs(items):
        value = {}
        for key, item in items:
            need(key not in value, 'duplicate_json_key')
            value[key] = item
        return value

    def reject_constant(_):
        raise Fault('nonfinite_json')
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=reject_constant)
