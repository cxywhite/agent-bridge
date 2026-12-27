"""Build Router v1 rows from already-authorized Observer snapshots."""
import time

from ..gpu import label, records, timing
from ..protocol.core import need


def aggregate(snapshots, now=None):
    """Bind each supplied snapshot to its expected node. Never start SSH."""
    now = time.time() if now is None else now
    need(1 <= len(snapshots) <= 16, "invalid_observer_count")
    rows = []
    for expected, snap in snapshots.items():
        label(expected)
        if snap is None:
            rows.append(dict(node=expected, status="unavailable", received_at=now))
            continue
        need(type(snap) is dict and snap.get("schema") == "gpu-observer/1"
             and snap.get("node") == expected, "observer_identity_mismatch")
        valid_until, reason = timing(snap, None, now)
        if reason:
            rows.append(dict(node=expected, status="stale", reason=reason, received_at=now))
            continue
        rows.append(dict(node=expected, status="ok", received_at=now,
                         valid_until=valid_until, snapshot=snap))
    result = dict(schema="gpu-router/1", nodes=rows)
    records([result])
    return result
