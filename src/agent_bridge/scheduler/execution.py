"""One reviewed execution. The caller authenticates the peer before handing us data."""
from contextlib import contextmanager
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import time
from uuid import UUID

from .. import gpu
from ..protocol.core import digest, encoded, need, safe_path, uid
from ..protocol.message_v2 import exact
from . import broker, planning, pool

REQUEST = "bridge-run/1"
RECEIPT = "bridge-run-receipt/1"
TERMINAL = {"completed", "failed", "timeout", "not_started"}
DECLINED = {"expired", "quota", "capacity", "device", "duplicate_experiment"}


def checksum(value):
    return digest(encoded(value))


def checked_request(packet, target, node):
    """The review digest binds values. It is not proof of the caller's authority."""
    exact(packet, {"schema", "job", "decision", "approve_sha256"}, "invalid_execution_request")
    need(packet["schema"] == REQUEST and len(encoded(packet)) <= 32768, "invalid_execution_request")
    job, d = packet["job"], packet["decision"]
    need(type(job) is dict and type(d) is dict, "invalid_execution_request")
    auth = job["authorization"]
    need(type(auth) is dict and type(auth["targets"]) is list and
         1 <= len(auth["targets"]) <= 16 and target in auth["targets"], "unauthorized_execution")
    planning.validate_job(job, {gpu.label(t) for t in auth["targets"]})
    until = d["valid_until"]
    need(type(until) in (float, int) and math.isfinite(until) and 0 < until <= auth["expires_at"],
         "invalid_permit_deadline")
    expected = dict(schema=planning.PERMIT, operation_id=job["operation_id"],
                    experiment_sha256=planning.experiment(job), legacy_sha256=gpu.fingerprint(job),
                    target=gpu.label(target), node=gpu.label(node), generation=1, valid_until=until,
                    task_sha256=checksum(job), requires=job["requires"])
    need(encoded(expected) == encoded(d) and checksum(d) == packet["approve_sha256"],
         "execution_permit_mismatch")
    return d


def reference(d):
    return dict(operation_id=uid(d["operation_id"]), target=d["target"], node=d["node"],
                generation=d["generation"], experiment_sha256=d["experiment_sha256"],
                approve_sha256=checksum(d))


def receipt(d, state, **fields):
    body = dict(schema=RECEIPT, **reference(d), state=state, automatic_retry=False, **fields)
    return dict(body, receipt_sha256=checksum(body))


def verify(row, d):
    need(type(row) is dict, "invalid_execution_receipt")
    state = row["state"]
    fields = {}
    if state == "not_started":
        need(row["reason"] in DECLINED, "unknown_refusal")
        fields["reason"] = row["reason"]
    elif state in ("completed", "failed", "timeout"):
        card = row["assignment"]
        exact(card, {"uuid", "minor", "slot", "started_at"}, "invalid_assignment")
        need(gpu.GPU.fullmatch(card["uuid"]) and type(card["minor"]) is int and
             0 <= card["minor"] < 256 and type(card["slot"]) is int and 0 <= card["slot"] < 256,
             "invalid_execution_device")
        start = card["started_at"]
        code, result = row["exit_code"], row["result_sha256"]
        need(type(start) in (float, int) and 0 < start < d["valid_until"] and
             type(code) is int and -255 <= code <= 255 and (code == 0) == (state == "completed")
             and (state != "timeout" or code == 124), "invalid_worker_exit")
        need((type(result) is str and re.fullmatch("[0-9a-f]{64}", result))
             if state == "completed" else result is None, "invalid_result_digest")
        fields.update(assignment=card, exit_code=code, result_sha256=result)
    else:
        need(state in ("in_progress", "execution_unknown"), "invalid_execution_state")
    need(encoded(row) == encoded(receipt(d, state, **fields)), "execution_receipt_mismatch")
    return row


@dataclass(frozen=True)
class Policy:
    """Trusted local registration. Each slot has a fixed CPU/RAM envelope."""
    target: str
    node: str
    task: str
    versions: dict
    budget: dict
    slots: int
    registry: list
    lock_root: Path
    expires_at: int
    parameters: dict

    def admit(self, packet):
        d = checked_request(packet, self.target, self.node)
        job = packet["job"]
        need(job["task"] == self.task and job["versions"] == self.versions
             and job["requires"] == self.budget, "unregistered_workload")
        need(set(job["params"]) == set(self.parameters) and all(
            lo <= job["params"][name] <= hi for name, (lo, hi) in self.parameters.items()),
            "parameter_not_registered")
        need(type(self.slots) is int and 1 <= self.slots <= 256, "invalid_slot_count")
        return d

    def live(self, packet):
        now = time.time()
        end = min(self.expires_at, packet["job"]["authorization"]["expires_at"])
        return (now < packet["decision"]["valid_until"] <= now + 90
                and now + self.budget["runtime_seconds"] <= end)


