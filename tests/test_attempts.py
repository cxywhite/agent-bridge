"""Only isolated ledgers and synthetic devices. No live agent or GPU."""
from copy import deepcopy
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from agent_bridge.protocol.core import Fault
from agent_bridge.scheduler import attempts as at
from support import fixture
from test_gpu import NOW
from test_planning import job


class MemoryStore:
    def __init__(self, root):
        self.rows = root

    def put(self, key, value):
        if key in self.rows:
            raise Fault("attempt_commit_reconcile")
        self.rows[key] = deepcopy(value)

    def get(self, key):
        return deepcopy(self.rows.get(key))


class Attempts(TestCase):
    def setUp(self):
        self.root = fixture()
        for name in ("central", "east", "west"):
            (self.root / name).mkdir(mode=0o700)
        self.authority = at.Authority(self.root / "central")
        self.east = at.Gate(self.root / "east", "east")
        self.job = job()
        self.policy = at.Registration(at.checksum(self.job), attempts=2)

    def grant(self, target="east", generation=0):
        ticket = self.authority.grant(self.job, self.policy, target, now=NOW+generation, until=NOW+10,
                                      expected_generation=generation)
        if not isinstance(self.authority.store, MemoryStore) and target == "east":
            self.east.accept(self.job, self.policy, ticket, self.authority)
        return ticket

    def test_no_reassignment_after_lost_reply_or_expiry(self):
        ticket = self.grant()
        self.authority = at.Authority(self.root / "central")
        self.assertEqual(self.authority.status(self.job, self.policy)["ticket"], ticket)
        with self.assertRaises(Fault):
            self.grant("west")
        with self.assertRaises(Fault):
            self.east.consume(self.job, self.policy, ticket, NOW+10, connected=True)
        self.east.refuse(self.job, self.policy, ticket, "expired")
        with self.assertRaises(Fault):
            self.grant("west", 1)
        self.authority.acknowledge(self.job, self.policy, ticket, self.east, now=NOW)
        second = self.grant("west", 1)
        self.assertNotEqual(second["attempt_id"], ticket["attempt_id"])
        with self.assertRaises(Fault):
            self.east.consume(self.job, self.policy, ticket, NOW, connected=True)

    def test_start_and_release_are_mutually_exclusive(self):
        ticket = self.grant()
        self.east.consume(self.job, self.policy, ticket, NOW, connected=True)
        restarted = at.Gate(self.root / "east", "east")
        with self.assertRaises(Fault):
            restarted.refuse(self.job, self.policy, ticket, "released")
        with self.assertRaisesRegex(Fault, "unknown"):
            self.authority.acknowledge(self.job, self.policy, ticket, restarted)
        restarted.exited(self.job, self.policy, ticket, False)
        for _ in range(2):
            state = self.authority.acknowledge(self.job, self.policy, ticket, restarted)
            self.assertEqual(state["state"], "failed")
        with self.assertRaises(Fault):
            self.grant("west", 1)

    def test_concurrent_gate_writers_only_one_commit(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        ticket = self.grant()
        start = Barrier(2, timeout=5)

        def compete(consume):
            gate = at.Gate(self.root / "east", "east")
            start.wait()
            try:
                if consume:
                    gate.consume(self.job, self.policy, ticket, NOW, connected=True)
                else:
                    gate.refuse(self.job, self.policy, ticket, "released")
                return True
            except Fault as exc:
                self.assertEqual(str(exc), "attempt_commit_reconcile")
                return False

        with ThreadPoolExecutor(max_workers=2) as workers:
            winners = list(workers.map(compete, (True, False)))
        self.assertEqual(sum(winners), 1)
        row = self.east.store.get(at.key(ticket, "gate"))
        self.assertEqual(row["state"], "consumed" if winners[0] else "not_started")

    def test_offline_and_binding(self):
        self.policy = replace(self.policy, fixed="east", offline=True)
        with self.assertRaises(Fault):
            self.grant("west")
        ticket = self.grant()
        for change in ({"generation": 0}, {"generation": 2}, {"target": "west"},
                       {"until": NOW+100}, {"until": NOW+12}):
            with self.assertRaises(Fault):
                self.east.consume(self.job, self.policy, dict(ticket, **change), NOW, connected=False)
        self.east.consume(self.job, self.policy, ticket, NOW, connected=False)
        altered = dict(self.job, params=dict(seed=22))
        with self.assertRaises(Fault):
            self.authority.status(altered, at.Registration(at.checksum(altered)))
        with self.assertRaises(Fault):
            self.authority.status(self.job, replace(self.policy, attempts=3))

    def test_partial_record_blocks_issue(self):
        self.grant()
        path = self.root / "central" / (at.checksum([at.planning.experiment(self.job), 1, "ack"]) + ".json")
        with path.open("xb") as stream:
            stream.write(b"{")
        with self.assertRaisesRegex(Fault, "reconcile"):
            self.grant("west", 1)

    @patch.object(at, "Store", MemoryStore)
    def test_thousand_competing_targets_and_crash_boundaries(self):
        starts = 0
        for i in range(1000):
            durable, node_log = {}, {}
            first, other = ("east", "west") if i % 2 else ("west", "east")
            self.authority = at.Authority(durable)
            node = at.Gate(node_log, first)
            ticket = self.grant(first)
            node.accept(self.job, self.policy, ticket, self.authority)
            self.authority = at.Authority(durable)
            with self.assertRaises(Fault):
                self.grant(other)
            with self.assertRaises(Fault):
                node.consume(self.job, self.policy, ticket, NOW, connected=False)
            if i % 3 == 0:
                node.refuse(self.job, self.policy, ticket, "released")
                self.authority.acknowledge(self.job, self.policy, ticket, node, now=NOW)
                with self.assertRaises(Fault):
                    node.consume(self.job, self.policy, ticket, NOW, connected=True)
                ticket = self.grant(other, 1)
                node_log = {}
                node = at.Gate(node_log, other)
                node.accept(self.job, self.policy, ticket, self.authority)
            node.consume(self.job, self.policy, ticket, NOW+1, connected=True)
            starts += 1
            with self.assertRaises(Fault):
                at.Gate(node_log, node.target).consume(self.job, self.policy, ticket, NOW+1, connected=True)
            node.exited(self.job, self.policy, ticket, True)
            result = self.authority.acknowledge(self.job, self.policy, ticket, node)
            self.assertEqual(result["state"], "completed")
        self.assertEqual(starts, 1000)
