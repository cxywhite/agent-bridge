"""One authoritative coordinator and a separate durable gate at each trusted node.

No transport or authority is inferred from a packet. Callers authenticate peers
and provide the local registration. Existing v1 ledgers are never migrated.
"""
from copy import deepcopy
from dataclasses import dataclass
import time
from uuid import uuid4

from .. import gpu
from ..protocol.core import Fault, digest, encoded, need, uid
from . import coordinator, planning

SCHEMA = "bridge-attempt/1"
REASONS = {"device", "capacity", "expired", "released"}
MAX_ROUNDS = 128


def checksum(value):
    return digest(encoded(value))


def number(value, low=0):
    need(type(value) is int and low <= value < 2**63, "invalid_attempt_integer")
    return value


@dataclass(frozen=True)
class Registration:
    """Constructed by the owner from a reviewed job and policy, never by a peer."""
    job_sha256: str
    cards: int = 1
    attempts: int = 1
    fixed: str | None = None
    retry_failed: bool = False
    offline: bool = False

    def check(self, job):
        planning.validate_job(job, job["authorization"]["targets"])
        need(self.job_sha256 == checksum(job), "registration_changed")
        planning.integer(self.cards, 1, 32)
        planning.integer(self.attempts, 1, MAX_ROUNDS)
        need(type(self.retry_failed) is bool and type(self.offline) is bool
             and (self.fixed is None or self.fixed in job["authorization"]["targets"])
             and (not self.offline or self.fixed is not None), "invalid_attempt_policy")


def live(job, ticket, now):
    end = job["authorization"]["expires_at"]
    return (ticket["issued"] <= number(now, 1) < ticket["until"]
            and now + job["requires"]["runtime_seconds"] <= end)


def verify(job, policy, ticket, target):
    policy.check(job)
    auth = job["authorization"]
    generation = number(ticket["generation"], 1)
    issued = number(ticket["issued"], 1)
    until = number(ticket["until"], 1)
    need(target in auth["targets"] and policy.fixed in (None, target)
         and generation <= policy.attempts and issued < until <= min(issued + 90, auth["expires_at"])
         and issued + job["requires"]["runtime_seconds"] <= auth["expires_at"],
         "invalid_attempt_scope")
    expected = dict(schema=SCHEMA, job_id=job["operation_id"], experiment=planning.experiment(job),
                    attempt_id=uid(ticket["attempt_id"]), generation=generation,
                    policy=checksum(vars(policy)), target=gpu.label(target),
                    issued=issued, until=until)
    need(encoded(ticket) == encoded(expected), "invalid_attempt_ticket")
    return expected


class Store:
    """Single files are exclusive commit points. Ambiguous writes require readback."""
    def __init__(self, root):
        self.root = coordinator.private(root)

    def get(self, key):
        path = self.root / (gpu.label(key) + ".json")
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        try:
            row = gpu.load(path, 16384)
            value = row["body"]
            need(type(value) is dict and row == dict(body=value, sha256=checksum(value)),
                 "attempt_record_corrupt")
            return value
        except (ValueError, KeyError, TypeError, OSError, Fault) as exc:
            raise Fault("attempt_record_reconcile") from exc

    def put(self, key, value):
        need(len(encoded(value)) <= 16000, "attempt_record_too_large")
        path = self.root / (gpu.label(key) + ".json")
        try:
            planning.persist(path, dict(body=value, sha256=checksum(value)))
        except (OSError, Fault) as exc:
            raise Fault("attempt_commit_reconcile") from exc


def key(ticket, stage):
    return checksum([ticket["experiment"], ticket["generation"], stage])


def validate_receipt(ticket, row):
    state, reason = row["state"], row["reason"]
    valid = ((state == "not_started" and reason in REASONS)
             or (state in ("completed", "failed") and reason == "exit"))
    need(valid and row == dict(ticket=ticket, state=state, reason=reason, released=True)
         and row["released"] is True and encoded(row["ticket"]) == encoded(ticket),
         "attempt_receipt_mismatch")
    return state


