"""Offline single-card planning. A local grant never launches a worker."""
from pathlib import Path
import os
import re
import sys
import time

from .. import gpu
from ..protocol.core import Fault, digest, encoded, need, new_json, safe_path, uid
from ..protocol.message_v2 import exact

QUEUE = "bridge-gpu-queue/2"
IDENTITY = "bridge-experiment/1"
PERMIT = "bridge-gpu-permit/1"
VERSIONS = {"code", "model", "dataset", "environment"}


def arguments(modes):
    cmd = modes.add_parser("gpu-permit", help="Record one reviewed v2 placement locally; no send")
    cmd.add_argument("--queue", type=Path, required=True)
    cmd.add_argument("--snapshot", type=Path, action="append", default=[])
    cmd.add_argument("--also-target", action="append", default=[])
    cmd.add_argument("--operation-id", required=True)
    cmd.add_argument("--approve-sha256", required=True)
    status = modes.add_parser("gpu-permit-status", help="Verify a local permit by original ID")
    status.add_argument("--operation-id", required=True)
    for name in ("gpu-plan", "gpu-permit", "gpu-permit-status", "gpu-execute", "gpu-execution-status"):
        domain = modes.choices[name].add_mutually_exclusive_group()
        domain.add_argument("--pilot", action="store_true", help="Use the isolated CPU proof ledger")
        domain.add_argument("--pool", action="store_true", help="Use a registered live GPU pool")


def integer(value, low=1, high=2**31-1):
    need(type(value) is int and low <= value <= high, "invalid_resource_budget")


def experiment(job):
    return digest(encoded(dict(schema=IDENTITY, task=job["task"], params=job["params"],
                               versions=job["versions"], repeat=job["repeat"])))


def profile(task, versions):
    exact(versions, VERSIONS, "invalid_experiment_versions")
    return (gpu.label(task), *(gpu.label(versions[key]) for key in sorted(VERSIONS)))


def validate_job(job, pools):
    """Apply the same job constraints during planning and remote admission."""
    exact(job, {"task", "operation_id", "params", "versions", "repeat",
                "requires", "authorization", "preferred"}, "invalid_experiment")
    op = uid(job["operation_id"])
    profile(job["task"], job["versions"])
    integer(job["repeat"], 0)
    params = job["params"]
    need(type(params) is dict and len(params) <= 64 and "seed" in params and "repeat" not in params,
         "invalid_experiment_parameters")
    integer(params["seed"], 0, 2**63-1)
    for key, value in params.items():
        gpu.label(key)
        integer(value, 1-2**63, 2**63-1)
    req, auth = job["requires"], job["authorization"]
    exact(req, {"min_free_mib", "cpu_cores", "memory_mib", "runtime_seconds"},
          "invalid_requirements")
    for value in req.values():
        integer(value)
    exact(auth, {"targets", "expires_at", "max_runtime_seconds"}, "invalid_authorization")
    integer(auth["expires_at"], high=2**63-1)
    integer(auth["max_runtime_seconds"])
    need(req["runtime_seconds"] <= auth["max_runtime_seconds"], "runtime_exceeds_authorization")
    allowed = auth["targets"]
    need(type(allowed) is list and 1 <= len(allowed) <= len(pools)
         and all(type(t) is str and t in pools for t in allowed)
         and len(set(allowed)) == len(allowed), "invalid_authorized_targets")
    need(job["preferred"] is None or job["preferred"] in allowed, "unauthorized_preference")
    return op


def validate(data, targets):
    exact(data, {"schema", "pools", "jobs"}, "invalid_gpu_queue")
    pools, jobs = data["pools"], data["jobs"]
    need(data["schema"] == QUEUE and type(pools) is dict and 1 <= len(targets) <= 16
         and len(set(targets)) == len(targets) and set(targets) == set(pools), "gpu_target_mismatch")
    nodes, profiles = set(), {}
    for target, pool in pools.items():
        gpu.label(target)
        exact(pool, {"node", "observed_at", "profiles", "cpu_cores", "memory_mib"},
              "invalid_node_resources")
        node = gpu.label(pool["node"])
        need(node not in nodes, "duplicate_observer")
        nodes.add(node)
        integer(pool["observed_at"], high=2**63-1)
        for key in ("cpu_cores", "memory_mib"):
            integer(pool[key], low=0)
        items = pool["profiles"]
        need(type(items) is list and 1 <= len(items) <= 256, "invalid_profiles")
        profiles[target] = set()
        for item in items:
            exact(item, {"task", "versions"}, "invalid_profile")
            profiles[target].add(profile(item["task"], item["versions"]))

    need(type(jobs) is list and 1 <= len(jobs) <= 1024, "invalid_gpu_jobs")
    ids, seen = set(), set()
    for job in jobs:
        op = validate_job(job, pools)
        identity = experiment(job)
        need(op not in ids and identity not in seen, "duplicate_experiment")
        ids.add(op)
        seen.add(identity)
    return profiles


