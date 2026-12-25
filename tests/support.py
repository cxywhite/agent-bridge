"""Synthetic fixtures only. Retain individual cases for inspection."""
from pathlib import Path
from uuid import uuid4

from agent_bridge.protocol.core import new_json


def fixture():
    case = Path(__file__).resolve().parent / ".artifacts" / uuid4().hex
    # A case can serve directly as a private client runtime or scheduler ledger.
    case.mkdir(mode=0o700, parents=True)
    return case


def pairing(root):
    pair = str(uuid4())
    new_json(root / "config.json", dict(
        pair_id=pair, backend="ssh", target_label="demo",
        allowed_local_roots=[str(root / "samples")],
    ))
    new_json(root / "protocol-v2.json", dict(
        pair_id=pair, target_label="demo", container_id_sha256="a" * 64,
        policy_ref="sha256:" + "b" * 64,
    ))
