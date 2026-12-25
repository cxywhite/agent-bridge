"""Event-driven owner service. No background listener or implicit dispatch."""
from dataclasses import dataclass
import subprocess
import time
from xml.etree.ElementTree import ParseError

from ..protocol.core import Fault, need
from . import advisor, attempts, coordinator, progress, runtime

NODE_ERRORS = (OSError, ValueError, KeyError, TypeError, Fault, ParseError, subprocess.SubprocessError, MemoryError)


@dataclass
class Window:
    bypasses: int = 0
    until: int = 0


class Backfill:
    """Count actual backfills, never previews. Only constrain our own new jobs."""
    def __init__(self, limit=3, duration=60):
        self.limit = attempts.number(limit, 1)
        self.duration = attempts.number(duration, 1)
        self.windows = {}

    def protecting(self, pair, now):
        window = self.windows.get(pair)
        if window and window.until and now >= window.until:
            window.bypasses = window.until = 0
        return bool(window and window.until > now)

    def bypass(self, pair, now):
        if not self.protecting(pair, now):
            window = self.windows.setdefault(pair, Window())
            window.bypasses += 1
            if window.bypasses >= self.limit:
                window.until = now + self.duration


class Domain:
    """Serial coordinator for a dedicated queue, separate from v1 execution ledgers.

    Node interfaces are trusted deployment objects, never built from a queue file.
    A host may feed capacity events or use the finite serve() iterator.
    """
    def __init__(self, queue, authority, nodes, policies, *, clock=time.time, backfill=None, inbox=None,
                 preparation_sources=None):
        self.inbox = inbox
        self.reconcile_required = set()
        self.root, self.targets = queue.root, queue.targets
        self.identities = dict(queue.nodes)
        self.authority, self.policies = authority, dict(policies)
        self.nodes, self.clock = dict(nodes), clock
        # Owner-supplied, verified storage groups only. Unknown sources may be shared.
        self.sources = dict(preparation_sources or {})
        need(self.sources.keys() <= self.nodes.keys() and all(
            type(v) is str and 0 < len(v) <= 64 for v in self.sources.values()), "domain_storage_source")
        self.backfill = backfill or Backfill()
        need(set(self.nodes) <= set(self.targets)
             and all(name == node.target and self.identities.get(name) == node.node_id
                     for name, node in self.nodes.items()),
             "domain_target_mismatch")
        ids = [uuid.lower() for node in nodes.values() for uuid in node.devices]
        need(len(ids) == len(set(ids)), "duplicate_gpu_identity")

    def _load(self):
        queue = coordinator.Queue(self.root, self.targets)
        need(queue.nodes == self.identities and not queue.ledgers, "domain_queue_reconcile")
        need(all(name == node.target and node.node_id == self.identities[name]
                 for name, node in self.nodes.items()), "domain_unknown_node")
        return queue

    def _jobs(self, queue):
        now = int(self.clock())
        need(now >= queue.last_at, "queue_clock_regressed")
        states = {}
        self.reconcile_required.clear()
        for op, item in queue.jobs.items():
            policy = self.policies.get(op)
            if policy is not None:
                try:
                    need(policy.cards == item["gpu_count"], "domain_group_changed")
                    states[op] = self.authority.status(item["job"], policy)
                except (Fault, KeyError, TypeError, ValueError):
                    # Preserve the failed task and block its dependents. Never rewrite its history.
                    self.reconcile_required.add(op)
        pending = []
        for op, state in states.items():
            item = queue.jobs[op]
            job = item["job"]
            if (item["deferred"] or not progress.eligible_again(state, now)
                    or any(states.get(ref, {}).get("state") != "completed" for ref in item["after"])
                    or now + job["requires"]["runtime_seconds"] >= job["authorization"]["expires_at"]):
                continue
            wait = item["waited"] + now - item["since"]
            score = min(9, item["priority"] + wait // coordinator.AGE_SECONDS)
            pending.append((score, wait, op, state["generation"]))
        pending.sort(key=lambda r: (-r[0], -r[1]))
        return pending

    def _options(self, item):
        op = item["job"]["operation_id"]
        for target, node in self.nodes.items():
            if item["bound_target"] not in (None, target):
                continue
            handler = node.handlers.get(op)
            if handler and handler.registration == self.policies[op]:
                yield target, node

    def _sweep(self, queue):
        for node in self.nodes.values():
            node.cache.sweep(node.capacity)
            for op in list(node.cache.items):
                item = queue.jobs.get(op)
                try:
                    if (item and not item["deferred"] and item["bound_target"] in (None, node.target)
                            and node.ready(item["job"])):
                        continue
                except NODE_ERRORS:
                    pass
                node.cache.release(op)

    def prepare(self, available=()):
        """Run outside the idle notification path, under each node's own host budget."""
        queue = self._load()
        pending = self._jobs(queue)
        ready = []
        self._sweep(queue)
        preferred = set(available)
        for _, _, op, _ in pending:
            item = queue.jobs[op]
            options = dict(self._options(item))
            estimates = {t: n.cache.estimate(item["job"]) for t,n in options.items()}
            order = runtime.rank_preparation(list(options), estimates)
            order.sort(key=lambda t: (t not in preferred, op not in options[t].cache.items))
            prepared = set()
            for target in order:
                node = options[target]
                source = self.sources.get(target)
                if prepared and (source is None or None in prepared or source in prepared):
                    node.cache.release(op)
                    continue
                try:
                    if node.prepare(item["job"]):
                        ready.append((op, target))
                        prepared.add(source)
                except NODE_ERRORS:
                    continue
        return ready

    def reconcile(self, op):
        queue = self._load()
        job, policy = queue.jobs[op]["job"], self.policies[op]
        state = self.authority.status(job, policy)
        if state["state"] == "unresolved":
            ticket = state["ticket"]
            node = self.nodes.get(ticket["target"])
            need(node is not None, "attempt_execution_unknown")
            return self.authority.acknowledge(job, policy, ticket, node.gate, now=int(self.clock()))
        return state

    def release_unstarted(self, op, attempt_id):
        """Explicit recovery at the original authenticated gate. Never infer release from TTL."""
        job, policy = self._load().jobs[op]["job"], self.policies[op]
        status = self.authority.status(job, policy)
        ticket = status.get("ticket")
        need(ticket is not None and ticket["attempt_id"] == attempt_id, "attempt_wrong_owner")
        if "receipt" in status:
            need(status["receipt"]["state"] == "not_started", "attempt_already_consumed")
            return status
        node = self.nodes.get(ticket["target"])
        need(node is not None, "attempt_execution_unknown")
        node.gate.release_unstarted(job, policy, ticket, self.authority)
        return self.authority.acknowledge(job, policy, ticket, node.gate, now=int(self.clock()))

    def _select(self, queue, pending, snapshots, now):
        blocked = {}
        protected = self.backfill.protecting
        # Older prepared groups are not overtaken while protected.
        def is_protected(row):
            op = row[2]
            return any(protected((op, name), now) for name in snapshots)
        for _, _, op, generation in sorted(pending, key=lambda row: not is_protected(row)):
            item = queue.jobs[op]
            job = item["job"]
            options = dict(self._options(item))
            candidates = [t for t in snapshots if t in options]
            estimates = {t: options[t].cache.estimate(job) for t in candidates}
            for target in runtime.rank_preparation(candidates, estimates):
                snap = snapshots[target]
                node = options.get(target)
                try:
                    if node is None:
                        continue
                    group = node.choose(job, snap)
                    if not group:
                        if 1 < item["gpu_count"] <= len(node.devices) and node.ready_for_dispatch(job):
                            possible = node.possible(job, snap)
                            if len(possible) >= item["gpu_count"]:
                                blocked.setdefault(target, []).append((op, possible))
                        continue
                except NODE_ERRORS:
                    continue
                conflicts = [(other, target) for other, possible in blocked.get(target, ())
                             if possible.intersection(group)]
                if not any(protected(pair, now) for pair in conflicts):
                    return job, generation, target, group, conflicts
        return None

    def run_once(self, available):
        """Use recent preparation costs to break ties. Start at most one group."""
        queue = self._load()
        self._sweep(queue)
        pending = self._jobs(queue)
        if not pending:
            return dict(state="waiting")
        snapshots = {}
        for name in dict.fromkeys(available):
            need(name in self.nodes, "domain_unknown_node")
            try:
                node = self.nodes[name]
                if node.evidence is not None and not node.evidence.available(node.wall):
                    continue
                snapshots[name] = node.source()
            except NODE_ERRORS:
                continue
        now = int(self.clock())
        choice = self._select(queue, pending, snapshots, now)
        if choice is None:
            return dict(state="waiting")
        job, generation, target, group, conflicts = choice
        op = job["operation_id"]
        policy, node = self.policies[op], self.nodes[target]
        need(self._load().head == queue.head, "domain_queue_changed")
        now = int(self.clock())
        until = min(now + 90, job["authorization"]["expires_at"] - job["requires"]["runtime_seconds"])
        ticket = self.authority.grant(job, policy, target, now=now, until=until,
                                      expected_generation=generation)
        try:
            node.gate.accept(job, policy, ticket, self.authority)
            if self._load().head != queue.head:
                node.gate.refuse(job, policy, ticket, "released")
            else:
                node.launch(job, ticket, group, connected=True)
            status = self.authority.acknowledge(job, policy, ticket, node.gate, now=int(self.clock()))
        except NODE_ERRORS + (RuntimeError,):
            # A transport or worker error never constitutes a negative receipt.
            return dict(job_id=op, target=target, generation=ticket["generation"],
                        attempt_id=ticket["attempt_id"], state="reconcile", scheduling="unresolved")
        if status["receipt"]["state"] != "not_started":
            for pair in conflicts:
                self.backfill.bypass(pair, now)
            for name, other in self.nodes.items():
                self.backfill.windows.pop((op, name), None)
                other.cache.release(op)
        if self.inbox is not None and status["receipt"]["state"] == "failed":
            # Never wait for a reader, agent or network response while holding devices.
            self.inbox.offer(target, advisor.Incident.from_job(
                job, "exit", "handler_failure", attempts.checksum(["handler_failure", job["versions"]]),
                int(self.clock())))
        return dict(job_id=op, target=target, generation=ticket["generation"],
                    state=status["receipt"]["state"], scheduling=status["state"])

    def serve(self, notifications):
        """Host supplies a bounded stream of prepare/capacity notifications."""
        for event, targets in notifications:
            if event == "prepare":
                yield dict(state="prepared", count=len(self.prepare()))
            elif event == "queued":
                targets = tuple(targets)
                self.prepare(targets)
                yield self.run_once(targets)
            elif event == "tick":
                self._sweep(self._load())
                yield dict(state="maintained")
            else:
                need(event == "capacity", "invalid_domain_event")
                yield self.run_once(targets)
