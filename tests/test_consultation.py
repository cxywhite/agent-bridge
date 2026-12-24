"""Full dispatch -> queued diagnostic -> one bounded escalation."""
from unittest.mock import Mock

from agent_bridge.protocol.core import strict_json_loads
from agent_bridge.scheduler import advisor
from agent_bridge.scheduler.knowledge import Knowledge
from test_advisor import DiagnosticFixture, answer
from test_runtime import NodeFixture
from test_planning import queue
from agent_bridge.scheduler import coordinator, domain
from agent_bridge.protocol.core import encoded


class ExpertTests(DiagnosticFixture):
    def test_opt_in_and_per_scope_escalation(self):
        self.dsh.side_effect = lambda raw: answer(raw, "review_code")
        expert = Mock(side_effect=answer)
        consult = advisor.Consultation(self.advisor, expert)
        self.assertEqual(consult.review(self.incident)["action"], "review_code")
        expert.assert_not_called()
        for _ in range(3):
            consult = advisor.Consultation(self.advisor, expert, allow_escalation=True)
            row = consult.review(self.incident)
            self.assertEqual(row["action"], "check_versions")
            self.assertFalse(row["actionable"])
        expert.assert_called_once()
        self.dsh.assert_called_once()
        packet = strict_json_loads(expert.call_args.args[0])
        self.assertEqual(packet["prior"], "review_code")
        self.assertNotIn(self.incident.task, str(packet))
        self.assertEqual(self.budget.report([self.incident.task])["per_accepted"], 240)

    def test_unknown_dsh_does_not_escalate(self):
        self.dsh.side_effect = TimeoutError()
        expert = Mock()
        inbox = advisor.Inbox({"west": advisor.Consultation(self.advisor, expert, allow_escalation=True)}, 1)
        self.assertTrue(inbox.offer("west", self.incident))
        self.assertFalse(inbox.offer("west", self.incident))
        self.assertFalse(inbox.offer("other", self.incident))
        self.assertEqual(inbox.dropped, 1)
        self.assertEqual(inbox.drain_one()["result"]["state"], "unknown")
        self.assertIsNone(inbox.drain_one())
        expert.assert_not_called()


class IntegrationTests(NodeFixture):
    def test_diagnosis_off_the_worker_path(self):
        budget = self.root / "budget"
        budget.mkdir(mode=0o700)
        reader = Mock(return_value=encoded(dict(state="no_candidate", reference_only=True)))
        model = Mock(side_effect=answer)
        kb = Knowledge("demo", reader, lambda *args: True)
        service = advisor.Advisor(kb, advisor.Budget(budget), model)
        inbox = advisor.Inbox({"east": advisor.Consultation(service)})
        folder = self.root / "queue"
        folder.mkdir(mode=0o700)
        q = coordinator.Queue(folder, ["east", "west"])
        q.add(queue(self.task), 1, False, self.now)
        policy = self.node.handlers[self.op].registration
        sched = domain.Domain(q, self.book, {"east": self.node}, {self.op: policy},
                              clock=lambda: self.now, inbox=inbox)
        self.worker.return_value = (1,)
        sched.prepare()
        self.assertEqual(sched.run_once(["east"])["state"], "failed")
        reader.assert_not_called()
        self.assertFalse(self.held)
        self.assertEqual(inbox.drain_one()["result"]["action"], "check_versions")
        model.assert_called_once()
        self.assertEqual(sched.run_once(["east"])["state"], "waiting")
        self.worker.assert_called_once()
