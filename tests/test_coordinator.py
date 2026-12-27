"""Isolated queue replay and scheduling. All nodes, devices and ledgers are fixtures."""
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from agent_bridge import cli, diagnostics, gpu
from agent_bridge.protocol.core import Fault, digest, encoded, new_json, read_json
from agent_bridge.scheduler import coordinator as cq, dispatch, planning
from support import fixture
from test_gpu import NOW, device, sample
from test_planning import job, queue


class QueueFixture(TestCase):
    def setUp(self):
        self.home = fixture()
        self.reg = self.home / "registry.json"
        new_json(self.reg, {})
        self.root = self.home / "gpu-queue"
        self.root.mkdir(mode=0o700)
        self.a, self.b = job(1), job(2)
        self.op = self.a["operation_id"]
        self.clock = self.mock(cq.time, "time", return_value=NOW)
        self.remote = self.mock(dispatch, "exchange", side_effect=AssertionError)
        self.issue = self.mock(planning, "issue", side_effect=AssertionError)
        self.send = self.mock(gpu, "delegate", side_effect=AssertionError)

    def mock(self, module, name, **kwargs):
        item = patch.object(module, name, **kwargs)
        self.addCleanup(item.stop)
        return item.start()

    def tearDown(self):
        self.remote.assert_not_called()
        self.issue.assert_not_called()
        self.send.assert_not_called()

    def store(self, doc):
        path = self.home / (uuid4().hex + ".json")
        new_json(path, doc)
        return str(path)

    def call(self, verb, *params):
        args = ["--target", "east", "gpu-queue-" + verb, "--also-target", "west", *params]
        report = cli.route(cli.parser().parse_args(args), self.reg, args)
        for key in ("network", "submitted", "reservation", "automatic_retry", "permit_issued"):
            self.assertIs(report[key], False)
        return report

    def add(self, *jobs, level=0, defer=False):
        flags = ["--defer"] if defer else []
        return self.call("add", "--queue", self.store(queue(*jobs)), "--priority", str(level), *flags)

    def change(self, verb, rev):
        return self.call(verb, "--operation-id", self.op, "--revision", str(rev))

    def plan(self, *snaps, resources=None):
        data = dict(schema=cq.RESOURCES, pools=queue(self.a)["pools"])
        params = ["--resources", self.store(resources or data)]
        for doc in snaps or [sample("a", device())]:
            params.extend(["--snapshot", self.store(doc)])
        return self.call("plan", *params)


