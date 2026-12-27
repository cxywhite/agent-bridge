"""Offline capacity exchange and queue placement. No execution permits or device access."""
import re

from .. import gpu
from ..protocol.core import digest, encoded, need, uid
from ..protocol.message_v2 import exact
from . import planning

OFFER = "bridge-gpu-offer/1"
COSTS = "bridge-gpu-costs/1"
MAX_EXPLANATIONS = 256
TIMES = {"queue_seconds", "data_seconds", "environment_seconds",
         "execution_seconds", "handoff_seconds"}


def card_key(device):
    return digest(encoded(["bridge-gpu-device/1", device.lower()]))


def offer(target, node, document, now):
    """Export only derived capacity, retaining busy card keys for duplicate detection."""
    rows = gpu.records([document])
    need(set(rows) == {gpu.label(node)} and rows[node], "offer_observer_mismatch")
    slots, states = gpu.inventory({gpu.label(target): {"node": node}}, rows, now)
    need(states[target] in ("candidate", "no_idle_candidate"), "gpu_offer_" + states[target])
    snap, deadline = rows[node]
    sizes = {device: size for size, _, device, _ in slots}
    devices = {card_key(d["uuid"]): sizes.get(d["uuid"].lower(), 0) for d in snap["gpus"]}
    body = dict(schema=OFFER, node=node, target=target, observed_at=snap["observed_at"],
                valid_until=gpu.expiry(snap, deadline, now), devices=devices)
    return dict(body, sha256=digest(encoded(body)))


def inventory(pools, offers, now):
    states = dict.fromkeys(pools, "unavailable")
    slots, seen, targets = [], set(), set()
    for data in offers:
        exact(data, {"schema", "node", "target", "observed_at", "valid_until", "devices",
                     "sha256"}, "invalid_gpu_offer")
        body = {k: v for k, v in data.items() if k != "sha256"}
        need(data["schema"] == OFFER and data["sha256"] == digest(encoded(body)),
             "invalid_offer_checksum")
        target = gpu.label(data["target"])
        need(target in pools and target not in targets and pools[target]["node"] == data["node"],
             "offer_binding_changed")
        targets.add(target)
        start, end, devices = data["observed_at"], data["valid_until"], data["devices"]
        need(type(start) in (int, float) and type(end) in (int, float)
             and 0 < start < end <= start + 90 and type(devices) is dict and len(devices) <= 32,
             "invalid_gpu_offer")
        fresh = start <= now < end
        states[target] = "no_idle_candidate" if fresh else ("future_timestamp" if start > now else "expired")
        for key, size in devices.items():
            need(re.fullmatch("[0-9a-f]{64}", key) and type(size) is int and 0 <= size <= 2**40,
                 "invalid_offer_device")
            if fresh:
                need(key not in seen, "duplicate_gpu_identity")
                seen.add(key)
                if size:
                    slots.append((size, target, key, end))
                    states[target] = "candidate"
    return sorted(slots), states


def validate_costs(data, jobs):
    if data is None:
        return
    exact(data, {"schema", "observed_at", "margin_seconds", "jobs"}, "invalid_queue_costs")
    need(data["schema"] == COSTS and type(data["jobs"]) is dict
         and 1 <= len(data["jobs"]) <= len(jobs), "invalid_queue_costs")
    planning.integer(data["observed_at"], high=2**63-1)
    planning.integer(data["margin_seconds"], low=0)
    for op, estimates in data["jobs"].items():
        need(uid(op) in jobs and type(estimates) is dict and estimates, "invalid_cost_job")
        job = jobs[op]["job"]
        need(set(estimates) <= set(job["authorization"]["targets"]), "unauthorized_cost_target")
        for costs in estimates.values():
            exact(costs, TIMES, "invalid_cost_estimate")
            for value in costs.values():
                planning.integer(value, low=0)
            need(0 < costs["execution_seconds"] <= job["requires"]["runtime_seconds"],
                 "invalid_execution_estimate")


