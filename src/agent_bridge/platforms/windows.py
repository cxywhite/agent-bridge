'Current-user Windows named pipes; JSON bytes, never pickle.'
import ctypes
from ctypes import wintypes as W
import hashlib
import json
import os
from pathlib import Path
from multiprocessing import connection
from agent_bridge.protocol.core import Fault, encoded, MAX_FRAME, need, new_bytes, safe_path


def sid():
    adv = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    token = W.HANDLE()
    kernel.GetCurrentProcess.restype = W.HANDLE
    adv.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, ctypes.POINTER(W.HANDLE)]
    adv.GetTokenInformation.argtypes = [W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD, ctypes.POINTER(W.DWORD)]
    kernel.CloseHandle.argtypes = [W.HANDLE]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    need(adv.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)), 'token_query_failed')
    size = W.DWORD()
    try:
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        need(adv.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)), 'token_info_failed')
        pointer = ctypes.c_void_p.from_buffer(buf).value
        out = W.LPWSTR()
        adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(W.LPWSTR)]
        need(adv.ConvertSidToStringSidW(pointer, ctypes.byref(out)), 'sid_failed')
        value = out.value
        kernel.LocalFree(ctypes.cast(out, ctypes.c_void_p))
        return value
    finally:
        kernel.CloseHandle(token)


def descriptor(inherit=False):
    adv = ctypes.WinDLL('advapi32', use_last_error=True)
    out = ctypes.c_void_p()
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [W.LPCWSTR, W.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    flags = 'OICI' if inherit else ''
    need(adv.ConvertStringSecurityDescriptorToSecurityDescriptorW('D:P(A;' + flags + ';GA;;;SY)(A;' + flags + ';GA;;;' + sid() + ')', 1, ctypes.byref(out), None), 'security_descriptor_failed')
    return out


class SA(ctypes.Structure):
    _fields_ = [('nLength', W.DWORD), ('lpSecurityDescriptor', ctypes.c_void_p), ('bInheritHandle', W.BOOL)]


def secure_directory(path):
    """The restrictive descriptor applies only while creating a new directory."""
    path = safe_path(path)
    if path.exists():
        return
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    sd = descriptor(True)
    sa = SA(ctypes.sizeof(SA), sd, False)
    kernel.CreateDirectoryW.argtypes = [W.LPCWSTR, ctypes.POINTER(SA)]
    try:
        need(kernel.CreateDirectoryW(str(path), ctypes.byref(sa)), 'private_directory_creation_failed')
    finally:
        kernel.LocalFree(sd)


def address(root):
    identity = sid() + '|' + str(Path(root).resolve()).lower()
    return '\\\\.\\pipe\\windows-worker-' + hashlib.sha256(identity.encode()).hexdigest()[:24]


def key(root):
    private = Path(root) / 'private'
    secure_directory(private)
    p = private / 'ipc.auth'
    if not p.exists():
        try:
            new_bytes(p, os.urandom(32))
        except FileExistsError:
            pass
    value = safe_path(p).read_bytes()
    need(len(value) == 32, 'invalid_ipc_key')
    return value


class SecureListener(connection.PipeListener):

    def _new_handle(self, first=False):
        import _winapi
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        sd = descriptor()
        sa = SA(ctypes.sizeof(SA), sd, False)
        kernel.CreateNamedPipeW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.DWORD, ctypes.POINTER(SA)]
        kernel.CreateNamedPipeW.restype = W.HANDLE
        flags = _winapi.PIPE_ACCESS_DUPLEX | _winapi.FILE_FLAG_OVERLAPPED
        if first:
            flags |= _winapi.FILE_FLAG_FIRST_PIPE_INSTANCE
        try:
            handle = kernel.CreateNamedPipeW(self._address, flags, 4 | 2 | 8, 255, 65536, 65536, 0, ctypes.byref(sa))
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            return handle
        finally:
            kernel.LocalFree(sd)


def authenticate_server(conn, auth):
    connection.deliver_challenge(conn, auth)
    connection.answer_challenge(conn, auth)


def connect(root):
    return connection.Client(address(root), family='AF_PIPE', authkey=key(root))


def send(conn, value):
    raw = encoded(value)
    need(len(raw) <= MAX_FRAME, 'ipc_frame_limit')
    conn.send_bytes(raw)


def receive(conn):
    from agent_bridge.protocol.core import strict_json_loads
    result = strict_json_loads(conn.recv_bytes(MAX_FRAME))
    need(isinstance(result, dict), 'ipc_object_required')
    return result


def spawn_options():
    import subprocess
    return dict(creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
