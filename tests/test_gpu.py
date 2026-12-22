"""Synthetic GPU snapshots, queues and message delivery. No SSH, GPU or service."""
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from agent_bridge import cli, gpu
from agent_bridge.protocol.core import Fault, encoded, new_bytes, new_json
from support import fixture

NOW = 1710000000


def device(size=8192):
    return dict(uuid="GPU-" + str(uuid4()), state="idle_candidate", errors=[],
                processes=[], mig_mode=0, utilization_pct=0,
                memory=dict(total=size * gpu.MIB, used=0, free=size * gpu.MIB))


def sample(node, *devices):
    return dict(schema="gpu-observer/1", node=node, scope="container", observed_at=NOW - 10,
                age_seconds=4, stale=False, fresh_for_seconds=86, error=None, gpus=list(devices))


def job(seed=1, size=4096):
    return dict(operation_id=str(uuid4()), task="trial", params=dict(seed=seed), min_free_mib=size)


def queue(*jobs):
    return dict(schema="bridge-gpu-queue/1", pools={"east": dict(node="lab", tasks=["trial"])},
                jobs=list(jobs))


class PlacementTests(TestCase):
    def setUp(self):
        self.q = queue(job())
        self.card = device()
        self.snap = sample("lab", self.card)

    def one(self, snapshot=None):
        return gpu.plan(self.q, ["east"], [snapshot or self.snap], NOW)["jobs"][0]

    def test_multi_node_best_fit_and_backfill(self):
        q = queue(job(1, 65536), job(2), job(3, 16384), job(4))
        q["pools"]["west"] = dict(node="remote", tasks=["trial"])
        plan = gpu.plan(q, ["east", "west"], [sample("remote", device(16384)), self.snap], NOW)
        self.assertEqual([r.get("target") for r in plan["jobs"]], [None, "east", "west", None])
        self.assertFalse(plan["submitted"] or plan["reservation"])
        self.assertEqual(plan["jobs"][1]["request"]["gpu"], "auto")
        self.assertNotIn(self.card["uuid"].encode(), encoded(plan))

    def test_long_queue_single_inventory(self):
        q = queue(*(job(i) for i in range(100)))
        snap = sample("lab", *(device() for _ in range(8)))
        with patch.object(gpu, "free_mib", wraps=gpu.free_mib) as inspect:
            rows = gpu.plan(q, ["east"], [snap], NOW)["jobs"]
        self.assertEqual(inspect.call_count, 8)
        self.assertEqual(sum(r["state"] == "planned" for r in rows), 8)

    def test_expiry_and_clock_skew(self):
        for change in [dict(observed_at=NOW-91), dict(stale=True), dict(fresh_for_seconds=0),
                       dict(observed_at=NOW+1), dict(age_seconds=None), dict(error="missing")]:
            self.assertEqual(self.one(dict(self.snap, **change))["state"], "waiting")

    def test_busy_and_ambiguous_devices(self):
        for change in [dict(errors=["unknown"]), dict(processes=[dict(pid=123)]),
                       dict(utilization_pct=None), dict(utilization_pct=6), dict(mig_mode=1),
                       dict(memory=None), dict(state="occupied"), dict(utilization_pct=False),
                       dict(memory=dict(total=10000*gpu.MIB, free=8192*gpu.MIB, used=513*gpu.MIB))]:
            snap = sample("lab", dict(self.card, **change))
            self.assertEqual(self.one(snap)["state"], "waiting")
            self.assertNotIn(b"pid", encoded(self.one(snap)))

    def test_router_expiry_and_unavailable(self):
        row = dict(node="lab", status="ok", snapshot=self.snap, valid_until=NOW+1)
        doc = dict(schema="gpu-router/1", nodes=[row], candidates=[dict(free_gib=9999)])
        self.assertEqual(self.one(doc)["valid_until"], NOW+1)
        row["valid_until"] = NOW
        self.assertEqual(self.one(doc)["state"], "waiting")
        row["status"] = "unavailable"
        self.assertEqual(self.one(doc)["state"], "waiting")

    def test_spoofed_node_or_duplicate_gpu(self):
        with self.assertRaisesRegex(Fault, "identity_mismatch"):
            self.one(dict(schema="gpu-router/1", nodes=[dict(node="wrong", status="ok",
                                                           snapshot=self.snap, valid_until=NOW+1)]))
        self.q["pools"]["west"] = dict(node="other", tasks=["trial"])
        with self.assertRaisesRegex(Fault, "duplicate_gpu_identity"):
            gpu.plan(self.q, ["east", "west"], [self.snap, sample("other", self.card)], NOW)

    def test_no_implicit_routes_or_free_commands(self):
        with self.assertRaisesRegex(Fault, "unrequested"):
            self.one(sample("unknown", device()))
        with self.assertRaisesRegex(Fault, "gpu_target_mismatch"):
            gpu.plan(self.q, ["east", "other"], [self.snap], NOW)
        for change in [dict(command="test"), dict(params={"arg": "test"}), dict(params={"x": True}),
                       dict(min_free_mib=0), dict(task="bad task")]:
            self.q = queue(dict(job(), **change))
            with self.assertRaises(Fault):
                self.one()
        self.q = queue(dict(job(), task="unregistered"))
        self.assertEqual(self.one()["reason"], "task_not_registered")

    def test_fingerprint_and_operation_collisions(self):
        for jobs in [(job(), job(size=2048)), (job(), job(2))]:
            if jobs[0]["params"] != jobs[1]["params"]:
                jobs[1]["operation_id"] = jobs[0]["operation_id"]
            with self.assertRaisesRegex(Fault, "duplicate_gpu_job"):
                gpu.plan(queue(*jobs), ["east"], [self.snap], NOW)

    def test_invalid_file(self):
        path = fixture() / "duplicate.json"
        new_bytes(path, b'{"jobs":[],"jobs":[]}')
        with self.assertRaisesRegex(Fault, "duplicate_json_key"):
            gpu.load(path, 100)
        with self.assertRaisesRegex(Fault, "invalid_gpu_input"):
            gpu.load(path, 2)


