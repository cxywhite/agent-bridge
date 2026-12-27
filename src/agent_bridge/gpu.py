"""Single-pass GPU placement using supplied Observer v1 snapshots. No device access."""
from pathlib import Path
import re
import sys
import time
from uuid import UUID

from .protocol.core import Fault, digest, encoded, need, new_json, safe_path, strict_json_loads, uid
from .protocol.message_v2 import exact

MIB = 1024 ** 2
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
GPU = re.compile(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def arguments(modes):
    from .scheduler import dispatch
    dispatch.arguments(modes)
    for name, help_text in (
        ("gpu-plan", "Plan a local queue using snapshot files only"),
        ("gpu-delegate", "Send one reviewed GPU pool request via an existing pairing"),
    ):
        cmd = modes.add_parser(name, help=help_text)
        cmd.add_argument("--queue", type=Path, required=True)
        cmd.add_argument("--snapshot", type=Path, action="append", required=name == "gpu-delegate",
                         default=[])
        cmd.add_argument("--also-target", action="append", default=[])
        if name == "gpu-delegate":
            for key in ("operation-id", "approve-sha256", "context", "project", "task"):
                cmd.add_argument("--" + key, required=True)
            cmd.add_argument("--conversation")
    cmd = modes.add_parser("gpu-status", help="Inspect one local Pool v2 status receipt")
    cmd.add_argument("--operation-id", required=True)
    cmd.add_argument("--receipt", type=Path, required=True)


def load(path, limit):
    path = safe_path(path)
    need(path.is_file() and path.stat().st_size <= limit, "invalid_gpu_input")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    need(len(raw) <= limit, "gpu_input_too_large")
    try:
        value = strict_json_loads(raw)
    except RecursionError:
        raise Fault("gpu_input_too_deep") from None
    need(type(value) is dict, "gpu_object_required")
    return value


def label(value):
    need(type(value) is str and LABEL.fullmatch(value), "invalid_gpu_label")
    return value


def fingerprint(job):
    return digest(encoded(dict(task=job["task"], params=job["params"])))


def intent_paths(folder, op, job):
    return [safe_path(folder / (key + ".json")) for key in (op, fingerprint(job))]


def queue(data, targets):
    exact(data, {"schema", "pools", "jobs"}, "invalid_gpu_queue")
    pools, jobs = data["pools"], data["jobs"]
    need(data["schema"] == "bridge-gpu-queue/1" and type(pools) is dict
         and 1 <= len(targets) <= 16 and len(set(targets)) == len(targets)
         and set(pools) == set(targets), "gpu_target_mismatch")
    nodes = set()
    for target, pool in pools.items():
        label(target)
        exact(pool, {"node", "tasks"}, "invalid_pool")
        node = label(pool["node"])
        need(node not in nodes, "duplicate_observer")
        nodes.add(node)
        tasks = pool["tasks"]
        need(type(tasks) is list and 1 <= len(tasks) <= 256, "invalid_pool_tasks")
        for task in tasks:
            label(task)
    need(type(jobs) is list and 1 <= len(jobs) <= 1024, "invalid_gpu_jobs")
    ids, fingerprints = set(), set()
    for job in jobs:
        exact(job, {"operation_id", "task", "params", "min_free_mib"}, "invalid_gpu_job")
        op = uid(job["operation_id"])
        label(job["task"])
        params, size = job["params"], job["min_free_mib"]
        need(type(params) is dict and len(params) <= 64 and type(size) is int
             and 0 < size <= 2**30, "invalid_gpu_requirements")
        for name, value in params.items():
            label(name)
            need(type(value) is int and abs(value) < 2**63, "integer_gpu_params_only")
        # Pool v2 fingerprints exclude placement and resource estimates.
        fp = fingerprint(job)
        need(op not in ids and fp not in fingerprints, "duplicate_gpu_job")
        ids.add(op)
        fingerprints.add(fp)
    return pools, jobs


def records(documents):
    rows = {}
    for doc in documents:
        if doc.get("schema") == "gpu-observer/1":
            items = [dict(node=doc["node"], snapshot=doc, status="ok")]
        else:
            items = doc.get("nodes")
            need(doc.get("schema") == "gpu-router/1" and type(items) is list
                 and 1 <= len(items) <= 16, "invalid_gpu_router")
        for row in items:
            node = label(row["node"])
            need(node not in rows, "duplicate_gpu_snapshot")
            if row.get("status") == "ok":
                snap = row["snapshot"]
                need(type(snap) is dict and snap.get("schema") == "gpu-observer/1"
                     and snap.get("node") == node, "observer_identity_mismatch")
                # Never trust precomputed candidates. Preserve the router's tighter expiry.
                deadline = row["valid_until"] if doc is not snap else None
                if doc is not snap:
                    need(type(deadline) in (int, float) and 0 < deadline < 1e12,
                         "invalid_router_deadline")
                rows[node] = snap, deadline
            elif (row.get("status") == "stale" and
                  row.get("reason") in ("future_timestamp", "expired", "invalid")):
                rows[node] = row["reason"]
            else:
                rows[node] = None
    return rows


def timing(snap, deadline, now):
    """Return the unmodified observer deadline and a bounded rejection reason."""
    observed, age, ttl = (snap.get(k) for k in ("observed_at", "age_seconds", "fresh_for_seconds"))
    if (type(snap.get("stale")) is not bool or snap.get("error") is not None
            or snap.get("scope") not in ("host", "container")
            or not all(type(x) in (int, float) for x in (observed, age, ttl))
            or not (0 < observed < 1e12 and 0 <= age < 1e12 and 0 <= ttl <= 90)):
        return 0, "invalid"
    if observed > now:
        return 0, "future_timestamp"
    until = min(observed + 90, observed + age + ttl, deadline if deadline is not None else now + 90)
    if snap["stale"] or age >= 90 or ttl == 0 or until <= now:
        return 0, "expired"
    return until, None


def expiry(snap, deadline, now):
    return timing(snap, deadline, now)[0]


def valid_memory(mem):
    if type(mem) is not dict:
        return False
    total, used, free = (mem.get(k) for k in ("total", "used", "free"))
    if not (all(type(x) is int and x >= 0 for x in (total, used, free))
            and 0 < total <= 2**60 and used + free <= total):
        return False
    if "source" not in mem and "reserved" not in mem:
        return True  # Original observer/1. Keep the full reported used value.
    reserved = mem.get("reserved")
    return (mem.get("source") == "nvml_v2" and type(reserved) is int
            and reserved >= 0 and used + free + reserved == total)


def complete_card(card):
    util = card.get("utilization_pct")
    return (card.get("state") in ("occupied", "idle_candidate", "memory_in_use")
            and card.get("errors") == [] and type(card.get("processes")) is list
            and valid_memory(card.get("memory")) and type(util) is int and 0 <= util <= 100
            and "mig_mode" in card)


def free_mib(gpu):
    util, mem, mig = gpu.get("utilization_pct"), gpu.get("memory"), gpu.get("mig_mode")
    if (gpu.get("state") != "idle_candidate" or gpu.get("errors") != []
            or gpu.get("processes") != [] or type(util) is not int or not 0 <= util <= 5
            or "mig_mode" not in gpu or not (mig is None or type(mig) is int and mig == 0)
            or not valid_memory(mem) or mem["used"] > 512 * MIB):
        return 0
    return mem["free"] // MIB


def inventory(pools, rows, now):
    need(set(rows) <= {p["node"] for p in pools.values()}, "unrequested_observer")
    slots, seen, states = [], set(), {}
    for target, pool in pools.items():
        row = rows.get(pool["node"])
        if row is None or isinstance(row, str):
            states[target] = row or "unavailable"
            continue
        snap, deadline = row
        until, reason = timing(snap, deadline, now)
        if reason:
            states[target] = reason
            continue
        devices = snap["gpus"]
        need(type(devices) is list and len(devices) <= 32, "invalid_gpu_list")
        states[target] = "empty_container_view" if not devices and snap["scope"] == "container" else "no_idle_candidate"
        for gpu in devices:
            need(type(gpu) is dict and type(gpu.get("uuid")) is str
                 and GPU.fullmatch(gpu["uuid"]), "invalid_gpu_identity")
            device = gpu["uuid"].lower()
            need(device not in seen, "duplicate_gpu_identity")
            seen.add(device)
            size = free_mib(gpu)
            if size:
                slots.append((size, target, device, until))
                states[target] = "candidate"
            elif states[target] != "candidate" and not complete_card(gpu):
                states[target] = "incomplete_telemetry"
    return sorted(slots), states


def plan(data, targets, documents, now, ledger=None):
    pools, jobs = queue(data, targets)
    slots, states = inventory(pools, records(documents), now)
    results = []
    for job in jobs:
        op = job["operation_id"]
        if ledger is not None and any(p.exists() for p in intent_paths(ledger, op, job)):
            results.append(dict(operation_id=op, state="reconcile", reason="gpu_intent_exists"))
            continue
        allowed = {t for t, pool in pools.items() if job["task"] in pool["tasks"]}
        # FIFO with backfill. Use the smallest sufficient device, once per pass.
        slot = next((s for s in slots if s[0] >= job["min_free_mib"] and s[1] in allowed), None)
        if not slot:
            reason = "no_matching_capacity" if allowed else "task_not_registered"
            results.append(dict(operation_id=op, state="waiting", reason=reason))
            continue
        slots.remove(slot)
        size, target, _, until = slot
        request = dict(id=UUID(op).hex, task=job["task"], params=job["params"], gpu="auto")
        review = dict(target=target, node=pools[target]["node"], request=request,
                      min_free_mib=job["min_free_mib"])
        results.append(dict(**review, operation_id=op, state="planned", free_mib=size,
                            valid_until=until, approve_sha256=digest(encoded(review))))
    return dict(schema="bridge-gpu-plan/1", reservation=False, submitted=False,
                targets=states, jobs=results)


def status(operation_id, receipt):
    rid = UUID(uid(operation_id)).hex
    need(receipt.get("id") == rid, "gpu_receipt_mismatch")
    state = receipt.get("status")
    job_id = rid
    if state == "duplicate_configuration":
        job_id = receipt.get("existing_job_id")
        need(type(job_id) is str and re.fullmatch("[a-f0-9]{32}", job_id), "invalid_existing_job")
    elif state == "accepted":
        need(receipt.get("job_id") == rid, "gpu_job_mismatch")
    elif state not in ("submitted", "awaiting_response", "rejected"):
        state = "unknown"
    if state in ("accepted", "duplicate_configuration"):
        if "result" in receipt:
            result = receipt["result"]
            need(type(result) is dict and result.get("job_id") == job_id, "gpu_result_mismatch")
            outcome = result.get("status")
            state = outcome if outcome in ("failed", "cancelled", "timeout", "launch_failed",
                                           "cancelled_before_start", "interrupted_not_retried",
                                           "not_started_service_stopped") else "needs_review"
            if outcome == "completed":
                worker = receipt.get("worker")
                checks = worker.get("checks") if type(worker) is dict else None
                if (type(result.get("exit_code")) is int and result["exit_code"] == 0
                        and type(checks) is dict and checks and all(v is True for v in checks.values())
                        and worker.get("request_id") == job_id and worker.get("status") == "completed"):
                    state = "reported_completed"
        elif "running" in receipt:
            state = "running"
    return dict(operation_id=operation_id, request_id=rid, job_id=job_id, state=state,
                automatic_retry=False, verified=False)


def delegate(args, registry, report, route, parser):
    """Pass a single reviewed request through the normal ask path, never a shell."""
    need(registry is not None and registry.is_file(), "registered_gpu_pair_required")
    op = uid(args.operation_id)
    item = next((j for j in report["jobs"] if j["operation_id"] == op), None)
    need(not item or item["state"] != "reconcile", "gpu_intent_exists_reconcile")
    need(item and item["state"] == "planned" and item["target"] == args.target,
         "gpu_placement_not_available")
    need(args.approve_sha256 == item["approve_sha256"], "gpu_review_changed")
    for value in (args.context, args.project, args.task):
        need(0 < len(value.strip()) <= 200 and "\x00" not in value, "invalid_gpu_context")
    need(args.context.strip().lower() != "default", "independent_context_required")
    request = item["request"]
    text = ("Use only the authorized local GPU Pool v2 client on this node. "
            "Check this original request ID first. If already known or uncertain, report status only. "
            "If confirmed new and locally permitted, submit once with this exact ID and gpu=auto. "
            "Require pool registration, a valid lease, quota and a fresh locked device recheck. "
            "No fallback command, installation, retry or other node. Return the pool receipt. "
            "Request: " + encoded(request).decode("ascii"))
    base = ["--target", args.target]
    argv = [*base, "ask", "--operation-id", op, "--context=" + args.context,
            "--project=" + args.project, "--task=" + args.task, "--text=" + text]
    if args.conversation is not None:
        argv.append("--conversation=" + uid(args.conversation))
    ask = parser().parse_args(argv)
    check = [*base, "check"]
    binding = route(parser().parse_args(check), registry, check)
    need(binding["target"] == args.target and binding["network"] is False, "gpu_pair_mismatch")
    if "actions" in binding:
        need("ask" in binding["actions"], "gpu_ask_unavailable")
    need((binding["client"] == "mailbox") == (args.conversation is not None),
         "gpu_conversation_mismatch")
    # The deployment must opt in. Keep this outside versioned release trees.
    folder = safe_path(registry.parent / "gpu-intents")
    need(folder.is_dir(), "private_gpu_intents_directory_required")
    if sys.platform == "linux":
        from .platforms.linux import private_dir
        private_dir(folder)
    fp = fingerprint(request)
    paths = intent_paths(folder, op, request)
    need(not any(path.exists() for path in paths), "gpu_intent_exists_reconcile")
    intent = dict(operation_id=op, target=args.target, fingerprint=fp, approval=args.approve_sha256)
    need(time.time() < item["valid_until"], "gpu_snapshot_expired")
    # Exclusive creation also blocks concurrent submits. Partial records stay blocked.
    for path in paths:
        try:
            new_json(path, intent)
        except FileExistsError:
            raise Fault("gpu_intent_exists_reconcile") from None
    need(time.time() < item["valid_until"], "gpu_intent_created_reconcile")
    return route(ask, registry, argv)


def run(args, registry, route, parser):
    need(args.state is None, "gpu_does_not_take_state")
    label(args.target)
    if args.action == 'gpu-inspect':
        from .scheduler import field
        from .protocol.core import relative
        if args.model_name:
            need(len(relative(args.model_name).parts) == 1, 'model_name_scope')
        if args.kv_relative:
            relative(args.kv_relative)
        primary = field.connect(args, registry, route, parser, args.target)
        return field.request(primary, args.batch, 'observe', pin=args.approve_sha256,
                             model=args.model_name, collection=args.collection,
                             headers=args.headers, kv=args.kv_relative)
    if args.action == "gpu-preflight":
        from .scheduler import readiness
        return readiness.preflight(args, registry, route, parser)
    if args.action in ("gpu-completion", "gpu-receive"):
        from .scheduler import field
        return field.delivery(args, registry, route, parser)
    if args.action == "gpu-llm":
        from .scheduler import field
        return field.llm(args, registry, route, parser)
    ledger = None
    pilot_mode = getattr(args, "pilot", False)
    probes = ("gpu-pool-status", "gpu-worker-check", "gpu-ouro-header", "gpu-readiness", "gpu-trial")
    pool_mode = args.action in probes or getattr(args, "pool", False)
    if registry is not None:
        domain = "gpu-live" if pool_mode else ("gpu-pilot" if pilot_mode else "gpu-intents")
        folder = safe_path(registry.parent / domain)
        if folder.exists():
            need(folder.is_dir(), "invalid_gpu_intents_directory")
            ledger = folder
    from .scheduler import planning
    if args.action == "gpu-trial":
        from .scheduler import field
        return field.run(args, registry, route, parser)
    if args.action == "gpu-ouro-header":
        from .scheduler import ouro_check
        return ouro_check.run(args, registry, route, parser)
    if args.action == "gpu-worker-check":
        from .scheduler import worker_check
        return worker_check.run(args, registry, route, parser)
    if args.action == "gpu-readiness":
        from .scheduler import readiness
        return readiness.run(args, registry, route, parser)
    if args.action == "gpu-pool-status":
        from .scheduler import live
        return live.probe(ledger, registry, args.target, route, parser)
    if args.action in ("gpu-execute", "gpu-execution-status"):
        from .scheduler import dispatch
        return dispatch.run(args, registry, ledger, route, parser)
    if args.action == "gpu-permit-status":
        result = planning.status(ledger, args.target, args.operation_id)
        pending = safe_path(ledger / "executions" / (args.operation_id + ".intent.json"))
        if pending.exists():
            result.update(submitted=None, execution_intent=True, query="gpu-execution-status")
        return result
    if args.action == "gpu-status":
        op = uid(args.operation_id)
        report = status(op, load(args.receipt, 16 * MIB))
        report.update(target=args.target, local_intent_matched=False)
        if ledger is not None:
            path = safe_path(ledger / (op + ".json"))
            if path.exists():
                intent = load(path, 4096)
                need("decision" not in intent, "use_gpu_permit_status")
                need(intent.get("operation_id") == op and intent.get("target") == args.target,
                     "gpu_receipt_target_mismatch")
                report["local_intent_matched"] = True
        return report
    if pool_mode:
        from .scheduler import live
        return live.plan(args, ledger, registry, route, parser, load(args.queue, MIB))
    need(bool(args.snapshot), "gpu_snapshot_required")
    need(len(args.snapshot) <= 16, "too_many_gpu_snapshots")
    data = load(args.queue, MIB)
    documents = [load(path, 2 * MIB if len(args.snapshot) > 1 else 33 * MIB)
                 for path in args.snapshot]
    targets = [args.target, *args.also_target]
    if pilot_mode:
        from .scheduler import pilot
        need(data.get("schema") == planning.QUEUE and len(targets) == 1 and
             all(job["task"] == pilot.TASK for job in data["jobs"]), "pilot_queue_required")
    if data.get("schema") == planning.QUEUE:
        need(args.action in ("gpu-plan", "gpu-permit"), "v2_delegation_unavailable")
        report = planning.plan(data, targets, documents, time.time(), ledger)
        if args.action == "gpu-plan":
            return report
        return planning.issue(args, ledger, report, route, parser, registry)
    need(args.action != "gpu-permit", "v2_queue_required")
    report = plan(data, targets, documents, time.time(), ledger)
    if args.action == "gpu-plan":
        return report
    need(args.action == "gpu-delegate", "unknown_gpu_action")
    return delegate(args, registry, report, route, parser)
