'Connect to the per-user broker for a given state directory.'
from pathlib import Path
import os, subprocess, sys, time, uuid
from agent_bridge.protocol.core import FileLock, Fault, need
from agent_bridge.platforms import ipc
BASE = Path(__file__).resolve().parent


def ensure(root):
    need((root / 'config.json').is_file(), 'local_configuration_required')
    try:
        return ipc.connect(root)
    except OSError:
        pass
    try:
        with FileLock(root / 'startup.lock'):
            try:
                return ipc.connect(root)
            except OSError:
                pass
            logs = root / 'logs'
            logs.mkdir(exist_ok=True)
            log = (logs / ('broker-' + str(uuid.uuid4()) + '.log')).open('xb')
            subprocess.Popen([sys.executable, '-B', '-I', str(BASE / '_start.py'), str(root)], stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=BASE, close_fds=True, **ipc.spawn_options())
            log.close()
    except Fault as error:
        if str(error) != 'already_running':
            raise
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        try:
            return ipc.connect(root)
        except OSError:
            time.sleep(0.1)
    raise Fault('broker_start_failed_check_retained_log')


def call(root, request, start=True):
    conn = ensure(root) if start else ipc.connect(root)
    try:
        ipc.send(conn, request)
        timeout = request.get('timeout', 25) + 20
        need(conn.poll(timeout), 'local_response_unknown_query_original_operation')
        answer = ipc.receive(conn)
        if 'error' in answer:
            raise Fault(answer['error'])
        return answer['result']
    finally:
        conn.close()
        if os.name == 'nt' and request.get('action') == 'stop':
            try:
                ipc.connection.PipeClient(ipc.address(root)).close()
            except OSError:
                pass