def fence(job):
    # Block old clients that only understand task + params. A legacy record
    # without this exact marker must always be reconciled, never upgraded.
    return dict(schema="bridge-gpu-v1-fence/1", fingerprint=gpu.fingerprint(job))


def ledger_paths(ledger, op, identity, old):
    return (safe_path(ledger / (op + ".json")),
            safe_path(ledger / "permits-v2" / (identity + ".json")),
            safe_path(ledger / (old + ".json")))


def conflict(ledger, job, identity):
    if ledger is None:
        return None
    op, fp, marker = ledger_paths(ledger, job["operation_id"], identity, gpu.fingerprint(job))
    if op.exists():
        return "operation_record_exists"
    if fp.exists():
        return "experiment_record_exists"
    if marker.exists() and gpu.load(marker, 4096) != fence(job):
        return "legacy_intent_exists"
    return None


def start_deadline(job):
    """Exclusive review cutoff. Even one instant of delay must fit before expiry."""
    return job["authorization"]["expires_at"] - job["requires"]["runtime_seconds"]


def check_resource_times(pools, states, now):
    for target, pool in pools.items():
        age = now - pool["observed_at"]
        if age < 0:
            states[target] = "resources_future_timestamp"
        elif age >= 90:
            states[target] = "resources_expired"


def plan(data, targets, documents, now, ledger=None, *, live_inventory=None):
    profiles = validate(data, targets)
    pools = data["pools"]
    if live_inventory is None:
        slots, states = gpu.inventory(pools, gpu.records(documents), now)
    else:
        need(not documents, "conflicting_gpu_sources")
        slots, states = live_inventory
    remaining = {t: [p["cpu_cores"], p["memory_mib"]] for t, p in pools.items()}
    check_resource_times(pools, states, now)

    results = []
    for job in data["jobs"]:
        op, identity = job["operation_id"], experiment(job)
        row = dict(operation_id=op, experiment_sha256=identity)
        results.append(row)
        reason = conflict(ledger, job, identity)
        if reason:
            row.update(state="reconcile", reason=reason)
            if reason == "experiment_record_exists":
                saved = gpu.load(ledger / "permits-v2" / (identity + ".json"), 4096)
                need(saved["decision"]["experiment_sha256"] == identity, "permit_index_mismatch")
                row["original_operation_id"] = uid(saved["decision"]["operation_id"])
            continue
        auth, req = job["authorization"], job["requires"]
        if auth["expires_at"] <= now:
            row.update(state="waiting", reason="authorization_expired")
            continue
        latest = start_deadline(job)
        if latest <= now:
            row.update(state="waiting", reason="authorization_too_short")
            continue
        wanted = profile(job["task"], job["versions"])
        eligible = [t for t in auth["targets"] if wanted in profiles[t]]
        if not eligible:
            row.update(state="waiting", reason="profile_unavailable")
            continue
        eligible = {t for t in eligible if states[t] == "candidate"
                    and remaining[t][0] >= req["cpu_cores"]
                    and remaining[t][1] >= req["memory_mib"]}
        # Prefer an approved node, then the smallest sufficient free card.
        slot = min((s for s in slots if s[1] in eligible and s[0] >= req["min_free_mib"]),
                   key=lambda s: (s[1] != job["preferred"], s[0]), default=None)
        if slot is None:
            row.update(state="waiting", reason="no_matching_capacity")
            continue
        slots.remove(slot)
        size, target, _, deadline = slot
        pool = pools[target]
        remaining[target][0] -= req["cpu_cores"]
        remaining[target][1] -= req["memory_mib"]
        until = min(deadline, pool["observed_at"] + 90, latest)
        decision = dict(schema=PERMIT, operation_id=op, experiment_sha256=identity,
                        legacy_sha256=gpu.fingerprint(job), target=target, node=pool["node"],
                        generation=1, valid_until=until, task_sha256=digest(encoded(job)),
                        requires=req)
        row.update(state="planned", target=target, node=pool["node"], free_mib=size,
                   valid_until=until, decision=decision, approve_sha256=digest(encoded(decision)))
    return dict(schema="bridge-gpu-plan/2", identity_schema=IDENTITY, targets=states,
                reservation=False, submitted=False, jobs=results)


