"""Start the broker in isolation for a source tree or installed package."""
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from agent_bridge.sessions.broker import run
    run()
