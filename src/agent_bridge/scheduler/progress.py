"""Bounded progress evidence. Sampling is separate from the execution decision."""
import os
from collections import deque
from uuid import uuid4

from ..protocol.core import digest, encoded, need, safe_path, uid
from . import attempts, coordinator, planning
from .. import gpu

STEPS = ("initializing", "cuda_ready", "allocated", "first_work", "weights_ready",
         "warming", "running", "exited", "released")
PROCESS = str(uuid4())
# Every reserved slot can hold the intent and a final summary even at 32 cards.
SLOT_BYTES = 65536


class Evidence:
    """One private directory per node, with exclusive allocation across processes."""
    def __init__(self, root, max_bytes, max_files, daily_bytes=8 * gpu.MIB):
        self.root = coordinator.private(root)
        self.limit = min(attempts.number(max_bytes) // SLOT_BYTES,
                         attempts.number(max_files) // 2, 4096)
        self.daily_limit = attempts.number(daily_bytes) // SLOT_BYTES
        self.count = self.used_today = 0
        self.day = -1
        starts, ends = set(), set()
        for entry in self.root.iterdir():
            need(entry.suffix in (".begin", ".end") and len(entry.stem) == 6
                 and entry.stem.isascii() and entry.stem.isdecimal()
                 and 1 <= int(entry.stem) <= self.limit and safe_path(entry).is_file()
                 and 0 < entry.stat().st_size <= SLOT_BYTES // 2, "trace_directory_reconcile")
            (starts if entry.suffix == ".begin" else ends).add(int(entry.stem))
        need(ends <= starts and starts == set(range(1, len(starts)+1)), "trace_directory_reconcile")
        self._refresh()
        need(self.count >= len(starts), "trace_directory_reconcile")

    def _refresh(self):
        # Read each immutable header once, including slots left incomplete by a crash.
        while self.count < self.limit:
            path = self.root / f"{self.count+1:06d}.begin"
            if not os.path.lexists(path):
                break
            header = gpu.load(path, SLOT_BYTES // 2)
            day = attempts.number(header["at"][1]) // 86_400_000_000
            need(header["schema"] == "bridge-progress/1" and day >= self.day,
                 "trace_directory_reconcile")
            self.used_today = self.used_today + 1 if day == self.day else 1
            self.day = day
            self.count += 1

    def available(self, wall):
        self._refresh()
        day = attempts.number(int(wall())) // 86400
        used = self.used_today if day == self.day else 0
        return day >= self.day and self.count < self.limit and used < self.daily_limit

    def begin(self, ticket, group, wall, monotonic):
        trace = Trace(ticket, group, wall, monotonic)
        # Charge the whole slot to its UTC start day, reserving the exit even across midnight.
        need(self.available(lambda: trace.header["at"][1] // 1_000_000), "trace_capacity")
        path = self.root / f"{self.count+1:06d}.begin"
        planning.persist(path, trace.header)
        trace.destination = path.with_suffix(".end")
        return trace

    def read(self, slot):
        path = self.root / f"{attempts.number(slot, 1):06d}.begin"
        header = gpu.load(path, SLOT_BYTES // 2)
        if not path.with_suffix(".end").exists():
            return dict(header=header, state="incomplete")
        row = gpu.load(path.with_suffix(".end"), SLOT_BYTES // 2)
        need(row["header"] == header and row["sha256"] == attempts.checksum(
            dict(header=header, records=row["records"])), "trace_reconcile")
        return dict(row, state="recorded")


class Trace:
    """Worker reports successful milestones. A sample never stops the worker."""
    def __init__(self, ticket, group, wall, monotonic):
        self.wall, self.monotonic = wall, monotonic
        self.destination = None
        self.sequence = 0
        self.keys = {u: digest(u.lower().encode("ascii")) for u in group}
        self.header = dict(schema="bridge-progress/1", attempt_id=uid(ticket["attempt_id"]),
                           job_id=ticket["job_id"], generation=ticket["generation"],
                           ticket=attempts.checksum(ticket), target=ticket["target"],
                           process_epoch=PROCESS, supervisor_pid=os.getpid(),
                           devices=sorted(self.keys.values()), at=self.stamp())
        self.records = {k: {} for k in self.keys.values()}
        self.recent = deque(maxlen=32)

    def stamp(self):
        self.sequence += 1
        return [int(self.monotonic()*1_000_000), int(self.wall()*1_000_000), self.sequence]

    def worker(self, uuid, pid, created_us):
        """Record a verified local worker identity, never another user's process."""
        record = self.records[self.keys[uuid]]
        identity = [attempts.number(pid, 1), attempts.number(created_us, 1)]
        need(record.setdefault("worker", identity) == identity, "worker_identity_changed")

    def __call__(self, uuid, step):
        need(step in STEPS and uuid in self.keys, "invalid_progress")
        record = self.records[self.keys[uuid]]
        if step not in record:
            record[step] = self.stamp()

    def observe(self, uuid, other_load):
        """True/False only for attributable load. Unknown breaks the observation interval."""
        record = self.records[self.keys[uuid]]
        point = self.stamp()
        self.recent.append((point, self.keys[uuid], other_load is True))
        if other_load is False:
            record["clear"] = point
        elif other_load is True:
            if "seen" not in record:
                record["previous"] = record.get("clear")
                record["seen"] = point
            record["last_seen"] = point
            record["count"] = min(2**31-1, record.get("count", 0) + 1)
        else:
            record["clear"] = None

    def order(self, uuid):
        r = self.records[self.keys[uuid]]
        if not all(r.get(k) for k in ("allocated", "seen", "previous")):
            return "unknown"
        if r["allocated"][0] < r["previous"][0] < r["seen"][0]:
            return "allocated_before_observed_transition"
        if r["previous"][0] < r["seen"][0] < r["allocated"][0]:
            return "observed_transition_before_allocation"
        return "unknown"

    def all(self, step):
        for uuid in self.keys:
            self(uuid, step)

    def finish(self):
        self.all("released")
        if self.destination is not None:
            row = dict(header=self.header, records=self.records)
            row["sha256"] = attempts.checksum(row)
            need(len(encoded(row)) < SLOT_BYTES // 2, "trace_capacity")
            planning.persist(self.destination, row)


def eligible_again(status, now):
    """Keep original queue ordering. Only a confirmed retryable attempt can back off."""
    if status["state"] != "waiting":
        return False
    if not status["generation"]:
        return True
    ticket = status["ticket"]
    attempts.validate_receipt(ticket, status["receipt"])
    return now >= status["ack_at"] + min(60, 2 ** min(status["generation"] - 1, 6))