def private_ledger(ledger):
    need(ledger is not None and ledger.is_dir(), "private_gpu_intents_directory_required")
    folder = safe_path(ledger / "permits-v2")
    need(folder.is_dir(), "private_permit_directory_required")
    if sys.platform == "linux":
        from ..platforms.linux import private_dir
        private_dir(ledger)
        private_dir(folder)


def persist(path, value):
    new_json(path, value)
    if sys.platform == "linux":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def status(ledger, target, operation_id):
    private_ledger(ledger)
    op = uid(operation_id)
    operation = safe_path(ledger / (op + ".json"))
    need(operation.exists(), "missing_or_incomplete_permit_reconcile")
    record = gpu.load(operation, 4096)
    exact(record, {"decision", "approve_sha256"}, "not_a_v2_permit")
    decision = record["decision"]
    exact(decision, {"schema", "operation_id", "target", "node", "generation", "valid_until",
                     "experiment_sha256", "legacy_sha256", "task_sha256", "requires"},
          "invalid_permit")
    need(decision["schema"] == PERMIT and decision["operation_id"] == op
         and decision["target"] == target and decision["generation"] == 1
         and digest(encoded(decision)) == record["approve_sha256"], "permit_mismatch")
    identity, old = decision["experiment_sha256"], decision["legacy_sha256"]
    need(all(type(v) is str and re.fullmatch("[a-f0-9]{64}", v) for v in (identity, old)),
         "invalid_permit_index")
    _, fp, marker = ledger_paths(ledger, op, identity, old)
    need(fp.exists() and marker.exists() and gpu.load(fp, 4096) == record
         and gpu.load(marker, 4096) == dict(schema="bridge-gpu-v1-fence/1", fingerprint=old),
         "incomplete_permit_reconcile")
    return dict(record, state="recorded" if time.time() < decision["valid_until"] else "expired",
                automatic_retry=False, reservation=False, submitted=False)


def issue(args, ledger, report, route, parser, registry):
    need(registry is not None and registry.is_file(), "registered_gpu_pair_required")
    private_ledger(ledger)
    op = uid(args.operation_id)
    item = next((j for j in report["jobs"] if j["operation_id"] == op), None)
    need(item and item["state"] == "planned" and item["target"] == args.target,
         "permit_unavailable_reconcile")
    need(args.approve_sha256 == item["approve_sha256"], "gpu_review_changed")
    check = ["--target", args.target, "check"]
    binding = route(parser().parse_args(check), registry, check)
    need(binding["target"] == args.target and binding["network"] is False, "gpu_pair_mismatch")
    decision = item["decision"]
    old = decision["legacy_sha256"]
    operation, identity, marker = ledger_paths(ledger, op, item["experiment_sha256"], old)
    record = dict(decision=decision, approve_sha256=args.approve_sha256)
    expected = dict(schema="bridge-gpu-v1-fence/1", fingerprint=old)
    need(time.time() < decision["valid_until"], "gpu_snapshot_expired")
    # A v1 writer also creates the marker exclusively before it can send.
    # Only matching, complete v2 records count. Retain any partial writes.
    try:
        if not marker.exists():
            persist(marker, expected)
        need(gpu.load(marker, 4096) == expected, "legacy_intent_exists")
        # Claim the experiment first so a crash cannot allow the same
        # experiment to be issued again with another operation ID.
        persist(identity, record)
        persist(operation, record)
    except (Fault, OSError, ValueError) as exc:
        raise Fault("permit_write_reconcile") from exc
    return status(ledger, args.target, op)