class DelegationTests(TestCase):
    def setUp(self):
        home = fixture()
        self.registry = home / "registry.json"
        self.ledger = home / "gpu-intents"
        self.job = job()
        self.op = self.job["operation_id"]
        new_json(self.registry, {})
        new_json(home / "queue.json", queue(self.job))
        new_json(home / "snapshot.json", sample("lab", device()))
        inputs = ["--queue", str(home / "queue.json"), "--snapshot", str(home / "snapshot.json")]
        argv = ["--target", "east", "gpu-plan", *inputs]
        with patch.object(gpu.time, "time", return_value=NOW):
            report = cli.route(cli.parser().parse_args(argv), None, argv)
        self.argv = ["--target", "east", "gpu-delegate", *inputs, "--context", "demo",
                     "--project", "test", "--task", "demo", "--operation-id", self.op,
                     "--approve-sha256", report["jobs"][0]["approve_sha256"]]
        self.check = dict(target="east", client="pinned", network=False)

    def send(self, transport):
        with patch.object(gpu.time, "time", return_value=NOW):
            return gpu.run(cli.parser().parse_args(self.argv), self.registry, transport, cli.parser)

    def test_explicit_opt_in(self):
        transport = Mock(return_value=self.check)
        with self.assertRaisesRegex(Fault, "private_gpu_intents"):
            self.send(transport)
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(transport.call_args.args[0].action, "check")

    def test_review_change(self):
        self.argv[-1] = "0"*64
        transport = Mock()
        with self.assertRaisesRegex(Fault, "gpu_review_changed"):
            self.send(transport)
        transport.assert_not_called()

    def test_unknown_delivery_never_retried(self):
        self.ledger.mkdir(mode=0o700)
        transport = Mock(side_effect=[self.check, TimeoutError(), self.check])
        with self.assertRaises(TimeoutError):
            self.send(transport)
        with self.assertRaisesRegex(Fault, "gpu_intent_exists"):
            self.send(transport)
        self.assertEqual([call.args[0].action for call in transport.call_args_list],
                         ["check", "ask"])
        ask = transport.call_args_list[1].args[0]
        self.assertEqual(ask.operation_id, self.op)
        self.assertIn(UUID(self.op).hex, ask.text)
        self.assertNotIn("processes", ask.text)
        self.assertEqual(len(list(self.ledger.iterdir())), 2)

    def test_replan_preserves_unknown_and_backfills(self):
        self.ledger.mkdir(mode=0o700)
        self.send(Mock(side_effect=[self.check, {"status": "unknown"}]))
        for previous in (self.job, job()):
            data = queue(previous, job(2))
            rows = gpu.plan(data, ["east"], [sample("lab", device())], NOW, self.ledger)["jobs"]
            self.assertEqual([r["state"] for r in rows], ["reconcile", "planned"])

    def test_local_intent_checks_receipt_target(self):
        self.ledger.mkdir(mode=0o700)
        self.send(Mock(side_effect=[self.check, {"status": "unknown"}]))
        path = self.registry.parent / "receipt.json"
        new_json(path, dict(id=UUID(self.op).hex, status="awaiting_response"))
        argv = ["--target", "east", "gpu-status", "--operation-id", self.op, "--receipt", str(path)]
        self.assertTrue(cli.route(cli.parser().parse_args(argv), self.registry, argv)["local_intent_matched"])
        argv[1] = "west"
        with self.assertRaisesRegex(Fault, "receipt_target_mismatch"):
            cli.route(cli.parser().parse_args(argv), self.registry, argv)

    def test_native_mailbox_conversation(self):
        self.ledger.mkdir(mode=0o700)
        check = dict(self.check, client="mailbox", actions=["ask"])
        transport = Mock(side_effect=[check, check, {"request_id": "opaque"}])
        with self.assertRaisesRegex(Fault, "conversation_mismatch"):
            self.send(transport)
        self.argv.extend(["--conversation", str(uuid4())])
        self.assertEqual(self.send(transport), {"request_id": "opaque"})
        self.assertEqual(transport.call_args.args[0].conversation, self.argv[-1])


