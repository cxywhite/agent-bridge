"""Agent Knowledge API v1. Shared reader only, no owner, personal or execution API."""
from pathlib import Path
import re
import subprocess
import sys

from .. import gpu
from ..protocol.core import Fault, encoded, need, safe_path, strict_json_loads, uid
from . import attempts

API = "bridge-knowledge/1"


def sha(value):
    need(type(value) is str and re.fullmatch("[a-f0-9]{64}", value), "invalid_revision")
    return value


def shared_reader(program, expected):
    """The deployment supplies the absolute installed program and an independent pin."""
    import hashlib

    need(Path(program).is_absolute() and Path(program).name == "knowledge.pyz", "invalid_reader")
    program = safe_path(program)
    sha(expected)

    def query(data):
        path = safe_path(program)
        need(path.is_file() and path.stat().st_size <= 8 * gpu.MIB
             and hashlib.sha256(path.read_bytes()).hexdigest() == expected, "reader_changed")
        result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", str(path), "shared"],
                                input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=5, check=False)
        need(result.returncode == 0, "reader_failed")
        return result.stdout
    return query


def query_bytes(q, hints=(), must=()):
    def sanitized(text, limit):
        need(type(text) is str and 1 <= len(text) <= limit and text.strip()
             and not re.search(r"[\\/:@\x00-\x1f]|\b(?:\d{1,3}\.){3}\d|[a-fA-F0-9]{24}", text),
             "invalid_knowledge_query")
        return text
    def terms(items):
        need(type(items) in (tuple, list) and len(items) <= 4, "invalid_query_terms")
        return [sanitized(t, 40) for t in items]
    raw = encoded(dict(q=sanitized(q, 240), hints=terms(hints), must=terms(must)))
    need(len(raw) <= 2048, "knowledge_query_too_long")
    return raw


class Knowledge:
    """Pins, scope and mapping come only from the reviewed local configuration."""
    def __init__(self, scope, reader, allowed, mapping=None, outbox=None):
        self.scope = gpu.label(scope)
        self.reader, self.allowed = reader, allowed
        self.mapping = dict(mapping or {})
        self.outbox = outbox

    def check(self, reference, environment):
        if type(reference) is not dict or set(reference) != {"source", "revision", "scope", "environment"}:
            return False
        source, rev = gpu.label(reference["source"]), sha(reference["revision"])
        return (gpu.label(reference["scope"]) == self.scope
                and sha(reference["environment"]) == sha(environment)
                and self.allowed(self.scope, source, rev, environment) is True)

    def search(self, environment, q, hints=(), must=()):
        raw = query_bytes(q, hints, must)
        try:
            data = self.reader(raw)
            need(type(data) is bytes and len(data) <= 2048, "invalid_knowledge_response")
            row = strict_json_loads(data)
            need(type(row) is dict and row.get("reference_only") is True, "untrusted_reference")
            if row["state"] in ("no_candidate", "clarify", "review_required", "incomplete",
                                "budget_blocked", "unavailable"):
                return dict(state=row["state"], reference_only=True)
            paragraphs = row["paragraphs"]
            need(row["state"] == "review" and row["publication"] == "proposed"
                 and type(paragraphs) is list and 0 < len(paragraphs) <= 16
                 and all(type(p) is str and p.strip() for p in paragraphs), "invalid_knowledge_result")
            ref = dict(source=gpu.label(row["source"]), revision=sha(row["revision"]),
                       scope=self.scope, environment=sha(environment))
            if not self.check(ref, environment):
                return dict(state="review_required", reference_only=True)
            return dict(state="review", reference_only=True, reference=ref, paragraphs=paragraphs)
        except (Fault, KeyError, ValueError, OSError, TypeError, RuntimeError, subprocess.SubprocessError):
            return dict(state="unavailable", reference_only=True)

    def read(self, reference, environment, q, hints=(), must=()):
        """No path or private lookup. Repeat the pinned query and match the exact revision."""
        row = self.search(environment, q, hints, must)
        if row.get("reference") != reference or row["state"] != "review":
            return dict(state="review_required", reference_only=True)
        return row

    def _event(self, kind, task, proof, **fields):
        need(self.outbox is not None, "knowledge_read_only")
        event = dict(schema=API, scope=self.scope, task_id=uid(task), kind=kind,
                     proof=sha(proof), **fields)
        key = attempts.checksum(event)
        old = self.outbox.get(key)
        if old is None:
            self.outbox.put(key, event)
        else:
            need(old == event, "knowledge_event_reconcile")
        return dict(state="pending_review", event_id=key, published=False)

    def propose(self, task, proof, *, phase, symptom, environment, solution, counterexample):
        """Only catalog codes and evidence digests. Details stay at the source."""
        return self._event("proposal", task, proof, phase=gpu.label(phase),
                           symptom=gpu.label(symptom), environment=sha(environment),
                           solution=gpu.label(solution), counterexample=gpu.label(counterexample))

    def feedback(self, task, proof, reference, environment, outcome, *, synthetic):
        need(self.check(reference, environment), "knowledge_review_required")
        need(type(synthetic) is bool and outcome in ("succeeded", "failed", "inconclusive", "not_used"),
             "invalid_knowledge_feedback")
        pair = (reference["source"], reference["revision"])
        if pair not in self.mapping:
            return dict(state="unmapped", published=False)
        entry, revision = self.mapping[pair]
        return self._event("feedback", task, proof, knowledge_id=uid(entry),
                           knowledge_revision=sha(revision), data_kind="synthetic" if synthetic
                           else "real_observation", outcome=outcome, reference=reference)

    def report_failure(self, task, proof, reference, environment, *, synthetic):
        return self.feedback(task, proof, reference, environment, "failed", synthetic=synthetic)

    def suggest_rule(self, reference, environment, *, synthetic):
        """Local suggestion from pending events. A counterexample prevents promotion."""
        need(self.outbox is not None and self.check(reference, environment)
             and type(synthetic) is bool, "knowledge_review_required")
        mapping = self.mapping.get((reference["source"], reference["revision"]))
        successes, blockers = set(), set()
        for row in self.outbox.rows():
            if (row["kind"] == "feedback" and row["scope"] == self.scope
                    and row["reference"] == reference
                    and (row["knowledge_id"], row["knowledge_revision"]) == mapping
                    and row["data_kind"] == ("synthetic" if synthetic else "real_observation")):
                if row["outcome"] == "succeeded":
                    successes.add(row["task_id"])
                elif row["outcome"] == "failed":
                    blockers.add(row["task_id"])
        return dict(independent=len(successes - blockers), counterexamples=len(blockers),
                    suggest_review=len(successes) >= 3 and not blockers, actionable=False)


class Outbox(attempts.Store):
    """Dedicated bounded private folder. Only a trusted reviewer can publish separately."""
    def __init__(self, root, limit=1024):
        super().__init__(root)
        self.limit = min(attempts.number(limit, 1), 4096)

    def rows(self):
        for i, path in enumerate(self.root.iterdir()):
            need(i < self.limit and path.suffix == ".json", "outbox_reconcile")
            row = self.get(sha(path.stem))
            need(row and row["schema"] == API and attempts.checksum(row) == path.stem, "outbox_reconcile")
            yield row

    def put(self, key, value):
        need(sum(1 for _ in self.rows()) < self.limit, "outbox_full")
        super().put(key, value)
