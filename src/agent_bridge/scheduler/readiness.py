"""Two read-only samples per pinned node. No execution rights or reservations."""
from concurrent.futures import ThreadPoolExecutor
import subprocess
import time

from .. import gpu
from ..protocol.core import Fault, need, safe_path
from ..protocol.message_v2 import exact
from . import dispatch, planning, pool

MAX_LIVE_QUERIES = 4


def inspect(row, target, node, count, minimum):
    exact(row, {"target", "node", "checks", "candidates", "stable", "cards", "minimum",
                "remote_clock", "approved", "submitted", "reserved"}, "invalid_readiness")
    need(row["target"] == target and row["node"] == node
         and row["approved"] is row["submitted"] is row["reserved"] is False
         and type(row["cards"]) is int and row["cards"] == count
         and type(row["minimum"]) is int and row["minimum"] == minimum,
         "readiness_binding_changed")
    planning.integer(row["remote_clock"], high=2**63-1)
    checks = row["checks"]
    need(type(checks) is list and len(checks) == 2, "readiness_missing_sample")
    eligible = []
    indexes = None
    for sample in checks:
        need(type(sample) is list and 1 <= len(sample) <= 16, "invalid_readiness_sample")
        seen, allowed = set(), set()
        for card in sample:
            exact(card, {"index", "reason", "free_mib", "used_mib", "utilization"}, "invalid_readiness_card")
            for key in ("index", "free_mib", "used_mib"):
                planning.integer(card[key], low=0)
            index = card["index"]
            need(index not in seen, "readiness_duplicate_device")
            seen.add(index)
            gpu.label(card["reason"])
            util = card["utilization"]
            need(util is None or type(util) is int and 0 <= util <= 100, "invalid_readiness_utilization")
            if card["reason"] == "candidate":
                need(util is not None and util <= 5 and card["used_mib"] <= 512,
                     "readiness_unsafe_candidate")
                if card["free_mib"] >= minimum:
                    allowed.add(index)
        # The pool emits devices in pinned manifest UUID order. A permutation
        # means the same visible index may refer to a different device.
        ordered = tuple(card["index"] for card in sample)
        need(indexes is None or indexes == ordered, "readiness_inventory_changed")
        indexes = ordered
        eligible.append(allowed)
    stable = sorted(eligible[0] & eligible[1])
    need(type(row["stable"]) is list and all(type(i) is int for i in row["stable"])
         and row["stable"] == stable and type(row["candidates"]) is int
         and row["candidates"] == len(stable), "readiness_group_changed")
    return dict(observed=stable, inventory=len(indexes), devices=checks[-1],
                observed_group=stable[:count] if len(stable) >= count else [],
                state="approval_required" if len(stable) >= count else "waiting_for_gpu")


def limits(args):
    targets = [args.target, *args.also_target]
    count, minimum = args.gpu_count, args.min_free_mib
    need(args.state is None and 1 <= len(targets) <= 16 and len(set(targets)) == len(targets),
         "invalid_readiness_targets")
    for target in targets:
        gpu.label(target)
    planning.integer(count, 1, 32)
    planning.integer(minimum, 2048)
    return targets, count, minimum


def run(args, registry, route, parser):
    targets, count, minimum = limits(args)
    need(registry is not None and registry.is_file(), "invalid_readiness_targets")
    bindings = {}
    for target in targets:
        command = ["--target", gpu.label(target), "check"]
        check = route(parser().parse_args(command), registry, command)
        need(check["network"] is False and check["target"] == target, "readiness_pair_mismatch")
        bindings[target] = dispatch.endpoint(registry.parent / "gpu-live", target, registry)
    need(len({c["node"] for c, _ in bindings.values()}) == len(bindings)
         and len({cid for _, cid in bindings.values()}) == len(bindings), "duplicate_readiness_node")
    observations = {}
    for target, (config, cid) in bindings.items():
        started = time.monotonic()
        try:
            row = dispatch.exchange(config, cid, "readiness", dict(cards=count, minimum=minimum))
        except (OSError, subprocess.SubprocessError, ValueError, Fault) as exc:
            raise Fault("readiness_unavailable") from exc
        result = inspect(row, target, config["node"], count, minimum)
        result["elapsed_ms"] = round((time.monotonic()-started)*1000)
        result["remote_minus_receive_ms"] = row["remote_clock"] - int(time.time()*1000)
        observations[target] = result
    return dict(schema="bridge-readiness/1", observations=observations, submitted=False,
                permit_issued=False, reservation=False, automatic_retry=False, runnable=False)


def _empty(source, state, reason):
    return dict(source=source, state=state, reason=reason, inventory=None, candidates=None,
                group_available=None, sampled_at=None, valid_until=None, can_submit=False)