def constraints(state, pool, available, initial, cards, req, count):
    """Only summarize a failed matching target. No device identity or process details."""
    if state not in ("candidate", "no_idle_candidate"):
        return dict(required=count, idle=None, eligible=None, constraints=[state])
    reasons = []
    threshold = req["min_free_mib"]
    eligible = sum(s[0] >= threshold for s in cards)
    if state == "no_idle_candidate":
        reasons.append(state)
    elif eligible < count:
        if len(cards) < count:
            reasons.append("gpu_count")
        if eligible < len(cards):
            reasons.append("min_free_mib")
        if sum(s[0] >= threshold for s in initial) > eligible:
            reasons.append("gpu_charged_earlier")
    for key, left in zip(("cpu_cores", "memory_mib"), available):
        if left < req[key]:
            reasons.append(key)
            if left < pool[key]:
                reasons.append(key + "_charged_earlier")
    return dict(required=count, idle=len(cards), eligible=eligible, constraints=reasons)


def allocate(rows, jobs, pools, profiles, slots, states, now, head, costs, *, explain=False):
    """Greedy STRICT_PACK. Charge host budgets once, only after the full group fits."""
    validate_costs(costs, jobs)
    remaining = {t: [p["cpu_cores"], p["memory_mib"]] for t, p in pools.items()}
    cards = {t: [] for t in pools}
    for slot in slots:  # Both inventory readers sort smallest sufficient card first.
        cards[slot[1]].append(slot)
    if explain:
        initial = {t: tuple(group) for t, group in cards.items()}
        budget = MAX_EXPLANATIONS
    for row in rows:
        if row["state"] != "waiting":
            continue
        op = row["operation_id"]
        item = jobs[op]
        job, count = item["job"], item["gpu_count"]
        auth, req = job["authorization"], job["requires"]
        wanted = planning.profile(job["task"], job["versions"])
        targets = [t for t in auth["targets"] if wanted in profiles[t]
                   and item["bound_target"] in (None, t)]
        if not targets:
            row["reason"] = "profile_unavailable"
            continue
        estimates = costs["jobs"].get(op) if costs else None
        if estimates and not 0 <= now - costs["observed_at"] < 90:
            row["reason"] = "stale_costs"
            continue
        options = {}
        reason = "no_matching_capacity"
        for target in targets:
            cpu, memory = remaining[target]
            if (states[target] != "candidate" or cpu < req["cpu_cores"]
                    or memory < req["memory_mib"]):
                continue
            group = [s for s in cards[target] if s[0] >= req["min_free_mib"]][:count]
            if len(group) < count:
                continue
            until = min(group[0][3], pools[target]["observed_at"] + 90, planning.start_deadline(job))
            eta = 0
            if estimates:
                if target not in estimates:
                    if reason == "no_matching_capacity":
                        reason = "cost_unavailable"
                    continue
                estimate = estimates[target]
                eta = sum(estimate.values())
                preparation = eta - estimate["execution_seconds"]
                until = min(until, planning.start_deadline(job) - preparation,
                            costs["observed_at"] + 90)
                if until <= now:
                    reason = "cost_exceeds_authorization"
                    continue
            options[target] = (eta, sum(s[0] for s in group), target, until, group)
        if not options:
            row["reason"] = reason
            if explain and reason == "no_matching_capacity":
                if len(targets) <= budget:
                    row["capacity"] = {
                        t: constraints(states[t], pools[t], remaining[t], initial[t], cards[t], req, count)
                        for t in targets}
                    budget -= len(targets)
                else:
                    row["capacity_truncated"] = True
            continue
        best = min(options.values())
        preferred = options.get(job["preferred"])
        if preferred and (not estimates or preferred[0] - best[0] <= costs["margin_seconds"]):
            best = preferred
        eta, _, target, until, group = best
        remaining[target][0] -= req["cpu_cores"]
        remaining[target][1] -= req["memory_mib"]
        for slot in group:
            cards[target].remove(slot)
        row.update(state="candidate", target=target, free_mib=group[0][0], valid_until=until)
        if count > 1:
            row["group_free_mib"] = [s[0] for s in group]
        if estimates:
            row["estimated_seconds"] = eta
            if preferred:
                row["gain_seconds"] = preferred[0] - eta
        if item["bound_target"] is None:
            review = dict(schema="bridge-queue-placement/1", head=head, operation_id=op,
                          target=target, valid_until=until, group=group, pool=pools[target],
                          estimates=estimates, gain=row.get("gain_seconds"),
                          observed_at=costs["observed_at"] if estimates else None,
                          margin=costs["margin_seconds"] if estimates else None)
            row["placement_sha256"] = digest(encoded(review))