class Authority:
    """All competing targets share one durable writer domain."""
    def __init__(self, root):
        self.store = Store(root)

    def status(self, job, policy):
        policy.check(job)
        identity = planning.experiment(job)
        binding = self.store.get(checksum(["experiment", identity]))
        operation = self.store.get(checksum(["job", job["operation_id"]]))
        if binding is None and operation is None:
            return dict(state="waiting", generation=0)
        expected = dict(policy=checksum(vars(policy)), job_id=job["operation_id"])
        need(binding == operation == expected, "attempt_binding_reconcile")
        result = dict(state="waiting", generation=0)
        for generation in range(1, policy.attempts + 1):
            issued = self.store.get(checksum([identity, generation, "grant"]))
            if issued is None:
                break
            ticket = verify(job, policy, issued, issued["target"])
            need(ticket["generation"] == generation and result["state"] == "waiting",
                 "attempt_sequence_reconcile")
            row = self.store.get(key(ticket, "ack"))
            result = dict(state="unresolved", generation=generation, ticket=ticket)
            if row is None:
                break
            result["ack_at"] = number(row["ack_at"], issued["issued"])
            row = row["receipt"]
            state = validate_receipt(ticket, row)
            if (state == "not_started" or state == "failed" and policy.retry_failed) and generation < policy.attempts:
                state = "waiting"
            result.update(state=state, receipt=row)
        return result

    def grant(self, job, policy, target, *, now, until, expected_generation):
        prior = self.status(job, policy)
        need(prior["state"] == "waiting" and number(expected_generation) == prior["generation"],
             "attempt_not_available")
        if expected_generation:
            from .progress import eligible_again
            need(eligible_again(prior, now), "attempt_backoff")
        ticket = verify(job, policy, dict(
            schema=SCHEMA, job_id=job["operation_id"], experiment=planning.experiment(job),
            attempt_id=str(uuid4()), generation=expected_generation + 1,
            policy=checksum(vars(policy)), target=target, issued=now, until=until), target)
        if not expected_generation:
            binding = dict(policy=ticket["policy"], job_id=ticket["job_id"])
            for index in (["experiment", ticket["experiment"]], ["job", ticket["job_id"]]):
                existing = self.store.get(checksum(index))
                if existing is None:
                    self.store.put(checksum(index), binding)
                else:
                    need(existing == binding, "attempt_binding_reconcile")
        self.store.put(key(ticket, "grant"), ticket)
        return ticket

    def acknowledge(self, job, policy, ticket, node, *, now=None):
        # Pull from the authenticated node interface. Never accept an agent's report.
        status = self.status(job, policy)
        need(node.target == ticket["target"] and encoded(ticket) == encoded(status.get("ticket")),
             "attempt_wrong_owner")
        if "receipt" in status:
            return status
        row = node.query(job, policy, deepcopy(ticket))
        validate_receipt(ticket, row)
        at = int(time.time()) if now is None else number(now, ticket["issued"])
        need(at >= ticket["issued"], "attempt_clock_regressed")
        self.store.put(key(ticket, "ack"), dict(ack_at=at, receipt=row))
        return self.status(job, policy)


class Gate:
    """Release and consumption compete for the very same immutable file."""
    def __init__(self, root, target):
        self.store = Store(root)
        self.target = gpu.label(target)

    def accept(self, job, policy, ticket, authority):
        """Pin the exact committed grant before a disconnect. Do not trust a peer's fields."""
        checked = verify(job, policy, ticket, self.target)
        status = authority.status(job, policy)
        need(status["state"] == "unresolved" and status["ticket"] == checked, "unconfirmed_attempt")
        tag = key(checked, "accepted")
        old = self.store.get(tag)
        if old is None:
            self.store.put(tag, checked)
        else:
            need(old == checked, "attempt_binding_reconcile")

    def accepted(self, ticket):
        need(self.store.get(key(ticket, "accepted")) == ticket, "unconfirmed_attempt")

    def consume(self, job, policy, ticket, now, *, connected):
        checked = verify(job, policy, ticket, self.target)
        self.accepted(checked)
        need((connected is True or policy.offline) and live(job, checked, now), "attempt_unavailable")
        self.store.put(key(checked, "gate"), dict(ticket=checked, state="consumed"))

    def refuse(self, job, policy, ticket, reason):
        checked = verify(job, policy, ticket, self.target)
        self.accepted(checked)
        need(reason in REASONS, "attempt_refusal_invalid")
        self.store.put(key(checked, "gate"), dict(ticket=checked, state="not_started",
                                                  reason=reason, released=True))

    def release_unstarted(self, job, policy, ticket, authority):
        self.accept(job, policy, ticket, authority)
        if self.store.get(key(ticket, "gate")) is None:
            self.refuse(job, policy, ticket, "released")
        need(self.query(job, policy, ticket)["state"] == "not_started", "attempt_already_consumed")

    def exited(self, job, policy, ticket, success):
        """Only the local supervisor calls this after all workers exited and locks released."""
        checked = verify(job, policy, ticket, self.target)
        need(type(success) is bool and self.store.get(key(checked, "gate")) ==
             dict(ticket=checked, state="consumed"), "attempt_not_consumed")
        self.store.put(key(checked, "exit"), dict(ticket=checked, state="completed" if success else "failed",
                                                 reason="exit", released=True))

    def query(self, job, policy, ticket):
        checked = verify(job, policy, ticket, self.target)
        gate = self.store.get(key(checked, "gate"))
        outcome = self.store.get(key(checked, "exit"))
        if gate == dict(ticket=checked, state="consumed"):
            if outcome is not None:
                need(validate_receipt(checked, outcome) in ("completed", "failed"), "attempt_bad_exit")
                return outcome
        elif gate is not None:
            need(outcome is None and validate_receipt(checked, gate) == "not_started", "attempt_bad_gate")
            return gate
        raise Fault("attempt_execution_unknown")