def _snapshot(entry, minimum, now):
    """Empty container visibility cannot prove absence of hardware on the host."""
    source = "configured_observer"
    if entry is None:
        return _empty(source, "unobservable", "missing_observation")
    snap, deadline = entry
    if snap.get("error") is not None:
        return _empty(source, "unobservable", "telemetry_unavailable")
    until = gpu.expiry(snap, deadline, now)
    if until <= now:
        return _empty(source, "unknown", "stale_or_invalid_snapshot")
    devices = snap["gpus"]
    need(type(devices) is list and len(devices) <= 32, "invalid_gpu_list")
    if not devices and snap["scope"] != "host":
        return _empty(source, "unobservable", "empty_container_view")
    seen = set()
    for card in devices:
        need(type(card) is dict and type(card.get("uuid")) is str and gpu.GPU.fullmatch(card["uuid"])
             and card["uuid"].lower() not in seen, "invalid_gpu_identity")
        seen.add(card["uuid"].lower())
        if (card.get("state") not in ("occupied", "idle_candidate", "memory_in_use")
                or card.get("errors") != [] or type(card.get("processes")) is not list
                or type(card.get("memory")) is not dict or type(card.get("utilization_pct")) is not int
                or not 0 <= card["utilization_pct"] <= 100 or "mig_mode" not in card):
            return _empty(source, "unobservable", "incomplete_telemetry")
        total, used, free = (card["memory"].get(k) for k in ("total", "used", "free"))
        if (not all(type(v) is int and v >= 0 for v in (total, used, free))
                or not 0 < total <= 2**60 or used + free > total):
            return _empty(source, "unobservable", "incomplete_telemetry")
    result = _empty(source, "supported", "observed")
    result.update(inventory=len(devices), scope=snap["scope"], sampled_at=snap["observed_at"],
                  valid_until=until, candidates=sum(gpu.free_mib(d) >= minimum for d in devices))
    return result


def _live(cfg, cid, target, count, minimum):
    source = "approved_maintenance_receipt"
    # Bound age in the caller's clock domain, including connection time and
    # time waiting for the batch. Do not compare two machines' wall clocks.
    start = time.monotonic()
    wall = time.time()
    row = dispatch.exchange(cfg, cid, "readiness", dict(cards=count, minimum=minimum))
    data = inspect(row, target, cfg["node"], count, minimum)
    known = {"candidate", "device_busy", "memory_in_use", "insufficient_free_memory",
             "compute_mode_unavailable", "mig_not_registered"}
    if any(card["reason"] not in known for sample in row["checks"] for card in sample):
        return _empty(source, "unobservable", "incomplete_telemetry")
    finished = time.monotonic()
    result = _empty(source, "supported", "observed")
    result.update(inventory=data["inventory"], candidates=len(data["observed"]), scope="container",
                  sampled_at=row["remote_clock"]/1000, sampled_clock="node", valid_clock="client",
                  valid_until=wall + pool.MAX_SNAPSHOT_AGE,
                  deadline=start + pool.MAX_SNAPSHOT_AGE, finished=finished,
                  query_ms=round((finished - start) * 1000))
    return result


