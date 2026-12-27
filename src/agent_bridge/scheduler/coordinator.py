"""One offline scheduling domain. No transport, permit writer or background worker."""
from copy import copy, deepcopy
from pathlib import Path
import os
import re
import sys
import time

from .. import gpu
from ..protocol.core import Fault, digest, encoded, need, safe_path, uid
from ..protocol.message_v2 import exact
from . import execution, placement, planning


EVENT = "bridge-queue-event/1"
RESOURCES = "bridge-gpu-resources/1"
REPORT = "bridge-queue-report/1"
MAX_EVENTS = 4096
MAX_JOBS = 1024
AGE_SECONDS = 600


def arguments(modes):
    offer = modes.add_parser("gpu-queue-offer", help="Summarize one local observer snapshot")
    offer.add_argument("--node", required=True)
    offer.add_argument("--snapshot", type=Path, required=True)
    for verb, description in (
        ("add", "Record v2 jobs in the local planning queue only"),
        ("hold", "Defer one waiting job locally"),
        ("resume", "Return a deferred job to local planning"),
        ("status", "Read the local queue without contacting nodes"),
        ("plan", "Preview one scheduling pass from local files"),
        ("bind", "Pin one reviewed candidate to a node for future local planning"),
        ("unbind", "Release a local node binding before any execution evidence"),
    ):
        cmd = modes.add_parser("gpu-queue-" + verb, help=description)
        cmd.add_argument("--also-target", action="append", default=[])
        if verb == "add":
            cmd.add_argument("--queue", type=Path, required=True)
            cmd.add_argument("--priority", type=int, default=0)
            cmd.add_argument("--gpu-count", type=int, default=1,
                             help="Number of GPUs required together on one node per job")
            cmd.add_argument("--defer", action="store_true")
            cmd.add_argument("--after", action="append", default=[], metavar="OP_UUID",
                             help="Require a completed local receipt for an earlier queue job")
        if verb in ("hold", "resume", "status", "bind", "unbind"):
            cmd.add_argument("--operation-id", required=verb != "status")
        if verb in ("hold", "resume", "unbind"):
            cmd.add_argument("--revision", required=True, type=int)
        if verb == "bind":
            cmd.add_argument("--placement-sha256", required=True)
        if verb == "plan":
            cmd.add_argument("--explain", action="store_true",
                             help="Show bounded per-target capacity constraints for waiting jobs")
        if verb in ("plan", "bind"):
            cmd.add_argument("--resources", type=Path, required=True)
            cmd.add_argument("--costs", type=Path)
            inputs = cmd.add_mutually_exclusive_group(required=True)
            inputs.add_argument("--snapshot", type=Path, action="append")
            inputs.add_argument("--offer", type=Path, action="append")


def private(path):
    p = safe_path(path)
    need(p.is_dir(), "private_queue_directory_required")
    if sys.platform == "linux":
        from ..platforms.linux import private_dir
        private_dir(p)
    return p


def revision(number):
    need(type(number) is int and 1 <= number <= MAX_EVENTS, "invalid_queue_revision")
    return f"{number:08d}.json"


def priority(value):
    need(type(value) is int and 0 <= value <= 9, "invalid_queue_priority")


