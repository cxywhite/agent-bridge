"""Linux local IPC. Abstract sockets leave no filesystem names behind."""
import hashlib
import os
from multiprocessing import connection
import socket
import struct

from agent_bridge.protocol.core import (
    MAX_FRAME, encoded, need, safe_path, strict_json_loads,
)


def private_dir(root):
    root = safe_path(root)
    st = root.stat()
    need(root.is_dir() and st.st_uid == os.geteuid() and not st.st_mode & 0o077,
         "private_runtime_required")
    return root


def key(root):
    folder = private_dir(root) / "private"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = safe_path(private_dir(folder) / "ipc.auth")
    if not path.exists():
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as stream:
                raw = os.urandom(32)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            need(path.read_bytes() == raw, "write_readback")
    st = path.stat()
    need(st.st_uid == os.geteuid() and not st.st_mode & 0o077 and st.st_size == 32
         and path.is_file(), "invalid_ipc_key")
    return path.read_bytes()


def address(root):
    seed = f"{os.geteuid()}:{private_dir(root)}"
    return b"\0agent-bridge-" + hashlib.sha256(seed.encode()).hexdigest().encode()


def checked(sock):
    raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _, uid, _ = struct.unpack("3i", raw)
    if uid != os.geteuid():
        raise PermissionError("wrong_local_user")
    sock.setblocking(True)
    return connection.Connection(sock.detach())


class SecureListener:
    def __init__(self, name):
        self.sock = socket.socket(socket.AF_UNIX)
        try:
            self.sock.bind(name)
            self.sock.listen(16)
            self.sock.settimeout(0.5)
        except BaseException:
            self.close()
            raise

    def accept(self):
        try:
            sock, _ = self.sock.accept()
            with sock:
                return checked(sock)
        except (TimeoutError, PermissionError):
            return None

    def close(self):
        self.sock.close()


def authenticate_server(conn, auth):
    connection.deliver_challenge(conn, auth)
    connection.answer_challenge(conn, auth)


def connect(root):
    auth = key(root)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.connect(address(root))
        conn = checked(sock)
    try:
        connection.answer_challenge(conn, auth)
        connection.deliver_challenge(conn, auth)
        return conn
    except BaseException:
        conn.close()
        raise


def send(conn, value):
    raw = encoded(value)
    need(len(raw) <= MAX_FRAME, "ipc_frame_limit")
    conn.send_bytes(raw)


def receive(conn):
    obj = strict_json_loads(conn.recv_bytes(MAX_FRAME))
    need(isinstance(obj, dict), "ipc_object_required")
    return obj


def spawn_options():
    return {"start_new_session": True}
