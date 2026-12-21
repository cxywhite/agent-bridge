"""Source checkout CLI. The checkout owns its private route table."""
from pathlib import Path
import sys

if __name__ == "__main__":
    root = Path(__file__).resolve().parent
    sys.path.insert(0, str(root / "src"))
    from agent_bridge.cli import main
    raise SystemExit(main(registry=root / ".local" / "registry.json"))