class QueueTests(QueueFixture):
    def test_deferral_survives_reload_and_does_not_spend_capacity(self):
        self.add(self.a, self.b)
        self.change("hold", 1)
        self.assertEqual(self.add(self.a, self.b)["added"], 0)
        rows = self.plan()["jobs"]
        self.assertEqual([r["state"] for r in rows], ["deferred", "candidate"])
        self.assertEqual(rows[1]["target"], "east")
        self.assertEqual(len(list(self.root.iterdir())), 2)
        self.assertEqual(self.change("resume", 2)["sequence"], 3)
        self.assertEqual([r["state"] for r in self.plan()["jobs"]], ["candidate", "waiting"])

    def test_initial_defer_has_no_automatic_resume(self):
        self.add(self.a, defer=True)
        for now in (NOW, NOW+100, NOW+601):
            self.clock.return_value = now
            row = self.plan()["jobs"][0]
            self.assertEqual((row["state"], row["waiting_seconds"]), ("deferred", 0))
        with self.assertRaisesRegex(Fault, "authorization_too_short"):
            self.change("resume", 1)
        with self.assertRaisesRegex(Fault, "operation_conflict"):
            self.add(self.a)
        self.assertEqual(self.call("status")["sequence"], 1)

    def test_revision_and_clock_regression(self):
        self.add(self.a)
        self.change("hold", 1)
        for action, rev in (("hold", 2), ("resume", 1)):
            with self.assertRaisesRegex(Fault, "stale_queue_transition"):
                self.change(action, rev)
        self.clock.return_value = NOW-1
        with self.assertRaisesRegex(Fault, "clock_regressed"):
            self.call("status")
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_new_id_cannot_duplicate_experiment_or_partially_register_batch(self):
        self.add(self.a)
        for other in (dict(self.a, operation_id=str(uuid4())), dict(self.a, repeat=2)):
            with self.assertRaises(Fault):
                self.add(self.b, other)
        self.assertEqual(self.call("status")["sequence"], 1)
        self.assertEqual(len(self.call("status")["jobs"]), 1)

    def test_add_and_read_require_exact_bindings(self):
        self.add(self.a)
        changed = queue(self.b)
        changed["pools"]["east"]["node"] = "elsewhere"
        with self.assertRaisesRegex(Fault, "binding_changed"):
            self.call("add", "--queue", self.store(changed))
        with self.assertRaisesRegex(Fault, "binding_changed"):
            self.plan(resources=dict(schema=cq.RESOURCES, pools=changed["pools"]))
        with self.assertRaises(Fault):
            cq.Queue(self.root, ["east"])
        with self.assertRaisesRegex(Fault, "target_mismatch"):
            cq.Queue(self.root, ["east", "east"])
        self.assertEqual(len(list(self.root.iterdir())), 1)

    def test_unknown_fields_and_bad_priority_stop_before_write(self):
        for other in [dict(self.a, command="no"), dict(self.a, versions={})]:
            with self.assertRaises(Fault):
                self.add(other)
        for level in (-1, 10):
            with self.assertRaisesRegex(Fault, "priority"):
                self.add(self.a, level=level)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_one_winner_for_stale_writers_and_restart(self):
        left, right = (cq.Queue(self.root, ["east", "west"]) for _ in range(2))
        left.add(queue(self.a), 0, False, NOW)
        with self.assertRaisesRegex(Fault, "write_reconcile"):
            right.add(queue(self.b), 0, False, NOW)
        with self.assertRaisesRegex(Fault, "changed_read_again"):
            right.report()
        rows = self.call("status")["jobs"]
        self.assertEqual([r["operation_id"] for r in rows], [self.op])
        self.assertEqual(self.add(self.b)["sequence"], 2)

    def test_commit_followed_by_lost_reply_is_readable(self):
        original = planning.persist

        def lost(path, value):
            original(path, value)
            raise OSError("fixture")

        with patch.object(planning, "persist", side_effect=lost):
            with self.assertRaisesRegex(Fault, "write_reconcile"):
                self.add(self.a)
        result = self.call("status", "--operation-id", self.op)
        self.assertEqual(result["jobs"][0]["revision"], 1)
        self.assertEqual(self.add(self.a)["added"], 0)

    def test_incomplete_or_corrupt_history_stays_in_place(self):
        self.add(self.a)
        raw = read_json(self.root / "00000001.json")
        for number, bad in [(2, {}), (2, dict(raw, sequence=2)), (3, raw)]:
            other = fixture() / "gpu-queue"
            other.mkdir(mode=0o700)
            new_json(other / cq.revision(1), raw)
            new_json(other / cq.revision(number), bad)
            with self.assertRaisesRegex(Fault, "history_reconcile"):
                cq.Queue(other, ["east", "west"])
            self.assertEqual(read_json(other / cq.revision(number)), bad)

    def test_concurrent_hold_invalidates_stale_preview(self):
        self.add(self.a)
        prior = cq.Queue(self.root, ["east", "west"])
        self.change("hold", 1)
        with self.assertRaisesRegex(Fault, "changed_read_again"):
            prior.report()

    def test_evidence_overrides_deferral_and_waiting(self):
        self.add(self.a, self.b)
        self.change("hold", 1)
        root = self.home / "gpu-live" / "executions"
        root.parent.mkdir(mode=0o700)
        root.mkdir(mode=0o700)
        new_json(root / (self.op + ".intent.json"), {})
        result = self.plan()["jobs"]
        self.assertEqual([r["state"] for r in result], ["reconcile", "candidate"])
        self.assertEqual(result[0]["original_operation_id"], self.op)
        with self.assertRaisesRegex(Fault, "ledger_reconcile"):
            self.change("resume", 2)

    def test_old_fingerprint_and_incomplete_permit(self):
        self.add(self.a, self.b)
        root = self.home / "gpu-intents"
        root.mkdir(mode=0o700)
        (root / "permits-v2").mkdir(mode=0o700)
        old_id = str(uuid4())
        new_json(root / (gpu.fingerprint(self.a)+".json"),
                 dict(operation_id=old_id, fingerprint=gpu.fingerprint(self.a)))
        new_json(root / "permits-v2" / (planning.experiment(self.b)+".json"), {})
        first, second = self.plan()["jobs"]
        self.assertEqual(first["original_operation_id"], old_id)
        self.assertEqual(second["reason"], "incomplete_ledger")
        self.assertTrue(all(r["state"] == "reconcile" for r in (first, second)))

    def test_versioned_permit_preserves_original_operation(self):
        self.add(self.a)
        old = dict(self.a, operation_id=str(uuid4()))
        row = planning.plan(queue(old), ["east", "west"], [sample("a", device())], NOW)["jobs"][0]
        root = self.home / "gpu-pilot"
        root.mkdir(mode=0o700)
        (root / "permits-v2").mkdir(mode=0o700)
        new_json(root / "permits-v2" / (planning.experiment(old)+".json"),
                 dict(decision=row["decision"], approve_sha256=digest(encoded(row["decision"]))))
        item = self.plan()["jobs"][0]
        self.assertEqual(item["state"], "reconcile")
        self.assertEqual(item["original_operation_id"], old["operation_id"])

    def test_preexisting_record_stops_new_registration(self):
        root = self.home / "gpu-intents"
        root.mkdir(mode=0o700)
        new_json(root / (self.op+".json"), {})
        with self.assertRaisesRegex(Fault, "ledger_reconcile"):
            self.add(self.b, self.a)
        self.assertEqual(len(list(self.root.iterdir())), 0)

    def test_priority_aging_fifo_and_paused_time(self):
        for task in (self.a, self.b):
            task["authorization"]["expires_at"] = NOW+10000
        self.add(self.a)
        self.clock.return_value += 300
        self.change("hold", 1)
        self.clock.return_value += 900
        self.change("resume", 2)
        self.add(self.b, level=1)
        rows = self.call("status")["jobs"]
        self.assertEqual(rows[0]["operation_id"], self.b["operation_id"])
        self.assertEqual(rows[1]["waiting_seconds"], 300)
        self.clock.return_value += 300
        first = self.call("status")["jobs"][0]
        self.assertEqual((first["operation_id"], first["effective_priority"]), (self.op, 1))

    def test_large_head_backfill_and_exact_resource_accounting(self):
        self.a["requires"]["min_free_mib"] = 65536
        self.add(self.a, level=8)
        self.add(self.b, job(3), job(4), job(5))
        rows = self.plan(sample("a", device(), device(), device()), sample("b", device()))["jobs"]
        self.assertEqual([r.get("target") for r in rows], [None, "east", "east", "west", None])
        self.assertEqual(rows[0]["reason"], "no_matching_capacity")

    def test_expiring_job_consumes_nothing(self):
        self.a["authorization"]["expires_at"] = NOW+89
        self.add(self.a, self.b)
        rows = self.plan()["jobs"]
        self.assertEqual([r["state"] for r in rows], ["blocked", "candidate"])

    def test_missing_stale_or_busy_node_does_not_expand_authorization(self):
        self.a["authorization"]["targets"] = ["east"]
        self.add(self.a, self.b)
        west = sample("b", device())
        busy = sample("a", dict(device(), utilization_pct=1, processes=[dict(pid=123)]))
        for docs in ([west], [dict(sample("a", device()), stale=True), west], [busy, west]):
            first, second = self.plan(*docs)["jobs"]
            self.assertEqual(first["state"], "waiting")
            self.assertEqual(second["target"], "west")

    def test_snapshot_identity_and_resources_revalidated(self):
        self.add(self.a)
        card = device()
        with self.assertRaisesRegex(Fault, "duplicate_gpu_identity"):
            self.plan(sample("a", card), sample("b", card))
        pools = queue(self.a)["pools"]
        pools["east"]["observed_at"] = NOW-90
        report = self.plan(resources=dict(schema=cq.RESOURCES, pools=pools))
        self.assertEqual(report["targets"]["east"], "resources_expired")
        self.assertEqual(report["jobs"][0]["state"], "waiting")
        pools["east"]["observed_at"] = NOW+27
        report = self.plan(resources=dict(schema=cq.RESOURCES, pools=pools))
        self.assertEqual(report["targets"]["east"], "resources_future_timestamp")

    def test_private_input_not_copied_to_report_or_queue(self):
        self.add(self.a)
        card = device()
        path = self.root / "00000001.json"
        initial = path.read_bytes()
        report = self.plan(sample("a", card))
        self.assertEqual(path.read_bytes(), initial)
        self.assertNotIn(card["uuid"].encode(), initial + encoded(report))
        for key in ("params", "approve_sha256", "decision", "processes"):
            self.assertNotIn(key.encode(), encoded(report))
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_long_queue_reads_each_device_once(self):
        self.add(*(job(i) for i in range(1024)))
        with patch.object(gpu, "free_mib", wraps=gpu.free_mib) as inspect:
            rows = self.plan(sample("a", device()), sample("b", device()))["jobs"]
        self.assertEqual(len(rows), 1024)
        self.assertEqual(inspect.call_count, 2)
        self.assertEqual(sum(r["state"] == "candidate" for r in rows), 2)
        with self.assertRaisesRegex(Fault, "invalid_queue_batch"):
            self.add(job(1024))
        self.assertEqual(len(list(self.root.iterdir())), 1)

    def test_no_implicit_creation_or_alternate_state(self):
        reg = fixture() / "registry.json"
        new_json(reg, {})
        for extra in ([], ["--state", str(self.home)]):
            args = ["--target", "east", *extra, "gpu-queue-status"]
            with self.assertRaises(Fault):
                cli.route(cli.parser().parse_args(args), reg, args)
        self.assertFalse((reg.parent / "gpu-queue").exists())

    def test_missing_queue_directory_does_not_reclassify_earlier_attempts(self):
        reg = fixture() / "registry.json"
        new_json(reg, {})
        for flags in ([], ["--operation-id", self.op]):
            args = ["--target", "east", "gpu-queue-status", *flags]
            with self.assertRaisesRegex(Fault, "private_queue_directory_required") as caught:
                cli.route(cli.parser().parse_args(args), reg, args)
            row = diagnostics.describe(caught.exception, "gpu-queue-status")
            self.assertEqual(row["stage"], "local_input")
            if flags:
                self.assertEqual(row["operation_id"], self.op)
                self.assertEqual(row["submission_state"], "unknown")
                self.assertEqual(row["next_action"], "reconcile_original_id")
            else:
                self.assertEqual(row["submission_state"], "not_submitted")
                self.assertEqual(row["next_action"], "check_private_queue_directory")
        for action in ("gpu-queue-add", "gpu-queue-bind"):
            row = diagnostics.describe(Fault("queue_write_reconcile"), action)
            self.assertEqual(row["submission_state"], "unknown")
            self.assertEqual(row["next_action"], "reconcile_original_id")
        self.assertFalse((reg.parent / "gpu-queue").exists())

    def test_simultaneous_writers_only_one_commits(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        start = Barrier(2)

        def write(task):
            view = cq.Queue(self.root, ["east", "west"])
            start.wait(timeout=10)
            try:
                view.add(queue(task), 0, False, NOW)
            except Fault as exc:
                self.assertEqual(str(exc), "queue_write_reconcile")
                self.assertEqual(view.seq, 0)
                return None
            return task["operation_id"]

        with ThreadPoolExecutor(max_workers=2) as writers:
            winners = [op for op in writers.map(write, (self.a, self.b)) if op]
        self.assertEqual(len(winners), 1)
        self.assertEqual([r["operation_id"] for r in self.call("status")["jobs"]], winners)

    def record_permit(self):
        # Build a synthetic v2 operation with a separately bound endpoint for local receipt checks.
        from agent_bridge.scheduler import execution
        root = self.home / "gpu-intents"
        root.mkdir(mode=0o700)
        for part in ("permits-v2", "executions"):
            (root / part).mkdir(mode=0o700)
        item = planning.plan(queue(self.a), ["east", "west"], [sample("a", device())], NOW)["jobs"][0]
        d = item["decision"]
        permit = dict(decision=d, approve_sha256=item["approve_sha256"])
        new_json(root / (self.op+".json"), permit)
        new_json(root / (gpu.fingerprint(self.a)+".json"), planning.fence(self.a))
        new_json(root / "permits-v2" / (planning.experiment(self.a)+".json"), permit)
        return root, d, dict(schema=execution.REQUEST, job=self.a, **permit)

    def record_intent(self, root, packet, drift=False):
        (root / "endpoints").mkdir(mode=0o700)
        cfg = dict(node="a", target="east")
        new_json(root / "endpoints" / "east.json", cfg)
        endpoint = "0"*64 if drift else digest(encoded(cfg))
        new_json(root / "executions" / (self.op+".intent.json"), dict(packet=packet, endpoint=endpoint))

    def test_local_permit_intent_receipt_are_distinct_and_never_reschedule(self):
        from agent_bridge.scheduler import execution
        self.add(self.a)
        self.after(self.op)
        root, d, packet = self.record_permit()
        row = self.plan()["jobs"][0]
        self.assertEqual((row["state"], row["evidence"]), ("reconcile", "local_permit"))
        self.record_intent(root, packet)
        self.clock.return_value += 200
        row = self.call("status")["jobs"][0]
        self.assertEqual((row["state"], row["evidence"]), ("reconcile", "execution_unknown"))
        receipt = execution.receipt(d, "not_started", reason="quota")
        new_json(root / "executions" / (self.op+".receipt.json"), receipt)
        row = self.plan()["jobs"][0]
        self.assertEqual((row["state"], row["reported_state"]), ("reconcile", "not_started"))
        self.assertEqual(row["original_target"], "east")
        self.assertEqual(self.plan()["jobs"][1]["reason"], "dependency_pending")

    def test_competing_operation_never_borrows_a_different_experiment(self):
        self.add(self.a)
        ledger = self.home / "gpu-live"
        ledger.mkdir(mode=0o700)
        new_json(ledger / (self.op+".json"),
                 dict(operation_id=self.op, fingerprint=gpu.fingerprint(self.b)))
        row = self.plan()["jobs"][0]
        self.assertEqual((row["state"], row["reason"]), ("reconcile", "incomplete_ledger"))
        self.assertNotIn("reported_state", row)

    def after(self, *ids):
        flags = [arg for op in ids for arg in ("--after", op)]
        return self.call("add", "--queue", self.store(queue(self.b)), *flags)

    def test_deferred_prerequisite_blocks_only_its_dependents(self):
        self.add(self.a, defer=True)
        self.after(self.op)
        self.add(job(3))
        first, second, other = self.plan()["jobs"]
        self.assertEqual(first["state"], "deferred")
        self.assertEqual((second["state"], second["reason"]), ("blocked", "dependency_pending"))
        self.assertEqual((second["first_pending"], second["pending_count"]), (self.op, 1))
        self.assertEqual(other["state"], "candidate")
        self.change("resume", 1)
        self.assertEqual(self.call("status", "--operation-id", self.b["operation_id"])
                         ["jobs"][0]["first_pending"], self.op)

    def test_no_forward_self_duplicate_or_changed_dependency(self):
        self.add(self.a)
        for ids in [(self.b["operation_id"],), (str(uuid4()),), (self.op, self.op)]:
            with self.assertRaisesRegex(Fault, "invalid_queue_dependency"):
                self.after(*ids)
        self.after(self.op)
        with self.assertRaisesRegex(Fault, "operation_conflict"):
            self.add(self.b)
        self.assertEqual(self.call("status")["sequence"], 2)

    def test_only_matching_terminal_success_opens_followup(self):
        from agent_bridge.scheduler import execution as ex
        self.add(self.a)
        self.after(self.op)
        root, d, packet = self.record_permit()
        self.record_intent(root, packet)
        self.assertEqual(self.plan()["jobs"][1]["reason"], "dependency_pending")
        card = dict(uuid=device()["uuid"], minor=0, slot=0, started_at=NOW)
        success = ex.receipt(d, "completed", assignment=card, exit_code=0, result_sha256="f"*64)
        new_json(root / "executions" / (self.op+".receipt.json"), success)
        first, second = self.plan()["jobs"]
        self.assertEqual(first["reported_state"], "completed")
        self.assertEqual(second["state"], "candidate")
        other = self.home / "gpu-pilot"
        other.mkdir(mode=0o700)
        (other / "executions").mkdir(mode=0o700)
        new_json(other / "executions" / (self.op+".intent.json"), {})
        first, second = self.plan()["jobs"]
        self.assertEqual(first["reason"], "multiple_ledgers")
        self.assertEqual(second["state"], "blocked")

    def test_endpoint_drift_never_unlocks_a_dependency(self):
        self.add(self.a)
        self.after(self.op)
        root, _, packet = self.record_permit()
        self.record_intent(root, packet, drift=True)
        first, second = self.plan()["jobs"]
        self.assertEqual(first["reason"], "incomplete_ledger")
        self.assertEqual(second["reason"], "dependency_pending")

    def check_incompatible_success(self):
        from agent_bridge.scheduler import execution as ex
        self.after(self.op)
        root, d, packet = self.record_permit()
        self.record_intent(root, packet)
        card = dict(uuid=device()["uuid"], minor=0, slot=0, started_at=NOW)
        success = ex.receipt(d, "completed", assignment=card, exit_code=0, result_sha256="f"*64)
        new_json(root / "executions" / (self.op+".receipt.json"), success)
        first, second = self.plan()["jobs"]
        self.assertEqual(first["state"], "reconcile")
        self.assertEqual(second["reason"], "dependency_pending")

    def test_single_card_execution_cannot_complete_group(self):
        self.call("add", "--queue", self.store(queue(self.a)), "--gpu-count", "2")
        self.check_incompatible_success()

    def test_other_node_success_cannot_complete_bound_job(self):
        self.add(self.a)
        view = cq.Queue(self.root, ["east", "west"])
        inputs = dict(resources=dict(schema=cq.RESOURCES, pools=queue(self.a)["pools"]),
                      documents=[sample("b", device())])
        view.bind(self.op, "west", view.report(**inputs)["jobs"][0]["placement_sha256"], **inputs)
        self.check_incompatible_success()
        with self.assertRaisesRegex(Fault, "ledger_reconcile"):
            self.change("unbind", 2)

    def test_candidate_window_respects_full_runtime(self):
        self.a["authorization"]["expires_at"] = NOW+95
        self.add(self.a)
        self.assertEqual(self.plan()["jobs"][0]["valid_until"], NOW+5)
        self.clock.return_value += 5
        self.assertEqual(self.plan()["jobs"][0]["state"], "blocked")
