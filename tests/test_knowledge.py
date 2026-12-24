"""Only generated shared-reader responses. Never opens a real knowledge store."""
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from agent_bridge.protocol.core import Fault, encoded, strict_json_loads
from agent_bridge.scheduler.knowledge import Knowledge, Outbox
from support import fixture


class ReaderFixture(TestCase):
    def setUp(self):
        path = fixture() / "outbox"
        path.mkdir(mode=0o700)
        self.events = Outbox(path)
        self.reply = dict(state="review", reference_only=True, publication="proposed",
                          source="operation-recovery", revision="a"*64, paragraphs=["query original"])
        self.reader = Mock(side_effect=lambda raw: encoded(self.reply))
        self.environment = "b"*64
        self.allowed = True
        self.mapping = {("operation-recovery", "a"*64): (str(uuid4()), "c"*64)}
        self.kb = Knowledge("team1", self.reader, lambda *args: self.allowed,
                            self.mapping, self.events)


class ReaderTests(ReaderFixture):
    def test_query_has_no_policy_or_job_information(self):
        row = self.kb.search(self.environment, "query original", ["timeout"])
        query = strict_json_loads(self.reader.call_args.args[0])
        self.assertEqual(query, dict(q="query original", hints=["timeout"], must=[]))
        self.assertTrue(row["reference_only"])
        self.assertEqual(row["paragraphs"], ["query original"])
        self.assertEqual(self.kb.read(row["reference"], self.environment, "query original"), row)
        self.reply["revision"] = "d"*64
        self.assertEqual(self.kb.read(row["reference"], self.environment, "query original")["state"],
                         "review_required")

    def test_invalid_inputs_and_reader_fault(self):
        for q in ("file/path", "127.0.0.1", "x"*241, "private@host", "a"*64):
            with self.assertRaises(Fault):
                self.kb.search(self.environment, q)
        self.reader.assert_not_called()
        for failure in (OSError(), b"{}", b"x"*2049, b'{"state":"review","state":"failed"}'):
            self.reader.side_effect = [failure]
            self.assertEqual(self.kb.search(self.environment, "demo")["state"], "unavailable")

    def test_unexpected_reference_data_is_not_forwarded(self):
        ref = self.kb.search(self.environment, "demo")["reference"]
        extended = dict(ref, extra="unapproved")
        self.assertFalse(self.kb.check(extended, self.environment))
        with self.assertRaisesRegex(Fault, "review_required"):
            self.kb.feedback(str(uuid4()), "0"*64, extended, self.environment, "succeeded", synthetic=True)
        self.assertEqual(list(self.events.rows()), [])

    def test_unmapped_is_not_an_adoption(self):
        ref = self.kb.search(self.environment, "demo")["reference"]
        self.kb.mapping.clear()
        result = self.kb.feedback(str(uuid4()), "1"*64, ref, self.environment, "succeeded", synthetic=True)
        self.assertEqual(result["state"], "unmapped")
        self.assertFalse(list(self.events.rows()))

    def test_three_independent_tasks_then_counterexample(self):
        ref = self.kb.search(self.environment, "demo")["reference"]
        tasks = [str(uuid4()) for _ in range(3)]
        for task in tasks + [tasks[0]]*10:
            row = self.kb.feedback(task, "0"*64, ref, self.environment, "succeeded", synthetic=True)
            self.assertFalse(row["published"])
        self.assertEqual(len(list(self.events.rows())), 3)
        self.assertTrue(self.kb.suggest_rule(ref, self.environment, synthetic=True)["suggest_review"])
        self.assertFalse(self.kb.suggest_rule(ref, self.environment, synthetic=False)["suggest_review"])
        self.kb.report_failure(tasks[1], "1"*64, ref, self.environment, synthetic=True)
        summary = self.kb.suggest_rule(ref, self.environment, synthetic=True)
        self.assertFalse(summary["suggest_review"] or summary["actionable"])
        self.assertEqual(summary["independent"], 2)
        self.allowed = False
        self.assertEqual(self.kb.search(self.environment, "demo")["state"], "review_required")
        with self.assertRaises(Fault):
            self.kb.suggest_rule(ref, self.environment, synthetic=True)

    def test_proposals_stay_local_and_bounded(self):
        self.events.limit = 1
        fields = dict(phase="prepare", symptom="missing_op", environment=self.environment,
                      solution="verify_versions", counterexample="new_release")
        task = str(uuid4())
        first = self.kb.propose(task, "1"*64, **fields)
        self.assertEqual(first, self.kb.propose(task, "1"*64, **fields))
        with self.assertRaisesRegex(Fault, "outbox_full"):
            self.kb.propose(task, "2"*64, **fields)
        self.assertEqual(first["state"], "pending_review")
