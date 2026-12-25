"""No live devices. Real queue replay and per-node ledgers in fresh private fixtures."""
from copy import deepcopy
from unittest.mock import Mock, patch

from agent_bridge.protocol.core import Fault
from agent_bridge.scheduler import coordinator, domain
from test_runtime import NodeFixture
from test_planning import job, queue


class DomainTests(NodeFixture):
    def test_queue_event_pressure_and_idle_expiry(self):
        service = self.service()
        self.assertEqual(list(service.serve([("queued", ())])), [dict(state="waiting")])
        self.assertEqual(len(self.loaded), 2)
        self.assertFalse(self.held)
        self.capacity.return_value = False
        list(service.serve([("tick", ())]))
        self.assertFalse(self.loaded)
        self.capacity.return_value = True
        service.prepare()
        self.now += 30
        list(service.serve([("tick", ())]))
        self.assertFalse(self.loaded)
        self.worker.assert_not_called()

    def test_recent_costs_are_versioned_bounded_and_secondary(self):
        service = self.service()
        service.prepare()
        cache = self.node.cache
        for i in range(36):
            cache._record(dict(self.task, task=str(i)), self.now-1, self.now)
        cache._record(self.task, self.now-2, self.now)
        cache._record(self.task, self.now-4, self.now)
        self.assertEqual(len(cache.profiles), 32)
        self.assertEqual(cache.estimate(self.task), 3000)
        self.assertIsNone(cache.estimate(dict(self.task, versions={})))
        self.west.cache._record(self.task, self.now-1, self.now)
        self.assertEqual(service.run_once(["east","west"])["target"], "west")
        self.now += 300
        self.assertIsNone(cache.estimate(self.task))

    def setUp(self):
        super().setUp()
        root = self.root / "queue"
        root.mkdir(mode=0o700)
        self.queue = coordinator.Queue(root, ["east", "west"])

    def service(self, cards=1, *, sources=("east", "west"), **options):
        self.queue.add(queue(self.task), 2, False, self.now-600, gpu_count=cards)
        self.register(self.node, self.task, cards, **options)
        self.west = self.build("west")
        other = [dict(c, uuid=c["uuid"][:-1] + ("1" if c["uuid"][-1] != "1" else "2"))
                 for c in self.cards]
        self.west.devices = {c["uuid"]: c for c in other}
        self.west.source = lambda: dict(devices=deepcopy(other), sampled_monotonic=self.now)
        from test_runtime import MockLock
        self.west.reserve = lambda req, reg, root, **kw: (MockLock(reg[0], {reg[0]["uuid"]}), {})
        self.register(self.west, self.task, cards, **options)
        return domain.Domain(self.queue, self.book, {"east": self.node, "west": self.west},
                             {self.op: self.node.handlers[self.op].registration}, clock=lambda: self.now,
                             preparation_sources=dict(zip(("east", "west"), sources)))

    def test_shared_source_prefers_ready_peer_and_reuses_only_one_copy(self):
        service = self.service(sources=("shared", "shared"))
        self.assertEqual(service.prepare(["west"]), [(self.op, "west")])
        self.assertEqual(service.prepare(), [(self.op, "west")])
        self.assertEqual((self.node.cache.loads, self.west.cache.loads, self.west.cache.hits), (0, 1, 1))
        self.assertEqual(service.run_once(["west"])["state"], "completed")

    def test_unknown_storage_does_not_duplicate_preparation(self):
        service = self.service(sources=())
        self.assertEqual(service.prepare(), [(self.op, "east")])
        self.assertEqual(service.prepare(["west"]), [(self.op, "west")])
        self.assertFalse(self.node.cache.items)

    def test_registered_ouro_two_nodes_one_group_reuses_host_weights(self):
        from agent_bridge.scheduler import linux_worker, ouro, progress
        from agent_bridge.protocol.core import digest
        from test_linux_worker import frames
        driver = self.root / "driver-fixture"
        from test_observation import tensor_file
        from agent_bridge.protocol.core import new_bytes
        tensor_file(self.root)
        new_bytes(self.root / "config.json", b"{}")
        with driver.open("xb") as stream:
            stream.write(b"synthetic")
        pins = ouro.Pins(self.root / "model.safetensors", 2869336434, "a"*64, "b"*64,
                         digest(b"synthetic"), "torch-test")
        self.task.update(versions=ouro.versions(pins), task=ouro.TASK,
                         requires=dict(ouro.BUDGET), params=dict(seed=0))
        service = self.service(2, attempts=2)
        policy = service.policies[self.op]
        for node in service.nodes.values():
            node.handlers[self.op] = ouro.handler(
                self.task, policy, pins, lambda job: True,
                lambda job, node=node: frozenset(node.devices), self.capacity,
                scope=lambda node=node: node.node_id)
            path = self.root / ("evidence-" + node.target)
            path.mkdir(mode=0o700)
            node.evidence = progress.Evidence(path, 65536, 2)
        busy = self.west.source()
        busy["devices"][0]["process_count"] = 1
        self.west.source = lambda: busy
        def run(cards, seconds, valid, compute):
            self.assertEqual(set(cards), self.held)
            self.assertTrue(valid())
            self.assertEqual(seconds, 45)
            return 42, 0, frames(2, self.now*1_000_000, expected=pins.logits_sha256)
        with patch.object(linux_worker, "single_threaded", return_value=True), \
                patch.object(ouro.live, "DRIVER", driver), patch.object(ouro.live, "check_file"), \
                patch.object(ouro, "load_image", return_value=(bytearray(10), {})) as load, \
                patch.object(linux_worker, "supervise", side_effect=run) as spawn:
            self.assertEqual(len(service.prepare()), 2)
            self.held.add(max(self.node.devices))
            self.assertEqual(service.run_once(["west", "east"])["state"], "not_started")
            self.assertEqual(len(self.held), 1)
            spawn.assert_not_called()
            self.held.clear()
            self.now += 1
            service.prepare()
            row = service.run_once(["west", "east"])
            self.assertEqual((row["target"], row["state"], row["generation"]), ("east", "completed", 2))
            self.assertEqual(service.run_once(["west", "east"])["state"], "waiting")
            self.assertEqual(load.call_count, 2)
            spawn.assert_called_once()
        self.assertEqual(self.node.evidence.read(1)["state"], "recorded")
        self.assertEqual(list(self.west.evidence.root.iterdir()), [])
        self.assertFalse(self.held or self.node.cache.items or self.west.cache.items)

    def test_first_ready_and_replay(self):
        service = self.service()
        results = list(service.serve([("prepare", ()), ("capacity", ("west", "east")),
                                      ("capacity", ("east",))]))
        self.assertEqual(results[0]["count"], 2)
        self.assertEqual(results[1]["target"], "west")
        self.assertEqual(results[1]["state"], "completed")
        self.assertEqual(results[2]["state"], "waiting")
        self.assertFalse(self.loaded)
        self.worker.assert_called_once()

    def test_no_ticket_on_diagnostic_capacity_exhaustion(self):
        from agent_bridge.scheduler.progress import Evidence
        service = self.service()
        root = self.root / "traces"
        root.mkdir(mode=0o700)
        self.node.evidence = Evidence(root, 65536, 2, daily_bytes=0)
        service.prepare()
        self.assertEqual(service.run_once(["east"])["state"], "waiting")
        self.assertEqual(self.book.status(self.task, service.policies[self.op])["generation"], 0)
        self.assertFalse(self.held)
        self.worker.assert_not_called()

    def test_bad_node_cannot_block_an_independent_node(self):
        service = self.service()
        self.node.source = lambda: dict(self.snapshot(), errors=["partial"])
        service.prepare()
        self.assertEqual(service.run_once(["east", "west"])["target"], "west")
        self.worker.assert_called_once()

    def test_failed_lock_query_explicit_release_only(self):
        service = self.service(attempts=2)
        service.prepare()
        self.node.reserve = Mock(side_effect=OSError())
        result = service.run_once(["east"])
        self.assertEqual(result["state"], "reconcile")
        self.assertEqual(service.run_once(["west"])["state"], "waiting")
        with self.assertRaises(Fault):
            service.release_unstarted(self.op, "stale")
        for _ in range(2):
            released = service.release_unstarted(self.op, result["attempt_id"])
            self.assertEqual(released["receipt"]["state"], "not_started")
        self.now += 1
        self.assertEqual(service.run_once(["west"])["generation"], 2)
        with self.assertRaises(Fault):
            service.release_unstarted(self.op, result["attempt_id"])
        self.worker.assert_called_once()

    def test_consumed_unknown_cannot_be_released_or_reassigned(self):
        service = self.service(attempts=2)
        service.prepare()
        self.worker.side_effect = TimeoutError()
        result = service.run_once(["east"])
        self.assertEqual(result["state"], "reconcile")
        with self.assertRaisesRegex(Fault, "unknown"):
            service.release_unstarted(self.op, result["attempt_id"])
        with self.assertRaisesRegex(Fault, "unknown"):
            service.reconcile(self.op)
        self.now += 100
        self.assertEqual(service.run_once(["west"])["state"], "waiting")
        self.worker.assert_called_once()

    def test_node_identity_must_match_queue(self):
        service = self.service()
        self.node.node_id = "changed"
        with self.assertRaisesRegex(Fault, "domain_target_mismatch"):
            domain.Domain(self.queue, self.book, service.nodes, service.policies)
        with self.assertRaisesRegex(Fault, "unknown_node"):
            service.run_once(["east"])
        self.worker.assert_not_called()

    def test_bad_attempt_stops_dependents_only(self):
        from agent_bridge.scheduler import attempts as at
        service = self.service()
        path = self.book.store.root / (at.checksum(["job", self.op]) + ".json")
        with path.open("xb") as stream:
            stream.write(b"{")
        children = [job(2), job(3)]
        for child, after in zip(children, ([self.op], [])):
            op = child["operation_id"]
            self.register(self.node, child)
            service.policies[op] = self.node.handlers[op].registration
            self.queue.add(queue(child), 1, False, self.now, after=after)
        service.prepare()
        result = service.run_once(["east"])
        self.assertEqual(result["job_id"], children[1]["operation_id"])
        self.assertEqual(service.reconcile_required, {self.op})
        self.assertEqual(service.run_once(["east"])["state"], "waiting")
        self.worker.assert_called_once()

    def test_fixed_target_offline_no_fallback(self):
        service = self.service(fixed="east", offline=True)
        self.assertEqual(service.prepare(), [(self.op, "east")])
        self.assertEqual(service.run_once(["west"])["state"], "waiting")
        self.worker.assert_not_called()

    def test_partial_group_released_and_age_retained(self):
        service = self.service(2, attempts=2)
        self.worker.return_value = (0, 0)
        service.prepare()
        unavailable = max(c["uuid"] for c in self.cards)
        self.held.add(unavailable)
        first = service.run_once(["east"])
        self.assertEqual(first["state"], "not_started")
        self.assertEqual(self.held, {unavailable})
        self.worker.assert_not_called()
        self.held.clear()
        self.assertEqual(service.run_once(["east"])["state"], "waiting")
        self.now += 1
        self.assertEqual(service._jobs(service._load())[0][1], 601)
        second = service.run_once(["east"])
        self.assertEqual((second["generation"], second["state"]), (2, "completed"))
        self.assertFalse(self.held)
        self.worker.assert_called_once()

    def test_capacity_lost_during_preparation_is_not_an_attempt(self):
        service = self.service()
        service.prepare()
        self.capacity.return_value = False
        self.assertEqual(service.run_once(["east"])["state"], "waiting")
        self.assertEqual(self.book.status(self.task, service.policies[self.op])["generation"], 0)
        self.assertFalse(self.loaded)
        self.capacity.return_value = True
        # Restored headroom requires fresh preparation, never reload on an idle notification.
        self.assertEqual(service.run_once(["east"])["state"], "waiting")
        self.assertIn((self.op,"east"), service.prepare())
        self.assertEqual(service.run_once(["east"])["state"], "completed")
        self.worker.assert_called_once()

    def test_first_device_becomes_busy_while_locking_second(self):
        service = self.service(2)
        service.prepare()
        sample = self.snapshot()
        busy = deepcopy(sample)
        busy["devices"][0]["process_count"] = 1
        self.node.source = Mock(side_effect=[sample, busy])
        self.assertEqual(service.run_once(["east"])["state"], "not_started")
        self.worker.assert_not_called()
        self.assertFalse(self.held)

    def test_held_after_prepare_and_duplicate_devices(self):
        service = self.service()
        service.prepare()
        self.queue.transition("hold", self.op, 1, self.now)
        self.assertEqual(service.run_once(["east"])["state"], "waiting")
        self.west.devices = self.node.devices
        with self.assertRaisesRegex(Fault, "duplicate_gpu"):
            domain.Domain(self.queue, self.book, service.nodes, service.policies)

    def test_distinct_short_arrivals_and_diagnosis_offline(self):
        service = self.service(2)
        self.node.cache.cores, self.node.cache.mib, self.node.cache.ttl = 4, 8192, 300
        self.node.prepare(self.task)
        arrivals = [job(i+2) for i in range(1000)]
        self.queue.add(queue(*arrivals), 1, False, self.now)
        large = service._jobs(self.queue)[0]
        pair = (self.op, "east")
        for _ in range(3):
            service.backfill.bypass(pair, self.now)
        disabled = Mock()
        disabled.offer.side_effect = OSError()
        for small in arrivals:
            op = small["operation_id"]
            self.register(self.node, small)
            service.policies[op] = self.node.handlers[op].registration
            self.assertTrue(self.node.prepare(small))
            pending = [large, (1, 0, op, 0)]
            snap = self.snapshot()
            snap["devices"][0]["process_count"] = 1
            for service.inbox in (None, disabled):
                self.assertIsNone(service._select(self.queue, pending, {"east": snap}, self.now))
            self.node.cache.release(op)
        disabled.offer.assert_not_called()
        self.assertEqual(service._select(self.queue, [large], {"east": self.snapshot()}, self.now)[0],
                         self.task)
        self.worker.assert_not_called()

    def test_protect_group_from_thousand_backfills(self):
        service = self.service(2)
        # give the ready group and one single-card task room to prepare together
        self.node.cache.cores, self.node.cache.mib = 4, 8192
        small = job(3)
        self.register(self.node, small)
        other = small["operation_id"]
        service.policies[other] = self.node.handlers[other].registration
        self.queue.add(queue(small), 1, False, self.now)
        service.prepare()
        jobs = service._jobs(self.queue)
        snap = self.snapshot()
        snap["devices"][0]["process_count"] = 1
        for t in (0, 30, 60):
            candidate = service._select(self.queue, jobs, {"east": snap}, self.now+t)
            self.assertEqual(candidate[0], small)
            for pair in candidate[4]:
                service.backfill.bypass(pair, self.now+t)
        for _ in range(1000):
            self.assertIsNone(service._select(self.queue, jobs, {"east": snap}, self.now+90))
        self.assertEqual(service._select(self.queue, jobs, {"east": self.snapshot()}, self.now+120)[0],
                         self.task)
        self.assertEqual(service._select(self.queue, jobs, {"east": snap}, self.now+120)[0], small)
        self.worker.assert_not_called()
