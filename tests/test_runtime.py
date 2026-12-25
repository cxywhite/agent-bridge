"""Node handlers own CPU resources. Hardware and time are synthetic."""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from agent_bridge.protocol.core import Fault
from agent_bridge.scheduler import attempts as at
from agent_bridge.scheduler.runtime import Handler, LocalNode, ReadyCache
from support import fixture
from test_gpu import NOW
from test_planning import job
from test_scheduler import device


class NodeFixture(TestCase):
    def setUp(self):
        root = fixture()
        for name in ("domain", "east", "west"):
            (root / name).mkdir(mode=0o700)
        self.root = root
        self.book = at.Authority(root / "domain")
        self.task = job()
        self.now = NOW
        self.approved = True
        self.held, self.loaded = set(), []
        self.cards = [dict(device(), minor=i, index=i) for i in range(2)]
        self.worker = Mock(return_value=(0,))
        self.capacity = Mock(return_value=True)
        self.node = self.build("east")
        self.register(self.node, self.task)
        self.op = self.task["operation_id"]

    def build(self, target):
        gate = at.Gate(self.root / target, target)
        cache = ReadyCache(2, 4096, 30, lambda: self.now)
        self.addCleanup(cache.close)
        return LocalNode(gate, {}, cache, self.cards, None, self.snapshot, self.capacity,
                         node_id={"east": "a", "west": "b"}[target],
                         wall=lambda: self.now, monotonic=lambda: self.now, reserve=self.reserve)

    def register(self, node, task, cards=1, **options):
        policy = at.Registration(at.checksum(task), cards, **options)
        node.handlers[task["operation_id"]] = Handler(
            policy, lambda j: self.approved, self.prepare, self.worker)

    @contextmanager
    def prepare(self, task):
        self.loaded.append(task["operation_id"])
        try:
            yield task["params"]["seed"]
        finally:
            self.loaded.remove(task["operation_id"])

    def snapshot(self):
        return dict(devices=deepcopy(self.cards), sampled_monotonic=self.now)

    def reserve(self, request, registry, locks, **kw):
        uuid = request["gpu"]
        if uuid in self.held:
            return None, {}
        self.held.add(uuid)
        card = next(c for c in self.cards if c["uuid"] == uuid)
        return MockLock(deepcopy(card), self.held), {}

    def ticket(self):
        policy = self.node.handlers[self.op].registration
        ticket = self.book.grant(self.task, policy, "east", now=self.now, until=self.now+10,
                                 expected_generation=0)
        self.node.gate.accept(self.task, policy, ticket, self.book)
        return ticket


class MockLock:
    def __init__(self, card, held):
        self.device, self.held = card, held

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.held.remove(self.device["uuid"])


