"""Optional diagnosis outside dispatch. One bounded private journal per sharing scope."""
from dataclasses import dataclass
from uuid import NAMESPACE_OID, uuid5

from ..protocol import message_v2

from ..protocol.core import Fault, encoded, need, strict_json_loads, uid
from .. import gpu
from . import attempts
from .knowledge import sha

# Only reviewed symptoms and actions cross the model boundary. Never forward raw logs.
QUESTIONS = {
    "missing_operator": "模型初始化算子与框架版本不匹配",
    "memory_failure": "推理过程中显存分配失败",
    "stalled": "模型运行进度停滞",
    "numeric": "实验输出数值异常",
    "handler_failure": "实验处理程序返回失败",
}
KNOWN = {
    "device": "wait_capacity", "capacity": "wait_capacity", "quota": "wait_capacity",
    "duplicate_experiment": "reconcile", "execution_unknown": "reconcile",
    "expired": "review_authorization", "completed": "none",
}
ACTIONS = {"check_versions", "check_memory", "inspect_progress", "compare_outputs",
           "needs_review", "review_code"}
PHASES = {"prepare", "initializing", "warming", "running", "exit"}


@dataclass(frozen=True)
class Incident:
    task: str
    phase: str
    symptom: str
    environment: str
    signature: str
    window: int

    @classmethod
    def from_job(cls, job, phase, symptom, fingerprint, now):
        profile = {"handler": job["task"], "versions": job["versions"]}
        return cls(uid(job["operation_id"]), phase, symptom, attempts.checksum(profile),
                   sha(fingerprint), attempts.number(now, 1) // 300)

    def subject(self, scope, model):
        need(self.phase in PHASES and self.symptom in QUESTIONS, "unknown_incident")
        uid(self.task)
        return attempts.checksum([gpu.label(scope), model, self.phase, self.symptom,
                                  sha(self.environment), sha(self.signature)])

    def identity(self, scope):
        return attempts.checksum([self.subject(scope, "incident"), attempts.number(self.window)])


class Budget:
    """One diagnosis writer per directory. Slots and receipts are append-only."""
    def __init__(self, root, *, limit=256, calls_per_task=2, tokens_per_task=4096):
        self.store = attempts.Store(root)
        self.limit = min(4096, attempts.number(limit, 1))
        self.calls = attempts.number(calls_per_task, 1)
        self.tokens = attempts.number(tokens_per_task, 1)

    def entries(self):
        for i in range(1, self.limit+1):
            row = self.store.get(f"request-{i}")
            if row is None:
                return
            yield row, self.store.get(row["id"])

    def find(self, request, subject=None):
        for row, result in self.entries():
            if row["id"] == request or (result is None and subject and row.get("subject") == subject):
                return result or dict(state="unknown", request_id=row["id"], actionable=False)
        return None

    def reserve(self, task, request, model, tokens, subject):
        rows = list(self.entries())
        used = [(r, result) for r, result in rows if r["task"] == task]
        charged = 0
        for row, result in used:
            usage = (result or {}).get("usage")
            measured = usage["input"] + usage["output"] if usage else 0
            charged += max(row["reserved"], measured)
        need(len(rows) < self.limit and len(used) < self.calls
             and charged + tokens <= self.tokens, "diagnosis_budget")
        need(not any(not result and r.get("subject") == subject for r, result in rows),
             "diagnosis_reconcile")
        need(all(r["id"] != request for r, _ in rows), "diagnosis_reconcile")
        self.store.put(f"request-{len(rows)+1}",
                       dict(id=sha(request), task=uid(task), model=model, reserved=tokens,
                            subject=sha(subject)))

    def report(self, accepted):
        tasks = {uid(op) for op in accepted}
        total = missing = calls = 0
        by_model = {}
        for row, result in self.entries():
            calls += 1
            if not result or not result.get("usage"):
                missing += 1
                continue
            usage = result["usage"]
            model = by_model.setdefault(row["model"], dict(input=0, output=0, cached=0))
            for field in model:
                model[field] += usage[field]
            total += usage["input"] + usage["output"]
        return dict(calls=calls, missing=missing, known_tokens=total, by_model=by_model,
                    accepted=len(tasks), per_accepted=total/len(tasks) if tasks and not missing else None)


class BridgeProvider:
    """One pinned transport callback per model and scope. The host supplies authenticated usage."""
    def __init__(self, model, send):
        need(model in ("dsh", "codex"), "invalid_diagnosis_model")
        self.model, self.send = model, send

    def __call__(self, raw):
        packet = strict_json_loads(raw)
        keys = {"schema", "request_id", "model", "phase", "symptom", "environment", "signature",
                "max_tokens"}
        if self.model == "codex":
            keys.add("prior")
            need(packet.get("prior") in ("needs_review", "review_code"), "unsupported_consultation")
        message_v2.exact(packet, keys, "invalid_diagnosis")
        need(packet["schema"] == "bridge-diagnose/1" and packet["model"] == self.model
             and packet["phase"] in PHASES and packet["symptom"] in QUESTIONS, "invalid_diagnosis")
        sha(packet["environment"])
        sha(packet["signature"])
        request = sha(packet["request_id"])
        operation = str(uuid5(NAMESPACE_OID, "bridge-diagnose/1/" + request))
        contract = message_v2.contract(dict(
            objective="请判断下一项排查动作。\n" + encoded(packet).decode("utf-8"),
            inputs=[], response="structured-outcome/1",
            constraints=["仅分析给定摘要。禁止访问文件、使用工具或执行操作。",
                         "summary 仅填一个动作码，可选 " + ", ".join(sorted(ACTIONS))],
            stopConditions=["信息不足时建议 needs_review。"]))
        answer, usage = self.send(operation, contract, attempts.number(packet["max_tokens"], 1))
        need(type(answer) is bytes and len(answer) <= 2048, "invalid_model_reply")
        row = message_v2.outcome(answer)
        need(row["state"] == "completed" and not row["artifact_candidates"]
             and row["summary"] in ACTIONS, "invalid_model_reply")
        return encoded(dict(request_id=request, action=row["summary"], usage=usage))


class Advisor:
    """A trusted service drains incidents separately. Result objects confer no execution rights."""
    def __init__(self, knowledge, budget, dsh, *, max_tokens=1024):
        self.knowledge = knowledge
        self.budget = budget
        self.dsh = dsh
        self.max_tokens = attempts.number(max_tokens, 1)

    def diagnose(self, incident):
        if incident.symptom in KNOWN:
            return dict(state="known", action=KNOWN[incident.symptom], actionable=False)
        identity = incident.identity(self.knowledge.scope)
        request = attempts.checksum([identity, "dsh"])
        existing = self.budget.find(request, incident.subject(self.knowledge.scope, "dsh"))
        if existing is not None:
            return existing
        row = self.knowledge.search(incident.environment, QUESTIONS[incident.symptom])
        if row["state"] == "review":
            return dict(state="reference", reference=row["reference"], excerpts=row["paragraphs"],
                        actionable=False)
        return self._invoke(incident, request, "dsh", self.dsh)

    def _invoke(self, incident, request, model, provider, prior=None):
        if provider is None:
            return dict(state="pending", actionable=False)
        try:
            self.budget.reserve(incident.task, request, model, self.max_tokens,
                                incident.subject(self.knowledge.scope, model))
        except (Fault, OSError):
            return dict(state="pending", actionable=False)
        packet = dict(schema="bridge-diagnose/1", request_id=request, model=model,
                      phase=incident.phase, symptom=incident.symptom, max_tokens=self.max_tokens,
                      environment=incident.environment, signature=incident.signature)
        if prior:
            packet["prior"] = prior
        try:
            raw = provider(encoded(packet))
            need(type(raw) is bytes and len(raw) <= 2048, "invalid_model_reply")
            row = strict_json_loads(raw)
            need(set(row) == {"request_id", "action", "usage"} and row["request_id"] == request
                 and row["action"] in ACTIONS, "invalid_model_reply")
            usage = row["usage"]
            need(set(usage) == {"input", "output", "cached"}
                 and all(type(v) is int and 0 <= v < 2**63 for v in usage.values())
                 and usage["cached"] <= usage["input"], "invalid_usage")
            state = "suggestion" if usage["input"] + usage["output"] <= self.max_tokens else "over_budget"
            result = dict(state=state, request_id=request, usage=usage, actionable=False)
            if state == "suggestion":
                result["action"] = row["action"]
            self.budget.store.put(request, result)
            return result
        except (Fault, ValueError, KeyError, TypeError, OSError, RuntimeError):
            return dict(state="unknown", request_id=request, actionable=False)


class Consultation:
    """Per-node authorized provider pair. Escalation is explicit and once per incident."""
    def __init__(self, advisor, codex=None, *, allow_escalation=False):
        self.advisor = advisor
        self.codex = codex
        self.allowed = allow_escalation is True

    def review(self, incident):
        result = self.advisor.diagnose(incident)
        if not (self.allowed and self.codex is not None and result["state"] == "suggestion"
                and result["action"] in ("needs_review", "review_code")):
            return result
        identity = incident.identity(self.advisor.knowledge.scope)
        request = attempts.checksum([identity, "codex", result["request_id"]])
        existing = self.advisor.budget.find(request, incident.subject(self.advisor.knowledge.scope, "codex"))
        if existing is not None:
            return existing
        return self.advisor._invoke(incident, request, "codex", self.codex,
                                    prior=result["action"])


class Inbox:
    """A bounded nonblocking handoff. Only a separate host loop calls drain_one."""
    def __init__(self, consultations, limit=64):
        from queue import Queue
        self.consultations = dict(consultations)
        self.pending = Queue(maxsize=min(1024, attempts.number(limit, 1)))
        self.dropped = 0

    def offer(self, target, incident):
        from queue import Full
        if target not in self.consultations or incident.symptom in KNOWN:
            return False
        try:
            self.pending.put_nowait((target, incident))
            return True
        except Full:
            self.dropped += 1
            return False

    def drain_one(self):
        from queue import Empty
        try:
            target, incident = self.pending.get_nowait()
        except Empty:
            return None
        try:
            result = self.consultations[target].review(incident)
            return dict(target=target, task=incident.task, result=result)
        except (Fault, OSError, KeyError, ValueError, TypeError, RuntimeError):
            return dict(target=target, task=incident.task,
                        result=dict(state="pending", actionable=False))
        finally:
            self.pending.task_done()