class Queue:
    """The next exclusive event file is the commit point for one entire batch."""

    def __init__(self, root, targets):
        self.root = private(root)
        need(1 <= len(targets) <= 16 and len(set(targets)) == len(targets), "gpu_target_mismatch")
        self.targets = sorted(gpu.label(t) for t in targets)
        self.nodes = {}
        self.jobs = {}
        self.identities = {}
        self.seq = self.last_at = 0
        self.head = "0" * 64
        for _ in range(self.count()):
            path = self.root / revision(self.seq + 1)
            try:
                event = gpu.load(path, 2 * gpu.MIB)
                self.apply(event)
            except (Fault, OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
                if isinstance(exc, Fault) and str(exc) == "queue_binding_changed":
                    raise
                raise Fault("queue_history_reconcile") from exc
        self.ledgers = self.find_ledgers()

    def find_ledgers(self):
        ledgers = {}
        for name in ("gpu-intents", "gpu-live", "gpu-pilot"):
            path = self.root.parent / name
            if os.path.lexists(path):
                ledgers[name] = private(path)
        return ledgers

    def count(self):
        names = set()
        for path in self.root.iterdir():
            need(len(names) < MAX_EVENTS, "queue_history_limit")
            names.add(path.name)
        need(names == {revision(i+1) for i in range(len(names))}, "queue_history_reconcile")
        return len(names)

    def apply(self, event):
        exact(event, {"schema", "sequence", "previous", "at", "nodes", "action", "body", "sha256"},
              "invalid_queue_event")
        seq, at, nodes = event["sequence"], event["at"], event["nodes"]
        need(event["schema"] == EVENT and type(seq) is int and seq == self.seq + 1
             and event["previous"] == self.head and type(at) is int and 0 < at < 2**63
             and at >= self.last_at, "invalid_queue_sequence")
        raw = {k: v for k, v in event.items() if k != "sha256"}
        need(digest(encoded(raw)) == event["sha256"], "invalid_queue_checksum")
        need(type(nodes) is dict and sorted(nodes) == self.targets and
             len({gpu.label(n) for n in nodes.values()}) == len(nodes) and
             (not self.nodes or self.nodes == nodes), "queue_binding_changed")
        body, action = event["body"], event["action"]
        if action in ("add", "add_group"):
            fields = {"priority", "deferred", "jobs", "after"}
            if action == "add_group":
                fields.add("gpu_count")
            exact(body, fields, "invalid_queue_batch")
            count = body.get("gpu_count", 1)
            planning.integer(count, 2 if action == "add_group" else 1, 32)
            # Only earlier events may be prerequisites, so replay cannot introduce a cycle.
            after = body["after"]
            need(type(after) is list and len(after) <= MAX_JOBS and
                 all(uid(op) in self.jobs for op in after) and len(set(after)) == len(after),
                 "invalid_queue_dependency")
            priority(body["priority"])
            jobs = body["jobs"]
            need(type(body["deferred"]) is bool and type(jobs) is list and
                 1 <= len(jobs) <= MAX_JOBS - len(self.jobs), "invalid_queue_batch")
            for job in jobs:
                op = planning.validate_job(job, nodes)
                identity = planning.experiment(job)
                need(op not in self.jobs and identity not in self.identities, "duplicate_experiment")
                self.identities[identity] = op
                self.jobs[op] = dict(job=job, identity=identity, priority=body["priority"],
                                     revision=seq, initially_deferred=body["deferred"],
                                     deferred=body["deferred"], since=at, waited=0, after=after,
                                     gpu_count=count, bound_target=None)
        elif action in ("bind", "unbind"):
            fields = {"operation_id", "revision", "target"}
            if action == "bind":
                fields.update({"placement_sha256", "valid_until"})
            exact(body, fields, "invalid_queue_binding")
            op = uid(body["operation_id"])
            item = self.jobs[op]
            target = gpu.label(body["target"])
            job = item["job"]
            need(type(body["revision"]) is int and item["revision"] == body["revision"]
                 and target in job["authorization"]["targets"], "stale_queue_binding")
            if action == "bind":
                until = body["valid_until"]
                need(not item["deferred"] and item["bound_target"] is None
                     and type(until) in (float, int) and at < until <= at + 90
                     and until <= planning.start_deadline(job)
                     and re.fullmatch("[0-9a-f]{64}", body["placement_sha256"]), "invalid_queue_binding")
            else:
                need(item["bound_target"] == target, "stale_queue_binding")
            self.jobs[op] = dict(item, revision=seq, bound_target=target if action == "bind" else None)
        else:
            exact(body, {"operation_id", "revision"}, "invalid_queue_transition")
            op = uid(body["operation_id"])
            item = self.jobs[op].copy()
            self.jobs[op] = item
            need(action in ("hold", "resume") and type(body["revision"]) is int and
                 item["revision"] == body["revision"] and item["deferred"] == (action == "resume"),
                 "stale_queue_transition")
            if action == "hold":
                item["waited"] += at - item["since"]
            item.update(revision=seq, deferred=action == "hold", since=at)
        self.nodes, self.seq, self.head, self.last_at = nodes, seq, event["sha256"], at

    def append(self, action, body, nodes, now):
        path = self.root / revision(self.seq + 1)
        event = dict(schema=EVENT, sequence=self.seq + 1, previous=self.head,
                     at=now, nodes=nodes, action=action, body=body)
        event["sha256"] = digest(encoded(event))
        need(len(encoded(event)) < 2 * gpu.MIB, "queue_event_too_large")
        # Validate in isolation. A losing writer must never report an uncommitted view.
        staged = copy(self)
        staged.jobs = self.jobs.copy()
        staged.identities = self.identities.copy()
        staged.apply(deepcopy(event))
        try:
            planning.persist(path, event)
        except (OSError, Fault) as exc:
            raise Fault("queue_write_reconcile") from exc
        self.jobs, self.identities = staged.jobs, staged.identities
        self.nodes, self.seq = staged.nodes, staged.seq
        self.head, self.last_at = staged.head, staged.last_at

    def add(self, data, level, deferred, now, after=(), gpu_count=1):
        after = sorted(uid(op) for op in after)
        planning.integer(gpu_count, 1, 32)
        planning.validate(data, self.targets)
        nodes = {t: p["node"] for t, p in data["pools"].items()}
        need(not self.nodes or self.nodes == nodes, "queue_binding_changed")
        priority(level)
        fresh = []
        for job in data["jobs"]:
            op = job["operation_id"]
            existing = self.jobs.get(op)
            if existing:
                need(existing["job"] == job and existing["priority"] == level
                     and existing["gpu_count"] == gpu_count
                     and existing["initially_deferred"] == deferred and existing["after"] == after,
                     "queue_operation_conflict")
                # Replaying the same batch cannot reverse a later hold or resume.
                continue
            need(planning.experiment(job) not in self.identities, "queue_experiment_exists")
            need(not self.conflict(job), "queue_ledger_reconcile")
            fresh.append(job)
        if fresh:
            body = dict(jobs=fresh, priority=level, deferred=deferred, after=after)
            if gpu_count > 1:
                body["gpu_count"] = gpu_count
            self.append("add_group" if gpu_count > 1 else "add", body, nodes, now)
        return len(fresh)

    def transition(self, action, op, expected, now, target=None):
        item = self.jobs.get(uid(op))
        need(item, "unknown_queue_operation")
        need(self.find_ledgers() == self.ledgers and not self.conflict(item["job"]),
             "queue_ledger_reconcile")
        if action == "resume":
            need(planning.start_deadline(item["job"]) > now, "authorization_too_short")
        body = dict(operation_id=op, revision=expected)
        if action == "unbind":
            need(item["bound_target"] is not None, "queue_not_bound")
            need(target == item["bound_target"], "queue_bound_target_mismatch")
            body["target"] = target
        self.append(action, body, self.nodes, now)

    def bind(self, op, target, reviewed, **inputs):
        # Recompute the entire pass so a higher priority job still consumes capacity first.
        need(uid(op) in self.jobs, "unknown_queue_operation")
        report = self.report(**inputs)
        row = next(r for r in report["jobs"] if r["operation_id"] == op)
        need(row["state"] == "candidate" and row["target"] == target
             and "placement_sha256" in row and reviewed == row["placement_sha256"],
             "queue_placement_changed")
        need(self.find_ledgers() == self.ledgers and not self.conflict(self.jobs[op]["job"]),
             "queue_ledger_reconcile")
        now = time.time()
        need(self.last_at <= now < row["valid_until"], "queue_placement_expired")
        self.append("bind", dict(operation_id=op, revision=row["revision"], target=target,
                                 valid_until=row["valid_until"], placement_sha256=reviewed),
                    self.nodes, int(now))

    def local_evidence(self, root, job):
        """Describe saved v2 records without treating a local file as live node status."""
        op = job["operation_id"]
        saved = gpu.load(root / (op + ".json"), 4096)
        if "decision" not in saved:
            need(saved["operation_id"] == op and saved["fingerprint"] == gpu.fingerprint(job),
                 "unrelated_legacy_operation")
            return dict(evidence="legacy_intent")
        target = gpu.label(saved["decision"]["target"])
        permit = planning.status(root, target, op)
        d = permit["decision"]
        packet = dict(schema=execution.REQUEST, job=job, decision=d,
                      approve_sha256=permit["approve_sha256"])
        node = self.nodes[target]
        execution.checked_request(packet, target, node)
        intent = safe_path(root / "executions" / (op + ".intent.json"))
        final = safe_path(root / "executions" / (op + ".receipt.json"))
        if not intent.exists():
            need(not final.exists(), "orphan_receipt")
            return dict(evidence="local_permit", permit_state=permit["state"], original_target=target)
        intent_row = gpu.load(intent, 65536)
        exact(intent_row, {"packet", "endpoint"}, "queue_intent_mismatch")
        endpoint = gpu.load(root / "endpoints" / (target + ".json"), 4096)
        need(encoded(intent_row["packet"]) == encoded(packet)
             and endpoint["target"] == target and endpoint["node"] == node
             and intent_row["endpoint"] == execution.checksum(endpoint), "queue_intent_mismatch")
        if not final.exists():
            return dict(evidence="execution_unknown", original_target=target)
        receipt = execution.verify(gpu.load(final, 4096), d)
        need(receipt["state"] in execution.TERMINAL, "invalid_terminal_receipt")
        return dict(evidence="local_receipt", reported_state=receipt["state"], original_target=target)

    def conflict(self, job):
        """Evidence takes precedence over deferral, expiry and fresh capacity."""
        op, identity = job["operation_id"], planning.experiment(job)
        matches = []
        for name, root in self.ledgers.items():
            try:
                reason = planning.conflict(root, job, identity)
                if reason:
                    original = op
                    evidence = {}
                    if reason == "operation_record_exists":
                        evidence = self.local_evidence(root, job)
                    elif reason == "experiment_record_exists":
                        record = gpu.load(root / "permits-v2" / (identity + ".json"), 4096)
                        d = record["decision"]
                        need(d["experiment_sha256"] == identity and
                             digest(encoded(d)) == record["approve_sha256"], "invalid_queue_index")
                        original = uid(d["operation_id"])
                    elif reason == "legacy_intent_exists":
                        record = gpu.load(root / (gpu.fingerprint(job) + ".json"), 4096)
                        need(record["fingerprint"] == gpu.fingerprint(job), "legacy_record_mismatch")
                        original = uid(record["operation_id"])
                    matches.append(dict(reason=reason, ledger=name, original_operation_id=original,
                                        **evidence))
                elif any(safe_path(root / "executions" / (op + suffix)).exists()
                         for suffix in (".intent.json", ".receipt.json")):
                    matches.append(dict(reason="execution_evidence", ledger=name, original_operation_id=op))
            except (OSError, Fault, ValueError, KeyError, TypeError, OverflowError):
                return dict(reason="incomplete_ledger", ledger=name)
        if len(matches) > 1:
            return dict(reason="multiple_ledgers")
        return matches[0] if matches else None

    def report(self, op=None, resources=None, documents=None, *, offers=None, costs=None, explain=False):
        if op is not None:
            need(uid(op) in self.jobs, "unknown_queue_operation")
        selected = [op] if op is not None else list(self.jobs)
        needed = set(selected)
        for key in selected:
            needed.update(self.jobs[key]["after"])
        conflicts = {key: self.conflict(self.jobs[key]["job"]) for key in needed}
        completed = {key for key, match in conflicts.items()
                     if match and match.get("evidence") == "local_receipt"
                     and match["reported_state"] == "completed"
                     and self.jobs[key]["gpu_count"] == 1
                     and self.jobs[key]["bound_target"] in (None, match["original_target"])}
        now = time.time()
        need(now >= self.last_at, "queue_clock_regressed")
        rows = []
        for key in selected:
            item = self.jobs[key]
            job = item["job"]
            wait = item["waited"] + (0 if item["deferred"] else int(now) - item["since"])
            score = min(9, item["priority"] + wait // AGE_SECONDS)
            row = dict(operation_id=key, experiment_sha256=item["identity"],
                       priority=item["priority"], effective_priority=score, waiting_seconds=wait,
                       deferred=item["deferred"], revision=item["revision"], state="waiting",
                       gpu_count=item["gpu_count"], bound_target=item["bound_target"])
            if conflicts[key]:
                row.update(state="reconcile", **conflicts[key])
            elif item["deferred"]:
                row.update(state="deferred")
            elif planning.start_deadline(job) <= now:
                row.update(state="blocked", reason="authorization_too_short")
            elif item["after"]:
                missing = [ref for ref in item["after"] if ref not in completed]
                if missing:
                    row.update(state="blocked", reason="dependency_pending",
                               first_pending=missing[0], pending_count=len(missing))
            rows.append(row)
        rows.sort(key=lambda row: (-row["effective_priority"], -row["waiting_seconds"]))
        states = {}
        if resources is not None:
            exact(resources, {"schema", "pools"}, "invalid_queue_resources")
            need(resources["schema"] == RESOURCES and self.jobs, "queue_resources_required")
            pools = resources["pools"]
            # Even an entirely held batch must reject the wrong observer bindings.
            data = dict(schema=planning.QUEUE, pools=pools,
                        jobs=[self.jobs[r["operation_id"]]["job"] for r in rows])
            profiles = planning.validate(data, self.targets)
            need(self.nodes == {k: v["node"] for k, v in pools.items()}, "queue_binding_changed")
            need((offers is None) != (documents is None), "conflicting_gpu_sources")
            if offers is not None:
                slots, states = placement.inventory(pools, offers, now)
            else:
                slots, states = gpu.inventory(pools, gpu.records(documents), now)
            planning.check_resource_times(pools, states, now)
            placement.allocate(rows, self.jobs, pools, profiles, slots, states, now, self.head, costs,
                               explain=explain)
        need(self.count() == self.seq, "queue_changed_read_again")
        return dict(schema=REPORT, sequence=self.seq, head_sha256=self.head, targets=states,
                    jobs=rows, network=False, submitted=False, reservation=False,
                    permit_issued=False, automatic_retry=False)


def run(args, registry):
    need(args.state is None and registry is not None and safe_path(registry).is_file(),
         "registered_local_queue_required")
    action = args.action[len("gpu-queue-"):]
    if action == "offer":
        return placement.offer(args.target, args.node, gpu.load(args.snapshot, 2 * gpu.MIB), time.time())
    try:
        queue = Queue(registry.parent / "gpu-queue", [args.target, *args.also_target])
    except Fault as exc:
        if action == "status" and str(exc) == "private_queue_directory_required":
            exc.stage = "local_input"
            if args.operation_id is None:
                exc.submission = "not_submitted"
            else:
                exc.operation_id = args.operation_id  # Historical outcome remains unknown.
        raise
    if action == "add":
        data = gpu.load(args.queue, gpu.MIB)
        count = queue.add(data, args.priority, args.defer, int(time.time()), args.after, args.gpu_count)
        return dict(queue.report(), added=count)
    if action in ("hold", "resume", "unbind"):
        queue.transition(action, args.operation_id, args.revision, int(time.time()), args.target)
        return queue.report(args.operation_id)
    if action == "status":
        return queue.report(args.operation_id)
    need(action in ("plan", "bind") and 1 <= len(args.snapshot or args.offer) <= 16,
         "invalid_queue_action")
    inputs = dict(resources=gpu.load(args.resources, gpu.MIB),
                  costs=gpu.load(args.costs, gpu.MIB) if args.costs else None)
    if args.offer:
        inputs["offers"] = [gpu.load(path, 8192) for path in args.offer]
    else:
        limit = (2 if len(args.snapshot) > 1 else 33) * gpu.MIB
        inputs["documents"] = [gpu.load(path, limit) for path in args.snapshot]
    if action == "bind":
        queue.bind(args.operation_id, args.target, args.placement_sha256, **inputs)
        return queue.report(args.operation_id)
    return queue.report(**inputs, explain=args.explain)