class RuntimeTests(NodeFixture):
    def test_ready_cache_reuse_revalidates_and_never_renews(self):
        check = Mock(side_effect=[True, False])
        self.node.handlers[self.op] = replace(self.node.handlers[self.op], recheck=check)
        self.assertTrue(self.node.prepare(self.task))
        self.now += 29
        self.assertTrue(self.node.prepare(self.task))
        cache = self.node.cache
        self.assertEqual((cache.loads, cache.hits), (1,1))
        self.now += 1
        self.assertFalse(self.node.ready(self.task))
        self.assertTrue(self.node.prepare(self.task))
        with self.assertRaisesRegex(Fault, "preparation_changed"):
            self.node.prepare(self.task)
        self.assertFalse(self.loaded or cache.items)

    def test_wait_busy_to_idle_reuses_one_image_without_locks(self):
        from agent_bridge.scheduler.trial_node import await_group
        ticket = self.ticket()
        self.assertTrue(self.node.prepare(self.task))
        busy = self.snapshot()
        for card in busy["devices"]:
            card["process_count"] = 1
        self.node.source = Mock(side_effect=[busy, self.snapshot(), busy, self.snapshot(), self.snapshot()])
        def sleep(delay):
            self.assertFalse(self.held)
            self.now += delay
        group, _ = await_group(self.node,self.task,ticket,1,3,self.now+5,clock=lambda:self.now,sleep=sleep)
        self.assertEqual((len(group),self.node.cache.loads), (1,1))
        self.assertFalse(self.held)
        self.capacity.return_value = False
        self.assertEqual(await_group(self.node,self.task,ticket,1,1,self.now+5,clock=lambda:self.now),
                         ((), "capacity"))
        self.assertFalse(self.loaded)
        self.worker.assert_not_called()

    def test_wait_ends_without_acquiring_devices(self):
        from agent_bridge.scheduler.trial_node import await_group
        self.node.prepare(self.task)
        for card in self.cards:
            card["process_count"] = 1
        def sleep(delay):
            self.now += delay
        outcome = await_group(self.node,self.task,self.ticket(),1,1,self.now+5,clock=lambda:self.now,sleep=sleep)
        self.assertEqual(outcome, ((), "device"))
        self.assertFalse(self.held)
        self.worker.assert_not_called()

    def test_cached_input_drift_before_consumption(self):
        check = Mock(side_effect=Fault("model_shard_changed"))
        self.node.handlers[self.op] = replace(self.node.handlers[self.op], recheck=check)
        self.assertTrue(self.node.prepare(self.task))
        group = self.node.choose(self.task,self.snapshot())
        result = self.node.launch(self.task,self.ticket(),group,connected=True)
        self.assertEqual((result["state"],result["reason"]),("not_started","expired"))
        self.assertFalse(self.loaded or self.held)
        self.worker.assert_not_called()
        check.assert_called_once()

    def test_preparation_reuse_and_budget(self):
        other = job(2)
        self.register(self.node, other)
        for _ in range(3):
            self.assertTrue(self.node.prepare(self.task))
        self.assertEqual(self.loaded, [self.op])
        self.assertFalse(self.node.prepare(other))
        self.now += 30
        self.assertTrue(self.node.prepare(other))
        self.assertEqual(self.loaded, [other["operation_id"]])
        self.assertFalse(self.node.ready(self.task))
        self.worker.assert_not_called()

    def test_stable_card_preferred_without_forced_delay(self):
        self.node.prepare(self.task)
        self.cards[0]["process_count"] = 1
        self.node.choose(self.task, self.snapshot())
        self.cards[0]["process_count"] = 0
        self.assertEqual(self.node.choose(self.task, self.snapshot()), (self.cards[1]["uuid"],))
        self.cards[1]["process_count"] = 1
        self.assertEqual(self.node.choose(self.task, self.snapshot()), (self.cards[0]["uuid"],))
        self.assertFalse(self.node.choose(self.task, dict(self.snapshot(), sampled_monotonic=NOW-6)))

    def test_worker_has_lock_and_replay_does_not_start(self):
        self.node.prepare(self.task)
        group = self.node.choose(self.task, self.snapshot())
        def run(seed, devices, progress):
            self.assertEqual(self.held, set(group))
            self.assertEqual(seed, 1)
            return (0,)
        self.worker.side_effect = run
        ticket = self.ticket()
        outcome = self.node.launch(self.task, ticket, group, connected=True)
        self.assertEqual(outcome["state"], "completed")
        self.assertFalse(self.held or self.loaded)
        self.node.prepare(self.task)
        with self.assertRaises(Fault):
            self.node.launch(self.task, ticket, group, connected=True)
        self.worker.assert_called_once()
        self.assertFalse(self.held)

    def test_approval_and_host_rechecked(self):
        self.node.prepare(self.task)
        group = self.node.choose(self.task, self.snapshot())
        self.capacity.side_effect = [True, False]
        outcome = self.node.launch(self.task, self.ticket(), group, connected=True)
        self.assertEqual(outcome["reason"], "capacity")
        self.worker.assert_not_called()
        self.assertFalse(self.held)
        self.approved = False
        self.assertFalse(self.node.ready(self.task))
        self.assertFalse(self.loaded)

    def test_clock_uncertainty_and_incomplete_sample(self):
        self.node.prepare(self.task)
        with self.assertRaisesRegex(Fault, "invalid_device_sample"):
            self.node.choose(self.task, dict(self.snapshot(), errors=[{"index": 2}]))
        ticket = self.ticket()
        self.node.clock_bounds = lambda: (-1, 29)
        result = self.node.launch(self.task, ticket, (self.cards[0]["uuid"],), connected=True)
        self.assertEqual(result["reason"], "expired")
        self.node.clock_bounds = lambda: None
        self.assertFalse(self.node.prepare(self.task))
        self.worker.assert_not_called()

    def test_busy_allowed_device_cannot_substitute_an_idle_neighbor(self):
        a, b = (c["uuid"] for c in self.cards)
        scopes = {a}
        self.node.handlers[self.op] = replace(self.node.handlers[self.op],
                                              permitted=lambda job: frozenset(scopes))
        self.assertTrue(self.node.prepare(self.task))
        self.cards[0]["process_count"] = 1
        self.assertEqual(self.node.choose(self.task, self.snapshot()), ())
        self.assertEqual(self.node.possible(self.task, self.snapshot()), {a})
        self.cards[0]["process_count"] = 0
        self.assertEqual(self.node.choose(self.task, self.snapshot()), (a,))
        scopes.clear()
        scopes.add(b)
        self.node.reserve = Mock(side_effect=AssertionError("must not take this lock"))
        result = self.node.launch(self.task, self.ticket(), (a,), connected=True)
        self.assertEqual(result["state"], "not_started")
        self.worker.assert_not_called()

    def test_scope_revoked_during_lock_and_incomplete_group(self):
        a, b = (c["uuid"] for c in self.cards)
        self.register(self.node, self.task, cards=2)
        scopes = {a}
        self.node.handlers[self.op] = replace(self.node.handlers[self.op],
                                              permitted=lambda job: frozenset(scopes))
        self.assertFalse(self.node.prepare(self.task))
        scopes.add(b)
        self.assertTrue(self.node.prepare(self.task))
        def reserve(*args, **kwargs):
            lock = self.reserve(*args, **kwargs)
            if len(self.held) == 2:
                scopes.discard(a)
            return lock
        self.node.reserve = reserve
        result = self.node.launch(self.task, self.ticket(), (a, b), connected=True)
        self.assertEqual(result["state"], "not_started")
        self.assertFalse(self.held)
        self.worker.assert_not_called()

    def test_unregistered_device_is_not_a_valid_scope(self):
        for scope in (["anything"], frozenset({"unknown"}), True):
            self.node.handlers[self.op] = replace(self.node.handlers[self.op],
                                                  permitted=lambda job: scope)
            with self.assertRaisesRegex(Fault, "invalid_device_scope"):
                self.node.prepare(self.task)

    def test_environment_change_cannot_reuse(self):
        self.node.prepare(self.task)
        with self.assertRaises(Fault):
            self.node.ready(dict(self.task, versions=dict(self.task["versions"], model="m2")))
        self.worker.assert_not_called()
