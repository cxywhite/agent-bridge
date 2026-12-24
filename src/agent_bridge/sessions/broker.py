'One local broker owns the work-session message connection.'
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid
from agent_bridge.protocol.core import Engine, Fault, FileLock, Journal, MAX_TEXT, digest, encoded, need, new_json, read_frame, read_json, uid, write_frame
from agent_bridge.platforms import ipc
from agent_bridge import diagnostics
from . import client_v2


def ssh_command(config, mode):
    need(mode in ('message', 'data'), 'invalid_channel')
    for key in ('host', 'user'):
        need(isinstance(config[key], str) and config[key] and (not config[key].startswith('-')) and all((c not in config[key] for c in '\r\n\x00')), 'invalid_endpoint')
    extra = ['-o', 'ProxyCommand=' + config['proxy_command']] if config.get('proxy_command') else []
    return ['ssh', '-F', 'NUL' if os.name == 'nt' else '/dev/null', '-T', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', *extra, '-o', 'StrictHostKeyChecking=yes', '-o', 'UpdateHostKeys=no', '-o', 'ClearAllForwardings=yes', '-o', 'ForwardAgent=no', '-o', 'ForwardX11=no', '-o', 'PermitLocalCommand=no', '-o', 'ControlMaster=no', '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=3', '-o', 'UserKnownHostsFile=' + config['known_hosts'], '-i', config['identity_file'], '-p', str(config['port']), '-l', config['user'], config['host'], 'bridge-' + mode + '-v1']


class WireClient:

    def __init__(self, config, on_event):
        self.lock = threading.Lock()
        self.pending = {}
        self.on_event = on_event
        self.closed = threading.Event()
        self.process = subprocess.Popen(ssh_command(config, 'message'), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        threading.Thread(target=self.reader, daemon=True).start()

    def reader(self):
        try:
            while True:
                frame = read_frame(self.process.stdout)
                if 'event' in frame:
                    self.on_event(frame['event'])
                elif frame.get('rid') in self.pending:
                    slot = self.pending[frame['rid']]
                    slot['result'] = frame['result']
                    slot['ready'].set()
        except (OSError, EOFError, Fault, ValueError):
            pass
        finally:
            self.closed.set()
            for slot in list(self.pending.values()):
                slot['ready'].set()

    def call(self, request, timeout=20):
        rid = str(uuid.uuid4())
        slot = {'ready': threading.Event()}
        self.pending[rid] = slot
        try:
            with self.lock:
                need(not self.closed.is_set(), 'connection_closed')
                write_frame(self.process.stdin, dict(request, rid=rid))
            need(slot['ready'].wait(timeout) and 'result' in slot, 'response_unknown')
            result = slot['result']
            if 'error' in result:
                code = diagnostics.public_code(result['error'])
                if code not in diagnostics.LEGACY_ERRORS:
                    code = "remote_error"
                with diagnostics.during("remote_policy" if code in diagnostics.POLICY else "transport"):
                    raise Fault(code)
            return result
        finally:
            self.pending.pop(rid, None)

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.process.terminate()
        self.closed.set()


class Simulated:

    def __init__(self, engine, on_event):
        self.engine = engine
        self.on_event = on_event
        self.closed = threading.Event()
        self.sink = lambda frame: on_event(frame['event'])

    def call(self, request, timeout=20):
        need(not self.closed.is_set(), 'connection_closed')
        return self.engine.handle(request, self.sink)

    def close(self):
        self.closed.set()
        with self.engine.mutex:
            if self.sink in self.engine.subscribers:
                self.engine.subscribers.remove(self.sink)


class Broker:

    def __init__(self, root, config):
        self.root = Path(root)
        self.config = dict(config)
        uid(config['pair_id'])
        self.v2_binding = client_v2.load_binding(self.root, config)
        self.peer = {}
        if self.v2_binding:
            self.config.update(target_label=self.v2_binding['target_label'], container_id_sha256=self.v2_binding['container_id_sha256'])
        self.log = Journal(self.root / 'events', recover_empty_tail=True)
        self.cv = threading.Condition(threading.RLock())
        self.cursor = 0
        self.results = {}
        self.intents = {}
        self.sent = set()
        self.connections = 0
        self.transport = None
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.started = time.time()
        self.deadline = time.monotonic() + config.get('session_seconds', 43200)
        for e in self.log.events:
            if e['kind'] == 'intent':
                self.intents[e['operation_id']] = e['request']
            elif e['kind'] == 'send_started':
                self.sent.add(e['operation_id'])
            elif e['kind'] == 'remote_event':
                self._apply(e['remote'])
        self.engine = None
        if config.get('backend') == 'simulated':
            need(config.get('synthetic_only') is True, 'simulation_marker_required')
            memory = {}

            def fake(text, previous):
                time.sleep(0.15)
                session = previous or str(uuid.uuid4())
                answer = memory.get(session, '') if text == 'recall' else text
                memory[session] = answer
                return (session, answer)
            self.engine = Engine(self.root / 'synthetic-worker', fake)
        self.manager = threading.Thread(target=self.manage, daemon=True)
        self.manager.start()

    def _apply(self, event):
        self.cursor = max(self.cursor, event['seq'])
        op = event.get('operation_id')
        if op:
            if event['kind'] == 'progress':
                from agent_bridge.protocol.progress import validate
                value = validate(event['progress'])
                current = self.results.get(op)
                if current and current['status'] in ('accepted', 'running'):
                    current.update(progress_detail=value, seq=event['seq'])
            elif event['kind'] == 'artifact_available':
                values = self.results.setdefault(op, {}).setdefault('artifacts', [])
                if not any((x['artifact_id'] == event['artifact']['artifact_id'] for x in values)):
                    values.append(event['artifact'])
            else:
                self.results.setdefault(op, {}).update(event, status=event['kind'])

    def event(self, event):
        with self.cv:
            if event['seq'] <= self.cursor:
                return
            need(event['seq'] == self.cursor + 1, 'remote_event_gap')
            self.log.add('remote_event', remote=event)
            self._apply(event)
            self.cv.notify_all()

    def manage(self):
        delay = 1
        while not self.stop.is_set() and time.monotonic() < self.deadline:
            transport = None
            try:
                held = []
                event_lock = threading.RLock()
                verified = [False]

                def gated_event(event, held=held, event_lock=event_lock, verified=verified):
                    with event_lock:
                        if verified[0]:
                            self.event(event)
                        else:
                            held.append(event)
                transport = Simulated(self.engine, gated_event) if self.engine else WireClient(self.config, gated_event)
                result = transport.call(dict(action='hello', after=self.cursor, pair_id=self.config['pair_id']))
                need(result.get('protocol') == 'windows-worker-v1', 'wrong_protocol')
                if not self.engine:
                    need(result.get('pair_id') == self.config['pair_id'], 'wrong_pair')
                if not self.engine and self.config.get('target_label'):
                    need(result.get('target_label') == self.config['target_label'] and result.get('container_id_sha256') == self.config['container_id_sha256'], 'wrong_target_identity')
                client_v2.verify_peer(self.v2_binding, result)
                with event_lock:
                    for event in held:
                        self.event(event)
                    verified[0] = True
                with self.cv:
                    self.peer = result
                    self.transport = transport
                    self.connections += 1
                    self.log.add('connected', connection_number=self.connections, target_label=result.get('target_label'), container_id_sha256=result.get('container_id_sha256'))
                    self.ready.set()
                    self.last_heartbeat = time.monotonic()
                    self.cv.notify_all()
                # Reconcile pending IDs without submitting them again.
                for op in list(self.intents):
                    if self.results.get(op, {}).get('status') != 'agent_completed':
                        result = transport.call(dict(action='query', operation_id=op))
                        self.merge_response(op, result)
                delay = 1
                while not self.stop.is_set() and time.monotonic() < self.deadline:
                    if transport.closed.wait(min(30, max(0, self.deadline - time.monotonic()))):
                        break
                    heartbeat = transport.call(dict(action='ping'), timeout=10)
                    if heartbeat.get('status') == 'alive':
                        self.last_heartbeat = time.monotonic()
            except (Fault, OSError, EOFError, ValueError):
                self.log.add('connection_unavailable')
            finally:
                self.ready.clear()
                with self.cv:
                    self.transport = None
                    self.cv.notify_all()
                if transport:
                    transport.close()
            if not self.stop.is_set():
                self.stop.wait(delay)
                delay = min(delay * 2, 30)
        self.log.add('work_session_closed')

    def view(self, op):
        result = self.results.get(op)
        if result:
            return {k: v for k, v in result.items() if k not in ('text', 'request_hash', 'envelope')}
        return dict(operation_id=op, status='delivery_unknown' if op in self.sent else 'prepared')

    def merge_response(self, op, result):
        """A delayed response must not replace a newer event received on the same wire."""
        with self.cv:
            current = self.view(op)
            need(result.get("operation_id") == op and type(result.get("status")) is str,
                 "operation_response_mismatch")
            previous, latest = current.get("seq", 0), result.get("seq", 0)
            need(type(previous) is type(latest) is int, "invalid_operation_sequence")
            if latest >= previous and (current["status"] != "agent_completed"
                                       or result["status"] == "agent_completed"):
                self.results[op] = result
            self.cv.notify_all()
            return self.view(op)

    def ask(self, request):
        with self.cv:
            if not self.manager.is_alive() and (not self.stop.is_set()):
                self.started = time.time()
                self.deadline = time.monotonic() + self.config.get('session_seconds', 43200)
                self.manager = threading.Thread(target=self.manage, daemon=True)
                self.manager.start()
        op = uid(request.get('operation_id') or str(uuid.uuid4()))
        for field in ('context', 'project', 'task'):
            need(isinstance(request.get(field), str) and 0 < len(request[field]) <= 200, 'missing_or_invalid_' + field)
        text = request.get('text')
        need(isinstance(text, str) and 0 < len(text.encode()) <= MAX_TEXT, 'invalid_text')
        conv = str(uuid.uuid5(uuid.UUID(self.config['pair_id']), encoded([request['context'], request['project'], request['task']]).decode()))
        intent = dict(operation_id=op, conversation_id=conv, text=text, context=request['context'], project=request['project'], task=request['task'])
        with self.cv:
            if op in self.intents:
                need(self.intents[op] == intent, 'operation_conflict')
                return self.view(op)
            need(not any((old['conversation_id'] == conv and self.view(old_op)['status'] != 'agent_completed' for old_op, old in self.intents.items())), 'conversation_has_unresolved_operation_use_original_id')
            self.log.add('intent', operation_id=op, request=intent)
            self.intents[op] = intent
        if not self.ready.wait(12):
            return self.view(op)
        return self.dispatch(op)

    def dispatch(self, op):
        with self.cv:
            need(op in self.intents, 'unknown_operation')
            need(op not in self.sent, 'query_original_operation_required')
            need(self.transport is not None, 'connection_unavailable')
            if 'envelope' in self.intents[op]:
                client_v2.verify_peer(self.v2_binding, self.peer)
            self.log.add('send_started', operation_id=op)
            self.sent.add(op)
            transport = self.transport
            intent = self.intents[op]
        try:
            result = transport.call(client_v2.wire_request(intent))
            return self.merge_response(op, result)
        except (Fault, OSError, EOFError):
            return self.view(op)

    def error_report(self, request, exc):
        # A supplied ID alone is not proof that a record exists.
        action = request.get("action")
        op = diagnostics.identifier(request.get("operation_id"))
        with self.cv:
            if op and op in self.intents:
                exc.operation_id = op
                if action in ("ask", "dispatch", "continue-task"):
                    status = self.view(op)["status"]
                    if status in ("accepted", "running", "agent_completed", "execution_unknown"):
                        exc.submission = "submitted"
                    elif op not in self.sent:
                        exc.submission = "not_submitted"
        return diagnostics.describe(exc, action)

    def handle(self, request):
        action = request.get('action')
        if action == 'status':
            return dict(connected=self.ready.is_set(), connections=self.connections, operations=len(self.intents), session_started=self.started, expires_in=max(0, int(self.deadline - time.monotonic())), backend=self.config.get('backend', 'ssh'), target_label=self.config.get('target_label'))
        if action == 'capabilities':
            need(self.ready.wait(12), 'connection_unavailable')
            return self.peer.get('capabilities', {})
        if action == 'attach-artifact':
            need(self.ready.wait(12), 'connection_unavailable')
            client_v2.verify_peer(self.v2_binding, self.peer)
            need('artifact_receipts' in self.peer.get('capabilities', {}).get('features', []),
                 'artifact_capability_missing')
            return self.transport.call(dict(action='attach-artifact', operation_id=uid(request['operation_id']), transfer_id=uid(request['transfer_id'])))
        if action == 'continue-task':
            return client_v2.continue_task(self, request)
        if action == 'ask':
            if self.v2_binding and request.get('message_format', 'v2') == 'v2':
                return client_v2.ask(self, request)
            need('contract' not in request, 'legacy_contract_not_supported')
            return self.ask(request)
        if action == 'tasks':
            return [dict(operation_id=op, **{k: v for k, v in intent.items() if k not in ('operation_id', 'text', 'envelope')}, status=self.view(op)['status']) for op, intent in self.intents.items()]
        if action == 'dispatch':
            return self.dispatch(uid(request['operation_id']))
        if action in ('query', 'wait'):
            op = uid(request['operation_id'])
            need(op in self.intents, 'unknown_operation')
            if action == 'query':
                with self.cv:
                    transport = self.transport if self.ready.is_set() else None
                if transport is None:
                    return self.view(op)
                with diagnostics.during("transport", "not_submitted"):
                    result = transport.call(dict(action='query', operation_id=op))
                return self.merge_response(op, result)
            if action == 'wait':
                timeout = request.get('timeout', 180)
                need(type(timeout) in (int, float) and 0 < timeout <= 1800, 'invalid_timeout')
                started = time.monotonic()
                deadline = started + timeout
                with self.cv:
                    initial = self.view(op).get("seq")
                    while self.view(op)['status'] not in ('agent_completed', 'execution_unknown'):
                        left = deadline - time.monotonic()
                        if left <= 0:
                            break
                        self.cv.wait(left)
                    row = self.view(op)
                    seq = row.get("seq")
                    advanced = seq > initial if type(initial) is type(seq) is int else None
                    elapsed = time.monotonic() - started
                    heartbeat = getattr(self, 'last_heartbeat', None)
                    return diagnostics.wait_result(row, elapsed, expired=elapsed >= timeout,
                                                   connected=self.ready.is_set(), advanced=advanced,
                                                   heartbeat_age=None if heartbeat is None else max(0, time.monotonic()-heartbeat))
            return self.view(op)
        if action == 'reconnect':
            if self.transport:
                self.transport.close()
            return dict(status='connection_closing_tasks_preserved')
        if action == 'stop':
            self.stop.set()
            if self.transport:
                self.transport.close()
            return dict(status='message_connection_closed_tasks_preserved')
        raise Fault('ipc_action_denied')


def serve(root, config):
    root = Path(root)
    with FileLock(root / 'broker.lock'):
        auth = ipc.key(root)
        listener = ipc.SecureListener(ipc.address(root))
        broker = Broker(root, config)

        def client(conn):
            try:
                ipc.authenticate_server(conn, auth)
                req = ipc.receive(conn)
                try:
                    answer = {'result': broker.handle(req)}
                except (Fault, KeyError, ValueError, TypeError, OSError, EOFError) as error:
                    answer = broker.error_report(req, error)
                ipc.send(conn, answer)
            except (OSError, EOFError, ValueError, connection_auth_error()):
                pass
            finally:
                conn.close()
        try:
            while not broker.stop.is_set():
                conn = listener.accept()
                if conn is None:
                    continue
                threading.Thread(target=client, args=(conn,), daemon=True).start()
        finally:
            listener.close()
            broker.stop.set()
            broker.manager.join(timeout=30)


def connection_auth_error():
    from multiprocessing import AuthenticationError
    return AuthenticationError


def run():
    root = Path(sys.argv[1]).resolve()
    serve(root, read_json(root / 'config.json'))
