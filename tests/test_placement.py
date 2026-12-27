"""Offline coordination with independent synthetic observers. Never touch a real pool."""
from unittest.mock import patch

from agent_bridge import cli
from agent_bridge.protocol.core import Fault, digest, encoded, new_json
from agent_bridge.scheduler import coordinator as cq, placement, planning, router
from test_coordinator import QueueFixture
from test_gpu import NOW, device, sample
from test_planning import job, pool, queue


def estimate(wait=0, data=0, environment=0, run=60, handoff=0):
    return dict(queue_seconds=wait, data_seconds=data, environment_seconds=environment,
                execution_seconds=run, handoff_seconds=handoff)


class PlacementTests(QueueFixture):
    def setUp(self):
        super().setUp()
        self.resources = dict(schema=cq.RESOURCES, pools=queue(self.a)["pools"])
        self.east, self.west = sample("a", device()), sample("b", device(4096))

    def flags(self, *offers, costs=None):
        args = ["--resources", self.store(self.resources)]
        if offers:
            for offer in offers:
                args.extend(["--offer", self.store(offer)])
        else:
            args.extend(["--snapshot", self.store(self.east), "--snapshot", self.store(self.west)])
        if costs is not None:
            args.extend(["--costs", self.store(costs)])
        return args

    def bind(self, flags, reviewed):
        return self.call("bind", "--operation-id", self.op, "--placement-sha256", reviewed, *flags)

    def group(self, count=2):
        return self.call("add", "--queue", self.store(queue(self.a)), "--gpu-count", str(count))

    def costs(self, **targets):
        return dict(schema=placement.COSTS, observed_at=NOW, margin_seconds=10,
                    jobs={self.op: targets})

    def cost_row(self, costs):
        return self.call("plan", *self.flags(costs=costs))["jobs"][0]

    def test_offer_round_trip_excludes_processes_and_raw_uuids(self):
        busy = dict(device(), processes=[dict(pid=123456)])
        snap = sample("a", device(), busy)
        args = ["--target", "east", "gpu-queue-offer", "--node", "a", "--snapshot", self.store(snap)]
        offer = cli.route(cli.parser().parse_args(args), self.reg, args)
        for private in [b"processes", b"pid", b"GPU-", b"params"]:
            self.assertNotIn(private, encoded(offer))
        self.assertEqual(sorted(offer["devices"].values()), [0, 8192])
        self.assertEqual(list(self.root.iterdir()), [])
        self.add(self.a, self.b)
        flags = self.flags(offer)
        plan = self.call("plan", *flags)
        self.assertEqual(plan["targets"]["west"], "unavailable")
        first, second = plan["jobs"]
        self.assertEqual((first["target"], second["state"]), ("east", "waiting"))
        self.assertEqual(self.bind(flags, first["placement_sha256"])["jobs"][0]["bound_target"], "east")

    def test_offer_keeps_router_deadline_and_rejects_future_or_stale(self):
        doc = router.aggregate({"a": self.east}, NOW)
        doc["nodes"][0]["valid_until"] = NOW + 2
        offer = placement.offer("east", "a", doc, NOW)
        self.add(self.a)
        flags = self.flags(offer)
        self.assertEqual(self.call("plan", *flags)["jobs"][0]["valid_until"], NOW + 2)
        self.clock.return_value += 2
        self.assertEqual(self.call("plan", *flags)["targets"]["east"], "expired")
        for snap in (doc, dict(self.east, observed_at=NOW + 5), dict(self.east, stale=True)):
            with self.assertRaises(Fault):
                placement.offer("east", "a", snap, NOW + 2)

    def test_corrupt_duplicate_and_misrouted_offers(self):
        self.add(self.a)
        offer = placement.offer("east", "a", self.east, NOW)
        wrong = placement.offer("east", "b", self.west, NOW)
        for docs in [(offer, offer), (wrong,), (dict(offer, devices={}),), (dict(offer, extra=1),)]:
            with self.assertRaises(Fault):
                self.call("plan", *self.flags(*docs))
        with self.assertRaisesRegex(Fault, "observer_mismatch"):
            placement.offer("east", "a", self.west, NOW)

    def test_duplicate_identity_includes_busy_cards_across_offers(self):
        card = device()
        busy = dict(card, processes=[dict(pid=1)])
        one = placement.offer("east", "a", sample("a", busy), NOW)
        two = placement.offer("west", "b", sample("b", card), NOW)
        self.add(self.a)
        with self.assertRaisesRegex(Fault, "duplicate_gpu_identity"):
            self.call("plan", *self.flags(one, two))

    def test_offer_schema_bounds_even_with_consistent_checksum(self):
        self.add(self.a)
        offer = placement.offer("east", "a", self.east, NOW)
        for override in [dict(valid_until=NOW+90), dict(devices={"bad": 123}),
                         dict(devices={"0"*64: True}), dict(observed_at=False)]:
            body = {k: v for k, v in offer.items() if k != "sha256"}
            body.update(override)
            with self.assertRaises(Fault):
                self.call("plan", *self.flags(dict(body, sha256=digest(encoded(body)))))

    def test_no_partial_group_or_cross_node_packing_and_backfill(self):
        self.group()
        self.add(self.b, job(3))
        rows = self.plan(self.east, self.west)["jobs"]
        self.assertEqual([r.get("target") for r in rows], [None, "east", "west"])
        self.assertEqual(rows[0]["gpu_count"], 2)

    def test_explain_preserves_backfill_and_review_digest(self):
        self.group()
        self.add(self.b, job(3))
        self.west = sample("b", device(1024), device(1024))
        self.resources["pools"]["west"].update(cpu_cores=1, memory_mib=127)
        flags = self.flags()
        plain = self.call("plan", *flags)["jobs"]
        rows = self.call("plan", "--explain", *flags)["jobs"]
        first, middle, last = rows
        self.assertEqual(plain[1], middle)
        self.assertEqual(first["reason"], "no_matching_capacity")
        self.assertNotIn("capacity", plain[0])
        self.assertEqual(first["capacity"]["east"], dict(required=2, idle=1, eligible=1,
                                                         constraints=["gpu_count"]))
        self.assertEqual(first["capacity"]["west"]["constraints"],
                         ["min_free_mib", "cpu_cores", "memory_mib"])
        self.assertIn("gpu_charged_earlier", last["capacity"]["east"]["constraints"])
        self.assertNotIn(b"GPU-", encoded(rows))
        self.assertNotIn(b"processes", encoded(rows))

    def test_explain_unknown_is_not_zero_and_is_bounded(self):
        self.add(self.a, self.b)
        self.east = sample("a", dict(device(), processes=[dict(pid=77)]))
        self.west = dict(self.west, observed_at=NOW+27)
        with patch.object(placement, "MAX_EXPLANATIONS", 2):
            first, second = self.call("plan", "--explain", *self.flags())["jobs"]
        west, east = (first["capacity"][t] for t in ("west", "east"))
        self.assertEqual(west["constraints"], ["future_timestamp"])
        self.assertIsNone(west["eligible"])
        self.assertEqual(east["eligible"], 0)
        self.assertEqual(east["constraints"], ["no_idle_candidate"])
        self.assertTrue(second["capacity_truncated"])
        self.assertNotIn("capacity", second)

    def test_observer_and_router_reject_bad_times_without_delaying_peers(self):
        self.add(self.a)
        for change, reason in ((dict(observed_at=NOW+27), "future_timestamp"),
                               (dict(observed_at=NOW-91), "expired"),
                               (dict(observed_at=None), "invalid")):
            snap = dict(self.east, **change)
            for doc in (snap, router.aggregate({"a": snap}, NOW)):
                report = self.plan(doc, self.west)
                self.assertEqual(report["targets"]["east"], reason)
                self.assertEqual(report["jobs"][0]["target"], "west")
                with self.assertRaisesRegex(Fault, "gpu_offer_" + reason):
                    placement.offer("east", "a", doc, NOW)
        future = placement.offer("east", "a", dict(self.east, observed_at=NOW+27), NOW+27)
        other = placement.offer("west", "b", self.west, NOW)
        report = self.call("plan", *self.flags(future, other))
        self.assertEqual(report["targets"]["east"], "future_timestamp")
        self.assertEqual(report["jobs"][0]["target"], "west")

    def test_exclusive_authorization_boundary_matches_single_pass(self):
        for i, left in enumerate((89, 90, 91)):
            item = job(i)
            item["authorization"]["expires_at"] = NOW + left
            self.add(item)
        rows = self.plan(self.east)["jobs"]
        self.assertEqual([row["state"] for row in rows], ["blocked", "blocked", "candidate"])
        self.assertEqual(rows[-1]["valid_until"], NOW+1)

    def test_group_best_fit_busy_filter_and_host_budget(self):
        self.group()
        self.add(self.b, job(3))
        cards = [device(n) for n in (16384, 4096, 2048, 1024, 8192)]
        cards.append(dict(device(2048), utilization_pct=6))
        group, other, waiting = self.plan(sample("a", *cards))["jobs"]
        self.assertEqual(group["group_free_mib"], [2048, 4096])
        self.assertEqual(other["free_mib"], 8192)
        self.assertEqual(waiting["state"], "waiting")

    def test_group_minimum_each_and_exact_host_limit(self):
        self.group()
        self.add(self.b)
        self.resources["pools"]["east"]["memory_mib"] = 4095
        east = sample("a", device(), device())
        west = sample("b", device(1024), device())
        first, second = self.plan(east, west, resources=self.resources)["jobs"]
        self.assertEqual((first["state"], second["target"]), ("waiting", "west"))

    def test_four_offers_group_cost_and_busy_node_with_backfill(self):
        pools = dict(east=pool("a"), west=pool("b"), north=pool("c"), south=pool("d"))
        view = cq.Queue(self.root, list(pools))
        data = dict(schema=planning.QUEUE, pools=pools)
        for task in (self.a, self.b):
            task["authorization"]["targets"] = list(pools)
        view.add(dict(data, jobs=[self.a]), 2, False, NOW, gpu_count=2)
        view.add(dict(data, jobs=[self.b]), 1, False, NOW)
        offers = [placement.offer(t, p["node"], sample(p["node"], device(), device()), NOW)
                  for t, p in pools.items()]
        busy = dict(device(), memory=dict(total=8192*2**20, used=1024*2**20, free=7168*2**20))
        offers[2] = placement.offer("north", "c", sample("c", device(), busy), NOW)
        costs = self.costs(east=estimate(50), west=estimate(30), north=estimate(), south=estimate(5))
        inputs = dict(resources=dict(schema=cq.RESOURCES, pools=pools), offers=offers, costs=costs)
        group, other = view.report(**inputs)["jobs"]
        self.assertEqual((group["target"], group["gain_seconds"], other["target"]),
                         ("south", 45, "east"))
        view.bind(self.op, "south", group["placement_sha256"], **inputs)
        with self.assertRaisesRegex(Fault, "bound_target_mismatch"):
            self.change_with_target("east", list(pools), 3)
        self.assertEqual(view.report(**inputs)["jobs"][0]["bound_target"], "south")

    def change_with_target(self, target, targets, revision):
        args = ["--target", target, "gpu-queue-unbind", "--operation-id", self.op,
                "--revision", str(revision)]
        for name in targets:
            if name != target:
                args.extend(["--also-target", name])
        return cli.route(cli.parser().parse_args(args), self.reg, args)

    def test_group_is_persistent_idempotent_and_cannot_downgrade(self):
        for count in (0, 33, -1):
            with self.assertRaises(Fault):
                self.group(count)
        self.assertEqual(self.group(32)["added"], 1)
        self.assertEqual(self.group(32)["added"], 0)
        with self.assertRaisesRegex(Fault, "operation_conflict"):
            self.add(self.a)
        self.change("hold", 1)
        self.change("resume", 2)
        row = self.plan(sample("a", *(device() for _ in range(32))))["jobs"][0]
        self.assertEqual(len(row["group_free_mib"]), 32)

    def test_cost_gain_must_exceed_margin_including_handoff(self):
        self.add(self.a)
        estimates = self.costs(east=estimate(20, 5, 5), west=estimate(handoff=20))
        self.assertEqual(self.cost_row(estimates)["target"], "east")
        estimates["jobs"][self.op]["west"]["handoff_seconds"] -= 1
        row = self.cost_row(estimates)
        self.assertEqual((row["target"], row["estimated_seconds"], row["gain_seconds"]),
                         ("west", 79, 11))

    def test_incomplete_or_expired_costs_do_not_imply_zero(self):
        self.add(self.a, self.b)
        self.east = sample("a")
        data = self.costs(east=estimate())
        self.assertEqual(self.cost_row(data)["reason"], "cost_unavailable")
        for when in (NOW-90, NOW+1):
            flags = self.flags(costs=dict(data, observed_at=when))
            first, second = self.call("plan", *flags)["jobs"]
            self.assertEqual((first["reason"], second["target"]), ("stale_costs", "west"))

    def test_short_execution_estimate_never_extends_authorization(self):
        self.a["authorization"]["expires_at"] = NOW+100
        self.add(self.a)
        row = self.cost_row(self.costs(east=estimate(data=10, run=1)))
        self.assertEqual(row["reason"], "cost_exceeds_authorization")
        row = self.cost_row(self.costs(east=estimate(data=9, run=1)))
        self.assertEqual(row["valid_until"], NOW+1)

    def test_cost_cannot_override_version_or_card_count(self):
        self.group()
        self.east = sample("a", device(), device())
        self.resources["pools"]["east"]["profiles"][0]["versions"]["model"] = "other"
        self.assertEqual(self.cost_row(self.costs(east=estimate(), west=estimate()))["state"], "waiting")

    def test_cost_schema_and_allowed_targets(self):
        self.a["authorization"]["targets"] = ["east"]
        self.add(self.a)
        for data in (self.costs(west=estimate()), self.costs(east=estimate(-1)),
                     self.costs(east=estimate(run=91)), self.costs(east=estimate(run=True)),
                     self.costs(east=dict(estimate(), path="no")), self.costs()):
            with self.assertRaises(Fault):
                self.cost_row(data)

    def test_bind_survives_hold_resume_and_expiry_until_explicit_unbind(self):
        self.add(self.a)
        flags = self.flags()
        reviewed = self.call("plan", *flags)["jobs"][0]["placement_sha256"]
        self.bind(flags, reviewed)
        self.change("hold", 2)
        self.change("resume", 3)
        self.clock.return_value += 100
        self.resources["pools"]["west"]["observed_at"] = NOW+100
        west = dict(self.west, observed_at=NOW+100)
        row = self.plan(west, resources=self.resources)["jobs"][0]
        self.assertEqual((row["state"], row["bound_target"]), ("waiting", "east"))
        with self.assertRaisesRegex(Fault, "stale_queue_binding"):
            self.change("unbind", 2)
        self.change("unbind", 4)
        self.assertEqual(self.plan(west, resources=self.resources)["jobs"][0]["target"], "west")

    def test_review_rejects_changed_device_cost_head_or_target(self):
        self.add(self.a)
        flags = self.flags()
        review = self.call("plan", *flags)["jobs"][0]["placement_sha256"]
        with self.assertRaisesRegex(Fault, "placement_changed"):
            self.bind(self.flags(costs=self.costs(east=estimate())), review)
        self.east = sample("a", device())
        with self.assertRaisesRegex(Fault, "placement_changed"):
            self.bind(self.flags(), review)
        self.east = sample("a")
        west = self.flags()
        with self.assertRaisesRegex(Fault, "placement_changed"):
            self.bind(west, self.call("plan", *west)["jobs"][0]["placement_sha256"])
        self.add(self.b)
        with self.assertRaisesRegex(Fault, "placement_changed"):
            self.bind(flags, review)
        self.assertEqual(self.call("status")["sequence"], 2)

    def test_lost_binding_reply_recovers_without_second_event(self):
        self.add(self.a)
        flags = self.flags()
        review = self.call("plan", *flags)["jobs"][0]["placement_sha256"]
        persist = planning.persist

        def lost(path, value):
            persist(path, value)
            raise OSError("lost reply")

        with patch.object(planning, "persist", side_effect=lost):
            with self.assertRaisesRegex(Fault, "write_reconcile"):
                self.bind(flags, review)
        self.assertEqual(self.call("status")["jobs"][0]["bound_target"], "east")
        with self.assertRaisesRegex(Fault, "placement_changed"):
            self.bind(flags, review)
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_two_simultaneous_bindings_cannot_claim_different_targets(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        self.add(self.a)
        barrier = Barrier(2)
        persist = planning.persist

        def simultaneous(path, event):
            barrier.wait(timeout=10)
            persist(path, event)

        def submit(pair):
            target, snap = pair
            view = cq.Queue(self.root, ["east", "west"])
            inputs = dict(resources=self.resources, documents=[snap])
            review = view.report(**inputs)["jobs"][0]["placement_sha256"]
            try:
                view.bind(self.op, target, review, **inputs)
            except Fault as exc:
                self.assertEqual(str(exc), "queue_write_reconcile")
                self.assertIsNone(view.jobs[self.op]["bound_target"])
                return None
            return target

        with patch.object(planning, "persist", side_effect=simultaneous), ThreadPoolExecutor(2) as workers:
            results = workers.map(submit, [("east", self.east), ("west", self.west)])
            winners = [target for target in results if target]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.call("status")["jobs"][0]["bound_target"], winners[0])

    def test_expiry_between_replan_and_commit_writes_nothing(self):
        self.add(self.a)
        view = cq.Queue(self.root, ["east", "west"])
        inputs = dict(resources=self.resources, documents=[self.east])
        row = view.report(**inputs)["jobs"][0]
        self.clock.side_effect = [NOW, row["valid_until"]]
        with self.assertRaisesRegex(Fault, "queue_placement_expired"):
            view.bind(self.op, "east", row["placement_sha256"], **inputs)
        self.assertEqual(view.count(), 1)

    def test_unknown_intent_freezes_bound_task_and_independent_job_backfills(self):
        self.add(self.a, self.b)
        flags = self.flags()
        self.bind(flags, self.call("plan", *flags)["jobs"][0]["placement_sha256"])
        view = cq.Queue(self.root, ["east", "west"])
        root = self.home / "gpu-live"
        root.mkdir(mode=0o700)
        (root / "executions").mkdir(mode=0o700)
        new_json(root / "executions" / (self.op+".intent.json"), {})
        with self.assertRaisesRegex(Fault, "ledger_reconcile"):
            view.transition("unbind", self.op, 2, NOW)
        with self.assertRaisesRegex(Fault, "ledger_reconcile"):
            self.change("unbind", 2)
        first, second = self.plan(self.west)["jobs"]
        self.assertEqual((first["state"], first["bound_target"], second["target"]),
                         ("reconcile", "east", "west"))
