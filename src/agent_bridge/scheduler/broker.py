"""Single-owner GPU Pool scheduling pass. The host owns admission and execution."""
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
import time
from uuid import UUID

from . import pool
from ..gpu import fingerprint, label
from ..protocol.core import need
from ..protocol.message_v2 import exact


def validate_request(request):
    """Accept only the data fields handed off by Bridge. Local policy is separate."""
    exact(request, {"id", "gpu", "task", "params"}, "invalid_pool_request")
    rid = request["id"]
    need(type(rid) is str and UUID(hex=rid).hex == rid, "invalid_pool_request_id")
    need(request["gpu"] == "auto", "pool_auto_required")
    label(request["task"])
    params = request["params"]
    need(type(params) is dict and len(params) <= 64, "invalid_pool_parameters")
    for key, value in params.items():
        label(key)
        need(type(value) is int and abs(value) < 2**63, "invalid_pool_parameter")


def completion_reason(process, deadline, cancelled=False):
    """Poll before considering late timeout or cancellation. Never signal a worker."""
    if process.poll() is not None:
        return "exited"
    if cancelled:
        return "cancelled"
    return "timeout" if time.monotonic() >= deadline else None


@dataclass
class DispatchPass:
    """One queue scan. Share only discovery, never the post-lock query.

    Create a new pass per scan. Supply trusted budgets and eligibility from
    the node, plus the IDs and fingerprints already in the durable journal.
    The caller keeps reservations until each assigned worker has exited.
    """
    registry: list
    lock_root: Path
    source: Callable = pool.read_snapshot
    known_ids: set = field(default_factory=set)
    known_fingerprints: set = field(default_factory=set)
    held: set = field(default_factory=set)
    last_used: dict = field(default_factory=dict)
    _cache: dict = field(default_factory=dict, init=False)

    def released(self, device_uuid):
        self.held.discard(device_uuid)
        self._cache.clear()

    def consider(self, request, *, required_bytes):
        validate_request(request)
        rid = request["id"]
        fp = fingerprint(request)
        if rid in self.known_ids or fp in self.known_fingerprints:
            return None, dict(state="reconcile")
        if required_bytes is None:
            return None, dict(state="not_admitted")
        available = [item for item in self.registry if item["uuid"] not in self.held]
        if not available:
            return None, dict(state="waiting_for_gpu", reason="no_unheld_gpu")
        reservation, result = pool.reserve(
            request, available, self.lock_root, required_bytes=required_bytes,
            source=self.source, last_used=self.last_used, scan_cache=self._cache,
        )
        if reservation is not None:
            device = reservation.device["uuid"]
            self.held.add(device)
            self.known_ids.add(rid)
            self.known_fingerprints.add(fp)
            self.last_used[device] = time.monotonic()
        return reservation, result
