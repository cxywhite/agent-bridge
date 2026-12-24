"""Only injected local providers. No credentials, subprocess or live knowledge."""
from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

from agent_bridge.protocol.core import encoded, strict_json_loads
from agent_bridge.scheduler.advisor import Advisor, BridgeProvider, Budget, Incident
from test_knowledge import ReaderFixture
from test_gpu import NOW
from test_planning import job


def answer(raw, action="check_versions"):
    packet = strict_json_loads(raw)
    return encoded(dict(request_id=packet["request_id"], action=action,
                        usage=dict(input=100, output=20, cached=75)))


class DiagnosticFixture(ReaderFixture):
    def setUp(self):
        super().setUp()
        self.path = fixture_budget = self.events.root.parent / "budget"
        fixture_budget.mkdir(mode=0o700)
        self.budget = Budget(self.path)
        self.dsh = Mock(side_effect=answer)
        self.advisor = Advisor(self.kb, self.budget, self.dsh)
        self.incident = Incident.from_job(job(), "prepare", "missing_operator", "e"*64, NOW)
        self.reply["state"] = "no_candidate"


class DiagnosisTests(DiagnosticFixture):
    def test_normal_and_known_failure_never_query(self):
        for symptom, n in (("completed", 1000), ("device", 100), ("execution_unknown", 1)):
            for _ in range(n):
                result = self.advisor.diagnose(replace(self.incident, symptom=symptom))
                self.assertEqual(result["state"], "known")
        self.reader.assert_not_called()
        self.dsh.assert_not_called()

    def test_hundred_reports_one_charge_after_restart(self):
        for _ in range(100):
            row = Advisor(self.kb, Budget(self.path), self.dsh).diagnose(
                replace(self.incident, task=str(uuid4())))
            self.assertEqual(row["action"], "check_versions")
            self.assertFalse(row["actionable"])
        self.assertNotIn(self.incident.task, str(self.dsh.call_args))
        self.dsh.assert_called_once()
        self.reader.assert_called_once()
        summary = self.budget.report([self.incident.task]*3)
        self.assertEqual(summary["per_accepted"], 120)

    def test_different_authorization_or_environment_never_merges(self):
        self.advisor.diagnose(self.incident)
        self.kb.scope = "team2"
        self.advisor.diagnose(replace(self.incident, task=str(uuid4())))
        self.advisor.diagnose(replace(self.incident, task=str(uuid4()), environment="f"*64))
        self.assertEqual(self.dsh.call_count, 3)

    def test_different_versions_and_call_budget(self):
        for i in range(3):
            row = self.advisor.diagnose(replace(self.incident, signature=str(i)*64))
        self.assertEqual(row["state"], "pending")
        self.assertEqual(self.dsh.call_count, 2)

    def test_overspend_reduces_remaining_budget(self):
        self.advisor.max_tokens = 100
        self.budget.tokens = 200
        result = self.advisor.diagnose(self.incident)
        self.assertEqual(result["state"], "over_budget")
        self.assertNotIn("action", result)
        row = self.advisor.diagnose(replace(self.incident, signature="c"*64))
        self.assertEqual(row["state"], "pending")
        self.dsh.assert_called_once()
        self.assertEqual(self.budget.report([self.incident.task])["known_tokens"], 120)

    def test_structured_transport_excludes_task_and_unknown_usage_stays_unknown(self):
        from agent_bridge.protocol import message_v2
        from agent_bridge.protocol.core import uid
        answer = encoded(dict(state="completed", summary="check_versions", artifactPaths=[]))
        send = Mock(return_value=(answer, dict(input=80, output=10, cached=0)))
        self.advisor.dsh = BridgeProvider("dsh", send)
        row = self.advisor.diagnose(self.incident)
        self.assertEqual(row["state"], "suggestion")
        operation, contract, tokens = send.call_args.args
        self.assertEqual(uid(operation), operation)
        self.assertEqual(tokens, self.advisor.max_tokens)
        self.assertEqual(message_v2.contract(contract)["inputs"], [])
        self.assertIn(self.incident.environment, contract["objective"])
        self.assertNotIn(self.incident.task, str(contract))
        send.return_value = (answer, None)
        failure = self.advisor.diagnose(replace(self.incident, signature="c"*64))
        self.assertEqual(failure["state"], "unknown")
        self.assertIsNone(self.budget.report([self.incident.task])["per_accepted"])

    def test_ambiguous_request_never_replayed(self):
        self.dsh.side_effect = TimeoutError()
        for _ in range(2):
            self.assertEqual(self.advisor.diagnose(self.incident)["state"], "unknown")
        later = replace(self.incident, window=self.incident.window+1)
        self.assertEqual(self.advisor.diagnose(later)["state"], "unknown")
        self.dsh.assert_called_once()
        self.assertIsNone(self.budget.report([self.incident.task])["per_accepted"])

    def test_reference_only_or_no_action(self):
        self.reply.update(state="review", paragraphs=["run command"])
        row = self.advisor.diagnose(self.incident)
        self.assertEqual(row["state"], "reference")
        self.assertNotIn("action", row)
        self.dsh.assert_not_called()
        self.allowed = False
        self.dsh.side_effect = lambda raw: answer(raw, "restart")
        row = self.advisor.diagnose(self.incident)
        self.assertEqual(row["state"], "unknown")
        self.assertNotIn("action", row)
