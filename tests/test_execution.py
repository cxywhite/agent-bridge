"""Synthetic execution protocol tests. No real devices, subprocesses or network."""
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from agent_bridge import cli, gpu
from agent_bridge.protocol.core import Fault, new_json
from agent_bridge.scheduler import dispatch, execution as ex, pilot, planning
from support import fixture
from test_gpu import NOW, device, sample
from test_planning import job, queue


def packet(seed=1):
    task = job(seed)
    row = planning.plan(queue(task), ["east", "west"], [sample("a", device())], NOW)["jobs"][0]
    return dict(schema=ex.REQUEST, job=task, decision=row["decision"], approve_sha256=row["approve_sha256"])


class ExecutionTests(TestCase):
    def setUp(self):
        self.p = packet()
        self.d = self.p["decision"]
        self.cfg = dict(target="east", node="a")
        self.permit = dict(decision=self.d, approve_sha256=self.p["approve_sha256"], state="recorded")
        self.root = fixture()
        self.log = self.root / "executions"
        self.log.mkdir(mode=0o700)
        self.card = dict(uuid=pilot.CARD, minor=0, slot=0, started_at=NOW)
        self.done = ex.receipt(self.d, "completed", assignment=self.card, exit_code=0, result_sha256="b"*64)
        self.clock = patch.object(ex.time, "time", return_value=NOW)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)

    def test_exact_review_binding(self):
        self.assertEqual(ex.checked_request(self.p, "east", "a"), self.d)
        for c in (dict(generation=True), dict(target="west"), dict(node="b"),
                  dict(task_sha256="b"*64), dict(valid_until=NOW+901), dict(generation=2)):
            d = dict(self.d, **c)
            with self.assertRaises(Fault):
                ex.checked_request(dict(self.p, decision=d, approve_sha256=ex.checksum(d)), "east", "a")
        for extra in (dict(command="x"), dict(params={"seed": 2}), dict(authorization={})):
            with self.assertRaises((Fault, KeyError)):
                ex.checked_request(dict(self.p, job=dict(self.p["job"], **extra)), "east", "a")

    def test_reject_invalid_receipts(self):
        for change in (dict(exit_code=1), dict(exit_code=False), dict(result_sha256=None),
                       dict(assignment=dict(self.card, started_at=NOW+500)), dict(state="submitted"),
                       dict(target="west"), dict(operation_id=str(uuid4())), dict(automatic_retry=True)):
            altered = dict(self.done, **change)
            altered["receipt_sha256"] = ex.checksum({k: v for k, v in altered.items() if k != "receipt_sha256"})
            with self.assertRaises(Fault):
                ex.verify(altered, self.d)

    def submit(self, send):
        return dispatch.reconcile(self.root, self.permit, self.cfg, "submit", send, packet=self.p)

    def query(self, send):
        return dispatch.reconcile(self.root, self.permit, self.cfg, "query", send)

    def test_lost_reply_query_after_expiry(self):
        send = Mock(side_effect=TimeoutError)
        with self.assertRaisesRegex(Fault, "execution_unknown"):
            self.submit(send)
        with self.assertRaisesRegex(Fault, "execution_exists"):
            self.submit(send)
        send.assert_called_once_with("submit", self.p)
        self.now.return_value += 120
        query = Mock(return_value=self.done)
        self.assertEqual(self.query(query), self.done)
        self.assertEqual(self.query(query), self.done)
        self.assertTrue(all(c.args == ("query", self.p) for c in query.call_args_list))
        self.assertEqual(len(list(self.log.iterdir())), 2)

    def test_missing_local_intent_cannot_query_or_launch(self):
        send = Mock()
        with self.assertRaisesRegex(Fault, "missing_execution_intent"):
            self.query(send)
        self.now.return_value += 120
        with self.assertRaisesRegex(Fault, "expired"):
            self.submit(send)
        send.assert_not_called()

    def test_endpoint_drift_and_conflicting_receipts(self):
        self.submit(Mock(return_value=self.done))
        with self.assertRaisesRegex(Fault, "conflicting_execution"):
            self.query(Mock(return_value=ex.receipt(self.d, "not_started", reason="expired")))
        with self.assertRaisesRegex(Fault, "missing_remote_evidence"):
            self.query(Mock(return_value=ex.receipt(self.d, "execution_unknown")))
        self.cfg["manifest"] = "changed"
        with self.assertRaisesRegex(Fault, "intent_mismatch"):
            self.query(Mock())

    def test_in_progress_does_not_create_terminal(self):
        self.submit(Mock(return_value=ex.receipt(self.d, "in_progress")))
        self.assertEqual(len(list(self.log.iterdir())), 1)
        self.assertEqual(self.query(Mock(return_value=self.done)), self.done)

    def test_pilot_cannot_use_business_queue(self):
        path = self.root / "queue.json"
        snap = self.root / "snap.json"
        new_json(path, queue(self.p["job"]))
        new_json(snap, sample("a", device()))
        argv = ["--target", "east", "gpu-plan", "--pilot", "--queue", str(path), "--snapshot", str(snap)]
        with self.assertRaisesRegex(Fault, "pilot_queue_required"):
            cli.route(cli.parser().parse_args(argv), self.root / "registry.json", argv)

    def test_cli_with_synthetic_transport(self):
        reg = self.root / "registry.json"
        new_json(reg, {})
        ledger = self.root / "gpu-intents"
        ledger.mkdir(mode=0o700)
        for name in ("executions", "permits-v2"):
            (ledger / name).mkdir(mode=0o700)
        path, snap = self.root / "queue.json", self.root / "snap.json"
        new_json(path, queue(self.p["job"]))
        new_json(snap, sample("a", device()))
        route = Mock(return_value=dict(network=False, target="east"))
        common = ["--operation-id", self.d["operation_id"]]
        approve = ["--approve-sha256", self.p["approve_sha256"]]

        def run(action, *args):
            argv = ["--target", "east", action, *common, *args]
            return gpu.run(cli.parser().parse_args(argv), reg, route, cli.parser)

        run("gpu-permit", "--also-target", "west", "--queue", str(path), "--snapshot", str(snap), *approve)
        with patch.object(dispatch, "endpoint", return_value=(self.cfg, "x")), \
             patch.object(dispatch, "exchange", return_value=self.done) as send:
            with self.assertRaisesRegex(Fault, "review_changed"):
                run("gpu-execute", "--queue", str(path), "--approve-sha256", "0"*64)
            send.assert_not_called()
            self.assertEqual(run("gpu-execute", "--queue", str(path), *approve), self.done)
            self.assertIsNone(run("gpu-permit-status")["submitted"])
            self.assertEqual(run("gpu-execution-status"), self.done)
            self.assertEqual([x.args[2] for x in send.call_args_list], ["submit", "query"])