class ReceiptTests(TestCase):
    def test_pool_result_requires_matching_worker(self):
        op = uuid4()
        data = dict(id=op.hex, status="accepted", job_id=op.hex)
        self.assertEqual(gpu.status(str(op), data)["state"], "accepted")
        data.update(result=dict(job_id=op.hex, status="completed", exit_code=0))
        self.assertEqual(gpu.status(str(op), data)["state"], "needs_review")
        data.update(worker=dict(request_id=op.hex, status="completed", checks={"ok": True}))
        report = gpu.status(str(op), data)
        self.assertEqual(report["state"], "reported_completed")
        self.assertFalse(report["verified"])
        data["worker"]["checks"]["ok"] = False
        self.assertEqual(gpu.status(str(op), data)["state"], "needs_review")

    def test_duplicate_and_wrong_receipt(self):
        op, original = uuid4(), uuid4()
        data = dict(id=op.hex, status="duplicate_configuration", existing_job_id=original.hex)
        path = fixture() / "status.json"
        new_json(path, data)
        argv = ["--target", "east", "gpu-status", "--operation-id", str(op), "--receipt", str(path)]
        report = cli.route(cli.parser().parse_args(argv), None, argv)
        self.assertEqual(report["job_id"], original.hex)
        self.assertFalse(report["automatic_retry"])
        with self.assertRaisesRegex(Fault, "receipt_mismatch"):
            gpu.status(str(original), data)
