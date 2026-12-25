"""Opt-in, single-threaded node supervisor. Only owner-injected handlers run."""
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass
import math
import time

from .. import gpu
from ..protocol.core import Fault, need
from . import attempts, pool, progress


@dataclass(frozen=True)
class Handler:
    registration: attempts.Registration
    authorize: object  # (job) -> True iff the node's approval and versions still match
    prepare: object    # (job) -> context manager owning CPU-side state
    run: object        # (prepared, devices, progress) -> tuple of final per-device exit codes
    permitted: object = None  # optional local (job) -> frozenset of reviewed device UUIDs
    guarded: bool = False  # pass a final, local launch check to a dedicated process adapter
    recheck: object = None  # optional, validate cached inputs before taking device locks


def rank_preparation(targets, estimates):
    """Keep caller preference unless every option has data and the gain is material."""
    if len(targets) < 2 or any(estimates.get(t) is None for t in targets):
        return targets
    ordered = sorted(targets, key=estimates.get)
    best, first = estimates[ordered[0]], estimates[targets[0]]
    return ordered if first-best >= max(100, first*.1) else targets


class ReadyCache:
    """Declared CPU/RAM cost stays charged until the cache releases the handle."""
    def __init__(self, cores, mib, ttl, monotonic=time.monotonic):
        self.cores = attempts.number(cores, 1)
        self.mib = attempts.number(mib, 1)
        self.ttl = attempts.number(ttl, 1)
        self.now = monotonic
        self.items = {}
        self.profiles = {}
        self.hits = self.loads = 0

    def estimate(self, job):
        key = attempts.checksum([job["task"], job["versions"]])
        sample = self.profiles.get(key)
        if sample and 0 <= self.now()-sample[0] < 300:
            return sample[1]

    def _record(self, job, started, finished):
        duration = (finished-started)*1000
        if not 0 < duration <= 300000:
            return
        key = attempts.checksum([job["task"], job["versions"]])
        previous = self.estimate(job)
        self.profiles.pop(key, None)
        if len(self.profiles) >= 32:
            self.profiles.pop(next(iter(self.profiles)))
        self.profiles[key] = (finished, duration if previous is None else (duration+previous)/2)

    def sweep(self, capacity):
        self.expire()
        for op, record in list(self.items.items()):
            try:
                ok = capacity(deepcopy(record["requires"])) is True
            except (OSError, ValueError, Fault):
                ok = False
            if not ok:
                self.release(op)

    def release(self, op):
        record = self.items.pop(op, None)
        if record:
            record["stack"].close()

    def close(self):
        for op in list(self.items):
            self.release(op)

    def expire(self):
        now = self.now()
        for op, item in list(self.items.items()):
            if not item["created"] <= now < item["created"] + self.ttl:
                self.release(op)

    def prepare(self, job, handler):
        self.expire()
        op = job["operation_id"]
        if op in self.items:
            record = self.items[op]
            if record["handler"] is not handler or record["digest"] != attempts.checksum(job):
                self.release(op)
                raise Fault("preparation_changed")
            if handler.recheck is not None:
                try:
                    need(handler.recheck(record["value"]) is True, "preparation_changed")
                except Exception:
                    self.release(op)
                    raise
            self.hits += 1
            return True
        cpu, mem = (job["requires"][k] for k in ("cpu_cores", "memory_mib"))
        if (cpu + sum(r["cpu"] for r in self.items.values()) > self.cores or
                mem + sum(r["mem"] for r in self.items.values()) > self.mib):
            return False
        with ExitStack() as stack:
            start = self.now()
            value = stack.enter_context(handler.prepare(deepcopy(job)))
            created = self.now()
            self._record(job, start, created)
            self.loads += 1
            self.items[op] = dict(created=created, handler=handler, value=value, cpu=cpu,
                                  requires=deepcopy(job["requires"]), digest=attempts.checksum(job),
                                  mem=mem, stack=stack.pop_all())
        return True


