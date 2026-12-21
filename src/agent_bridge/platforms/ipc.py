"""Select only the current system's local IPC implementation."""
import sys
if sys.platform == "win32":
    from .windows import (key, address, SecureListener, authenticate_server,
                          connect, send, receive, spawn_options, connection)
elif sys.platform == "linux":
    from .linux import (key, address, SecureListener, authenticate_server,
                        connect, send, receive, spawn_options, connection)
else:
    raise RuntimeError("Unsupported IPC platform")