@contextmanager
def locked(directory):
    """Nonblocking directory flock. A forked worker inherits the open description."""
    import fcntl
    fd = pool.safe_dir(directory)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def sync_dir(path):
    fd = pool.safe_dir(path)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Node:
    """One-shot Linux supervisor. No service, polling loop or automatic resubmission."""

    def __init__(self, root, policy, capacity, worker, source=pool.read_snapshot):
        self.root, self.policy = safe_path(root), policy
        self.capacity, self.worker, self.source = capacity, worker, source
        for directory in (self.root, self.root / "operations", self.root / "claims",
                          self.root / "slots", policy.lock_root):
            os.close(pool.safe_dir(directory))

    def paths(self, d):
        return (self.root / "operations" / uid(d["operation_id"]),
                self.root / "claims" / (d["experiment_sha256"] + ".json"))

    def peek(self, packet):
        d = self.policy.admit(packet)
        folder, claim = self.paths(d)
        if not folder.exists():
            return receipt(d, "execution_unknown")
        with locked(folder) as acquired:
            if not acquired:
                return receipt(d, "in_progress")
            intent = folder / "intent.json"
            if not intent.exists():
                return receipt(d, "execution_unknown")
            need(encoded(gpu.load(intent, 32768)) == encoded(packet), "operation_conflict")
            final = folder / "receipt.json"
            outcome = folder / "exit.json"
            if not final.exists() and not outcome.exists():
                return receipt(d, "execution_unknown")
            # A confirmed worker exit survives a crash before receipt delivery.
            row = verify(gpu.load(final if final.exists() else outcome, 4096), d)
            need(row["state"] in TERMINAL, "nonterminal_receipt")
            start = folder / "start.json"
            if row.get("reason") != "duplicate_experiment":
                need(encoded(gpu.load(claim, 4096)) == encoded(reference(d)), "claim_mismatch")
            if row["state"] == "not_started":
                need(not start.exists() and not outcome.exists(), "unexpected_start")
            else:
                need(encoded(gpu.load(outcome, 4096)) == encoded(row), "exit_mismatch")
                record = dict(**reference(d), assignment=row["assignment"])
                need(encoded(gpu.load(start, 4096)) == encoded(record), "start_mismatch")
            return row

    def execute(self, packet):
        d = self.policy.admit(packet)
        folder, claim = self.paths(d)
        # Existence alone prevents a second start, including after a partial write.
        try:
            folder.mkdir(mode=0o700)
        except FileExistsError:
            return self.peek(packet)
        sync_dir(folder.parent)
        with locked(folder) as acquired:
            need(acquired, "operation_busy_reconcile")
            planning.persist(folder / "intent.json", packet)
            try:
                planning.persist(claim, reference(d))
            except FileExistsError:
                return self.finish(folder, receipt(d, "not_started", reason="duplicate_experiment"))
            if not self.policy.live(packet):
                return self.finish(folder, receipt(d, "not_started", reason="expired"))
            for slot in range(self.policy.slots):
                with locked(self.root / "slots" / str(slot)) as held:
                    if held:
                        return self.run_slot(folder, packet, slot)
            return self.finish(folder, receipt(d, "not_started", reason="quota"))

    def run_slot(self, folder, packet, slot):
        policy, job, d = self.policy, packet["job"], packet["decision"]

        def decline(reason):
            return self.finish(folder, receipt(d, "not_started", reason=reason))

        if not self.capacity(policy.budget, slot):
            return decline("capacity")
        scan = broker.DispatchPass(policy.registry, policy.lock_root, source=self.source)
        request = dict(id=UUID(job["operation_id"]).hex, gpu="auto", task=job["task"], params=job["params"])
        lock, _ = scan.consider(request, required_bytes=policy.budget["min_free_mib"] * gpu.MIB)
        if lock is None:
            return decline("device")
        with lock:
            if not self.capacity(policy.budget, slot):
                return decline("capacity")
            if not policy.live(packet):
                return decline("expired")
            assignment = dict(uuid=lock.device["uuid"], minor=lock.device["minor"], slot=slot,
                              started_at=time.time())
            need(assignment["started_at"] < d["valid_until"], "deadline_reconcile")
            planning.persist(folder / "start.json", dict(**reference(d), assignment=assignment))
            need(policy.live(packet), "deadline_reconcile")
            # Only the node's trusted handler may run. It must wait for worker exit.
            state, code, result = self.worker(job, assignment, d["valid_until"])
            need(state in ("completed", "failed", "timeout"), "invalid_worker_outcome")
            row = verify(receipt(d, state, assignment=assignment,
                                 exit_code=code, result_sha256=result), d)
            planning.persist(folder / "exit.json", row)
            return self.finish(folder, row)

    @staticmethod
    def finish(folder, row):
        planning.persist(folder / "receipt.json", row)
        return row