class LocalNode:
    """A trusted host owns this object, the device registry and the approval checks."""
    def __init__(self, gate, handlers, cache, registry, locks, source, capacity, *,
                 node_id, wall=time.time, monotonic=time.monotonic, reserve=pool.reserve, evidence=None,
                 clock_bounds=lambda: (0, 0)):
        # Same-clock default for an in-process coordinator only. Remote adapters must
        # supply trusted bounds on coordinator time minus local time, or return None.
        self.node_id = gpu.label(node_id)
        self.clock_bounds = clock_bounds
        self.evidence = evidence
        self.gate, self.target = gate, gate.target
        self.handlers, self.cache = dict(handlers), cache
        self.source, self.capacity = source, capacity
        self.locks, self.reserve = locks, reserve
        self.wall, self.monotonic = wall, monotonic
        self.devices = {r["uuid"]: deepcopy(r) for r in registry}
        need(1 <= len(self.devices) == len(registry) <= 32
             and all(type(r["minor"]) is int and 0 <= r["minor"] < 256 for r in registry)
             and len({r["minor"] for r in registry}) == len(registry)
             and len({u.lower() for u in self.devices}) == len(registry)
             and all(gpu.GPU.fullmatch(u) for u in self.devices), "invalid_device_registry")
        self.last_busy = {}

    def interval(self):
        bounds = self.clock_bounds()
        if bounds is None:
            return None
        low, high = bounds
        need(all(type(v) in (int, float) and math.isfinite(v) for v in bounds)
             and low <= high, "invalid_clock_bounds")
        wall = self.wall()
        return math.floor(wall + low), math.ceil(wall + high)

    def live_at_node(self, job, ticket):
        window = self.interval()
        return (window is not None and attempts.live(job, ticket, window[0])
                and attempts.live(job, ticket, window[1]))

    def permitted(self, job):
        handler = self.handlers[job["operation_id"]]
        if handler.permitted is None:
            return self.devices.keys()
        permitted = handler.permitted(deepcopy(job))
        need(type(permitted) is frozenset and permitted <= self.devices.keys(),
             "invalid_device_scope")
        return permitted

    def allowed(self, job):
        op = job["operation_id"]
        handler = self.handlers.get(op)
        if handler is None or (handler.guarded and (handler.permitted is None or self.evidence is None)):
            return False
        policy = handler.registration
        policy.check(job)
        auth = job["authorization"]
        window = self.interval()
        return (window is not None and self.target in auth["targets"]
                and policy.fixed in (None, self.target)
                and window[1] + job["requires"]["runtime_seconds"] <= auth["expires_at"]
                and handler.authorize(deepcopy(job)) is True
                and len(self.permitted(job)) >= policy.cards)

    def prepare(self, job):
        self.cache.sweep(self.capacity)
        if not self.allowed(job):
            self.cache.release(job["operation_id"])
            return False
        if self.capacity(deepcopy(job["requires"])) is not True:
            self.cache.release(job["operation_id"])
            return False
        op = job["operation_id"]
        if not self.cache.prepare(job, self.handlers[op]):
            return False
        if not self.ready_for_dispatch(job):
            self.cache.release(op)
            return False
        return True

    def ready(self, job):
        self.cache.expire()
        op = job["operation_id"]
        if not self.allowed(job):
            self.cache.release(op)
            return False
        return op in self.cache.items and self.cache.items[op]["handler"] is self.handlers[op]

    def ready_for_dispatch(self, job):
        if not self.ready(job):
            return False
        if self.capacity(deepcopy(job["requires"])) is True:
            return True
        self.cache.release(job["operation_id"])
        return False

    def eligible(self, job, snapshot):
        cards = snapshot["devices"]
        need(not snapshot.get("errors") and len(cards) <= 32
             and all(type(c["uuid"]) is str for c in cards)
             and len({c["uuid"].lower() for c in cards}) == len(cards)
             and len({c["minor"] for c in cards}) == len(cards)
             and all(type(c["minor"]) is int and 0 <= c["minor"] < 256 for c in cards),
             "invalid_device_sample")
        now = self.monotonic()
        result = {}
        permitted = self.permitted(job)
        for card in cards:
            uuid = card["uuid"]
            if uuid not in permitted:
                continue
            registered = self.devices[uuid]
            if "total_bytes" in registered and registered["total_bytes"] != card.get("total_bytes"):
                continue
            reason = pool.eligible(card, registered, {"gpu": "auto"}, snapshot,
                                   job["requires"]["min_free_mib"] * gpu.MIB, now)
            if reason is None:
                result[uuid] = card
            elif reason in ("device_busy", "memory_in_use"):
                self.last_busy[uuid] = now
        return result

    def possible(self, job, snapshot):
        """Count only registered devices that could satisfy this job when idle."""
        required = job["requires"]["min_free_mib"] * gpu.MIB
        result = set()
        permitted = self.permitted(job)
        for card in snapshot["devices"]:
            uuid = card["uuid"]
            if uuid not in permitted:
                continue
            registered = self.devices[uuid]
            if "total_bytes" in registered and registered["total_bytes"] != card.get("total_bytes"):
                continue
            reason = pool.eligible(card, registered, {"gpu": "auto"}, snapshot, required, self.monotonic())
            total, reserved = card.get("total_bytes"), card.get("reserved_bytes")
            if (reason in (None, "device_busy", "memory_in_use", "insufficient_free_memory")
                    and type(total) is int and type(reserved) is int
                    and 0 <= reserved <= total - required):
                result.add(uuid)
        return result

    def choose(self, job, snapshot):
        if not self.ready_for_dispatch(job):
            return ()
        cards = self.eligible(job, snapshot)
        count = self.handlers[job["operation_id"]].registration.cards
        now = self.monotonic()
        def rank(uuid):
            recent = uuid in self.last_busy and now - self.last_busy[uuid] < 180
            return recent, cards[uuid]["free_bytes"], uuid
        return tuple(sorted(cards, key=rank)[:count]) if len(cards) >= count else ()

    def _lock(self, stack, job, group):
        # Use the existing UUID lock namespace. A partial group never reaches a worker.
        requested = job["requires"]["min_free_mib"] * gpu.MIB
        for uuid in sorted(group):
            lock, _ = self.reserve(dict(gpu=uuid), [self.devices[uuid]], self.locks,
                                   required_bytes=requested, source=self.source)
            if lock is None:
                return None
            stack.enter_context(lock)
            need(lock.device["uuid"] == uuid and lock.device["minor"] == self.devices[uuid]["minor"],
                 "reserved_device_changed")
        # Earlier members can become busy while the final lock is being acquired.
        fresh = self.eligible(job, self.source())
        if not set(group) <= fresh.keys():
            return None
        return tuple(deepcopy(fresh[u]) for u in group)

    def launch(self, job, ticket, group, *, connected):
        """Single-use dispatch. Exceptions after consumption deliberately remain unknown."""
        op = job["operation_id"]
        handler = self.handlers[op]
        policy = handler.registration
        ticket = attempts.verify(job, policy, ticket, self.target)
        need(len(set(group)) == len(group) == policy.cards and set(group) <= self.devices.keys(),
             "invalid_device_group")
        self.gate.accepted(ticket)
        reason = None
        with ExitStack() as stack:
            if (not self.ready(job) or not self.live_at_node(job, ticket)
                    or not set(group) <= self.permitted(job)):
                reason = "expired"
            elif self.capacity(deepcopy(job["requires"])) is not True:
                reason = "capacity"
            elif handler.recheck is not None:
                try:
                    current = handler.recheck(self.cache.items[op]["value"])
                except (OSError, ValueError, Fault):
                    current = False
                if current is not True:
                    self.cache.release(op)
                    reason = "expired"
            if reason is None:
                devices = self._lock(stack, job, group)
                if devices is None:
                    reason = "device"
                elif self.capacity(deepcopy(job["requires"])) is not True:
                    reason = "capacity"
                elif (not self.ready(job) or not self.live_at_node(job, ticket)
                       or not set(group) <= self.permitted(job)):
                    reason = "expired"
            if reason is None:
                trace = (self.evidence.begin if self.evidence else progress.Trace)(
                    ticket, group, self.wall, self.monotonic)
                window = self.interval()
                need(window is not None and attempts.live(job, ticket, window[0]), "launch_reconcile")
                self.gate.consume(job, policy, ticket, window[1], connected=connected)
                need(self.ready(job) and self.live_at_node(job, ticket)
                     and set(group) <= self.permitted(job), "launch_reconcile")
                trace.all("initializing")
                prepared = self.cache.items[op]["value"]
                if handler.guarded:
                    def valid():
                        return (self.live_at_node(job, ticket) and self.allowed(job)
                                and set(group) <= self.permitted(job))
                    codes = handler.run(prepared, devices, trace, valid)
                else:
                    codes = handler.run(prepared, devices, trace)
                need(type(codes) is tuple and len(codes) == policy.cards
                     and all(type(c) is int and -255 <= c <= 255 for c in codes),
                     "worker_outcome_reconcile")
                trace.all("exited")
        if reason is not None:
            if reason in ("capacity", "expired"):
                self.cache.release(op)
            self.gate.refuse(job, policy, ticket, reason)
        else:
            self.cache.release(op)
            # A lost terminal record must not release dependents as successful.
            trace.finish()
            self.gate.exited(job, policy, ticket, all(c == 0 for c in codes))
        return self.gate.query(job, policy, ticket)