class NodeTests(TestCase):
    """Simulate the lock provider on Windows. The pilot also exercises Linux flock."""
    def setUp(self):
        self.root = fixture()
        for name in ("operations", "claims", "slots", "slots/0", "locks"):
            (self.root / name).mkdir(mode=0o700)
        self.p = packet()
        job1 = self.p["job"]
        self.policy = ex.Policy("east", "a", job1["task"], deepcopy(job1["versions"]),
                                deepcopy(job1["requires"]), 1, [], self.root/"locks", NOW+500,
                                dict(seed=(0, 100)))
        self.lock = Mock()
        self.lock.__enter__ = Mock(return_value=self.lock)
        self.lock.__exit__ = Mock(return_value=False)
        self.lock.device = dict(uuid=pilot.CARD, minor=0)
        self.worker = Mock(return_value=("completed", 0, "a"*64))
        self.capacity = Mock(return_value=True)
        for item in (patch.object(ex.time, "time", return_value=NOW),
                     patch.object(ex, "sync_dir"), patch.object(ex, "locked", return_value=nullcontext(True)),
                     patch.object(ex.broker.DispatchPass, "consider", return_value=(self.lock, {}))):
            item.start()
            self.addCleanup(item.stop)
        with patch.object(ex.pool, "safe_dir"), patch.object(ex.os, "close"):
            self.node = ex.Node(self.root, self.policy, self.capacity, self.worker)

    def test_admission_independent_of_review(self):
        for change in (dict(task="different"), dict(parameters={"seed": (3, 5)}),
                       dict(versions={}), dict(budget={})):
            with self.assertRaises(Fault):
                replace(self.policy, **change).admit(self.p)
        self.assertEqual(list((self.root / "operations").iterdir()), [])

    def test_exactly_one_worker_and_immutable_result(self):
        self.assertEqual(self.node.peek(self.p)["state"], "execution_unknown")
        row = self.node.execute(self.p)
        self.assertEqual(self.node.execute(self.p), row)
        self.assertEqual(self.node.peek(self.p), row)
        self.assertEqual(self.capacity.call_count, 2)
        self.worker.assert_called_once()
        self.lock.__exit__.assert_called_once()

    def test_second_id_cannot_start_same_experiment(self):
        self.node.execute(self.p)
        self.assertEqual(self.node.execute(packet())["reason"], "duplicate_experiment")
        self.worker.assert_called_once()

    def test_quota_and_post_lock_capacity(self):
        with patch.object(ex, "locked", side_effect=[nullcontext(True), nullcontext(False)]):
            self.assertEqual(self.node.execute(self.p)["reason"], "quota")
        self.capacity.side_effect = [True, False]
        self.assertEqual(self.node.execute(packet(3))["reason"], "capacity")
        self.worker.assert_not_called()
        self.lock.__exit__.assert_called_once()

    def test_expired_and_busy(self):
        with patch.object(ex.time, "time", return_value=NOW+110):
            self.assertEqual(self.node.execute(self.p)["reason"], "expired")
        with patch.object(ex.broker.DispatchPass, "consider", return_value=(None, {})):
            self.assertEqual(self.node.execute(packet(5))["reason"], "device")
        self.worker.assert_not_called()

    def test_loss_before_confirmed_exit(self):
        self.worker.side_effect = OSError("synthetic")
        with self.assertRaises(OSError):
            self.node.execute(self.p)
        self.assertEqual(self.node.execute(self.p)["state"], "execution_unknown")
        self.worker.assert_called_once()
        self.lock.__exit__.assert_called_once()

    def test_exit_evidence_restores_reply(self):
        with patch.object(self.node, "finish", side_effect=OSError("synthetic")):
            with self.assertRaises(OSError):
                self.node.execute(self.p)
        self.assertEqual(self.node.peek(self.p)["state"], "completed")
        self.worker.assert_called_once()
