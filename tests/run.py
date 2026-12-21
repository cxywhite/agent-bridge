"""Run from a checkout with python -I -B tests/run.py."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]


def offline(event, args):
    if event in {"socket.bind", "socket.connect"}:
        address = args[1]
        if sys.platform == "linux" and isinstance(address, bytes) and address.startswith(b"\x00agent-bridge-test-"):
            return
        raise RuntimeError("Only isolated local IPC permitted")
    if event in {"subprocess.Popen", "os.system"}:
        raise RuntimeError("No external process in unit tests")


if __name__ == "__main__":
    sys.addaudithook(offline)
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