def preflight(args, registry, route, parser):
    """Discovery is offline by default. Never promote an unavailable view to another backend."""
    targets, count, minimum = limits(args)
    inspection_batch = getattr(args, 'inspection_batch', None)
    inspection_pin = getattr(args, 'inspection_sha256', None)
    need(bool(inspection_batch) == bool(inspection_pin) and (not inspection_batch or args.observe),
         'inspection_requires_explicit_observe')
    source = ("approved_inspection" if inspection_batch else
              "configured_observer" if args.snapshot else
              "approved_maintenance_receipt" if args.observe else "local_binding")
    rows, bindings = {}, {}
    failures = (Fault, OSError, ValueError, TypeError, KeyError, EOFError, subprocess.SubprocessError)
    for target in targets:
        rows[target] = _empty(source, "not_configured", "missing_endpoint")
        if registry is None:
            continue
        try:
            command = ["--target", target, "check"]
            checked = route(parser().parse_args(command), registry, command)
            need(checked["network"] is False and checked["target"] == target, "readiness_pair_mismatch")
            if checked.get("client") != "pinned":
                continue
            ledger = safe_path(registry.parent / "gpu-live")
            path = safe_path(ledger / "endpoints" / (target + ".json"))
            try:
                path.stat()
            except FileNotFoundError:
                continue
            cfg, cid = dispatch.endpoint(ledger, target, registry)
            need(cfg["target"] == target, "readiness_pair_mismatch")
            bindings[target] = cfg, cid
        except PermissionError:
            rows[target] = _empty(source, "forbidden", "local_access_denied")
        except failures:
            rows[target] = _empty(source, "unknown", "binding_unverified")
    snapshots = {}
    if args.snapshot and bindings:
        try:
            snapshots = gpu.records([gpu.load(args.snapshot, gpu.MIB)])
        except failures as exc:
            for target in bindings:
                rows[target] = (_empty(source, "forbidden", "access_denied") if isinstance(exc, PermissionError)
                                else _empty(source, "unknown", "invalid_snapshot"))
            bindings = {}

    def observe(target):
        cfg, cid = bindings[target]
        try:
            if args.snapshot:
                return _snapshot(snapshots.get(cfg["node"]), minimum, time.time())
            if args.observe:
                if inspection_batch:
                    from . import field
                    import re
                    need(re.fullmatch('[0-9]{8}-[a-z0-9]{1,16}', inspection_batch)
                         and re.fullmatch('[0-9a-f]{64}', inspection_pin), 'invalid_inspection_batch')
                    began, wall = time.monotonic(), time.time()
                    row = field.request((cfg,cid), inspection_batch, 'observe', pin=inspection_pin,
                                        model=None, collection='models', headers=False, kv=None)
                    sample = row['gpu']
                    state = 'supported' if sample['state'] == 'observed' else 'forbidden' if sample['state'] == 'blocked' else 'unobservable'
                    out = _empty('approved_inspection', state, sample['reason'])
                    out.update(resources=row['resources'], gpu=sample, sampled_at=sample['observed_at'])
                    if 'transport' in row:
                        out['transport'] = row['transport']
                    finished = time.monotonic()
                    out.update(deadline=began+5, finished=finished, valid_until=wall+5,
                               sampled_clock='node', valid_clock='client',
                               query_ms=round((finished-began)*1000))
                    if sample['fresh_for_decision']:
                        out['inventory'] = len(sample['devices'])
                    elif sample['state'] == 'observed':
                        out.update(state='unknown', reason='expired')
                    return out
                return _live(cfg, cid, target, count, minimum)
            return dict(_empty(source, "supported", "not_sampled"), query="gpu-readiness")
        except PermissionError:
            return _empty(source, "forbidden", "access_denied")
        except failures as exc:
            known = {'connection_closed', 'connection_unavailable', 'ssh_banner_timeout',
                     'ssh_banner_closed', 'ssh_identity_rejected', 'ssh_maxstartups', 'ssh_proxy_forward_failed',
                     'timeout', 'policy_denied', 'remote_policy_denied', 'action_denied'}
            signal = getattr(exc,'transport_code',None)
            reason = (signal if signal in known else
                      'timeout' if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)) else
                      'connection_closed' if isinstance(exc, (ConnectionError, EOFError)) else
                      str(exc) if isinstance(exc, Fault) and str(exc) in known else 'observation_unverified')
            state = 'forbidden' if reason in {'policy_denied', 'remote_policy_denied', 'action_denied'} else 'unobservable'
            return _empty(source, state, reason)

    unique = []
    for target, (cfg, cid) in bindings.items():
        if any(other != target and (node["node"] == cfg["node"] or ident == cid)
               for other, (node, ident) in bindings.items()):
            rows[target] = _empty(source, "unknown", "duplicate_binding")
        else:
            unique.append(target)
    if args.observe and len(unique) > 1:
        # Workers only read verified bindings. Merge in request order on the caller.
        with ThreadPoolExecutor(max_workers=MAX_LIVE_QUERIES) as executor:
            rows.update(zip(unique, executor.map(observe, unique)))
    else:
        for target in unique:
            rows[target] = observe(target)
    now, mono = time.time(), time.monotonic()
    for row in rows.values():
        deadline = row.pop("deadline", None)
        finished = row.pop("finished", None)
        if finished is not None:
            row["wait_for_batch_ms"] = round((mono - finished) * 1000)
        if deadline is not None and 'gpu' in row:
            row['gpu']['sample_age_upper_ms'] = max(0, round((mono-(deadline-5))*1000))
        if row["valid_until"] is None:
            continue
        if now >= row["valid_until"] or deadline is not None and mono >= deadline:
            row.update(state="unknown", reason="expired", candidates=None, inventory=None)
            if 'gpu' in row:
                row['gpu']['fresh_for_decision'] = False
                from .field import expire_budget
                expire_budget(row.get('resources', {}))
            if deadline is not None:
                row["expired_during"] = ("query" if finished >= deadline else
                                         "batch_wait" if mono >= deadline else "wall_clock")
        else:
            row["group_available"] = row["candidates"] >= count if row["candidates"] is not None else None
    return dict(schema="bridge-gpu-preflight/1", observations=rows, cards=count, minimum_mib=minimum,
                role="maintenance" if args.observe else "local_reader",
                submitted=False, permit_issued=False, reservation=False, automatic_retry=False,
                runnable=False)
