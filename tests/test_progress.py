"""Synthetic progress, lost acknowledgements and backoff."""
from unittest.mock import patch

from agent_bridge.protocol.core import Fault
from agent_bridge.scheduler import attempts as at, progress
from test_attempts import MemoryStore
from test_gpu import NOW
from test_runtime import NodeFixture


class TraceTests(NodeFixture):
    def test_health_and_evidence_bound(self):
        root = self.root / "traces"
        root.mkdir(mode=0o700)
        evidence = self.node.evidence = progress.Evidence(root, 65536, 2)
        self.node.prepare(self.task)
        group = self.node.choose(self.task, self.snapshot())
        ticket = self.ticket()
        def run(seed, devices, trace):
            uuid = group[0]
            trace.worker(uuid, 23, self.now*1_000_000)
            trace(uuid, "cuda_ready")
            trace(uuid, "allocated")
            self.now += 1
            trace.observe(uuid, False)
            self.now += 1
            for _ in range(2500):
                trace.observe(uuid, True)
            trace(uuid, "warming")
            self.assertEqual(len(trace.recent), 32)
            self.assertEqual(trace.order(uuid), "allocated_before_observed_transition")
            trace(uuid, "running")
            return (0,)
        self.worker.side_effect = run
        row = self.node.launch(self.task, ticket, group, connected=True)
        self.assertEqual(row["state"], "completed")
        record = evidence.read(1)
        self.assertEqual(record["state"], "recorded")
        detail = next(iter(record["records"].values()))
        self.assertEqual(detail["count"], 2500)
        self.assertEqual(detail["worker"][0], 23)
        self.assertLess(detail["seen"][2], detail["last_seen"][2])
        self.assertIn("released", detail)
        self.assertNotIn(group[0], str(record))
        with self.assertRaisesRegex(Fault, "trace_capacity"):
            evidence.begin(ticket, group, self.node.wall, self.node.monotonic)
        self.assertEqual(len(list(root.iterdir())), 2)

    def test_daily_limit_counts_crashes_and_recovers_next_day(self):
        root = self.root / "west"
        def reopen():
            return progress.Evidence(root, 131072, 4, daily_bytes=65536)
        evidence = reopen()
        trace = evidence.begin(self.ticket(), ("demo",), self.node.wall, self.node.monotonic)
        self.assertFalse(reopen().available(self.node.wall))
        self.now -= 86400
        self.assertFalse(evidence.available(self.node.wall))
        self.now += 172800
        self.assertTrue(reopen().available(self.node.wall))
        trace.finish()
        self.assertEqual(reopen().read(1)["state"], "recorded")

    def test_orphan_end_is_not_free_capacity(self):
        root = self.root / "west"
        with (root / "000001.end").open("xb") as stream:
            stream.write(b"{}")
        with self.assertRaisesRegex(Fault, "trace_directory"):
            progress.Evidence(root, 65536, 2)

    def test_largest_group_fits_its_reserved_exit(self):
        group = tuple(f"demo-{i}" for i in range(32))
        evidence = progress.Evidence(self.root / "west", 65536, 2)
        trace = evidence.begin(self.ticket(), group, self.node.wall, self.node.monotonic)
        for uuid in group:
            trace.worker(uuid, 1234, self.now*1_000_000)
            trace.observe(uuid, False)
            trace.observe(uuid, True)
        for step in progress.STEPS:
            trace.all(step)
        trace.finish()
        self.assertEqual(len(evidence.read(1)["records"]), 32)

    def test_overlap_and_gap_are_unknown(self):
        ticket = self.ticket()
        for gap in (None, False):
            trace = progress.Trace(ticket, ("demo",), lambda: NOW, lambda: self.now)
            trace.observe("demo", False)
            self.now += 1
            trace.observe("demo", gap)
            trace("demo", "allocated")
            self.now += 1
            trace.observe("demo", True)
            self.assertEqual(trace.order("demo"), "unknown")

    def test_lost_worker_exit_never_opens_a_retry(self):
        self.node.evidence = progress.Evidence(self.root / "west", 65536, 2)
        self.node.prepare(self.task)
        ticket = self.ticket()
        self.worker.side_effect = OSError("interrupted")
        with self.assertRaises(OSError):
            self.node.launch(self.task, ticket, (self.cards[0]["uuid"],), connected=True)
        self.assertEqual(self.node.evidence.read(1)["state"], "incomplete")
        status = self.book.status(self.task, self.node.handlers[self.op].registration)
        self.assertFalse(progress.eligible_again(status, NOW+1000))

    @patch.object(at, "Store", MemoryStore)
    def test_hundred_losses_restart_and_backoff(self):
        self.task["authorization"]["expires_at"] += 10000
        policy = at.Registration(at.checksum(self.task), attempts=101)
        durable, gate = {}, at.Gate({}, "east")
        for i in range(100):
            authority = at.Authority(durable)
            ticket = authority.grant(self.task, policy, "east", now=self.now,
                                     until=self.now+5, expected_generation=i)
            gate.accept(self.task, policy, ticket, authority)
            gate.refuse(self.task, policy, ticket, "device")
            authority.acknowledge(self.task, policy, ticket, gate, now=self.now)
            state = at.Authority(durable).status(self.task, policy)
            self.assertFalse(progress.eligible_again(state, self.now))
            self.now += 60
            self.assertTrue(progress.eligible_again(state, self.now))
            self.assertEqual(state["ticket"]["job_id"], self.op)
            self.assertEqual(state["generation"], i+1)
