"""Synthetic v2 declarations and crash-safe local permits. No GPU or SSH."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from agent_bridge import cli, gpu
from agent_bridge.protocol.core import Fault, encoded, new_json
from agent_bridge.scheduler import planning as v2
from support import fixture
from test_gpu import NOW, device, job as legacy_job, queue as legacy_queue, sample


def versions():
    return dict(code="c1", environment="env1", model="m1", dataset="d1")


def pool(node):
    return dict(node=node, profiles=[dict(task="trial", versions=versions())],
                observed_at=NOW-3, cpu_cores=4, memory_mib=8192)


def job(seed=1):
    return dict(operation_id=str(uuid4()), task="trial", params=dict(seed=seed),
                repeat=0, versions=versions(), preferred="east",
                requires=dict(min_free_mib=2048, cpu_cores=2, memory_mib=4096, runtime_seconds=90),
                authorization=dict(targets=["east", "west"], max_runtime_seconds=100,
                                   expires_at=NOW+600))


def queue(*jobs):
    return dict(schema=v2.QUEUE, pools=dict(east=pool("a"), west=pool("b")), jobs=list(jobs))


class PlanTests(TestCase):
    def setUp(self):
        self.data = queue(job())
        self.job = self.data["jobs"][0]
        self.snaps = [sample("a", device(8192)), sample("b", device(4096))]

    def rows(self):
        result = v2.plan(self.data, ["east", "west"], self.snaps, NOW)
        self.assertFalse(result["submitted"] or result["reservation"])
        return result["jobs"]

    def test_identity_survives_placement_but_not_input_changes(self):
        a = self.rows()[0]
        self.assertEqual(a["target"], "east")
        self.job.update(preferred=None, operation_id=str(uuid4()))
        b = self.rows()[0]
        self.assertEqual(b["target"], "west")
        self.assertEqual(a["experiment_sha256"], b["experiment_sha256"])
        self.assertNotEqual(a["approve_sha256"], b["approve_sha256"])
        for key in v2.VERSIONS:
            changed = deepcopy(self.job)
            changed["versions"][key] += "2"
            self.assertNotEqual(v2.experiment(changed), v2.experiment(self.job))
        for changed in (dict(self.job, repeat=1), dict(self.job, params={"seed": 2})):
            self.assertNotEqual(v2.experiment(changed), v2.experiment(self.job))

    def test_profile_is_an_exact_tuple(self):
        for p in self.data["pools"].values():
            p["profiles"] = [dict(task="trial", versions=dict(versions(), model="m2")),
                             dict(task="trial", versions=dict(versions(), dataset="d2"))]
        self.assertEqual(self.rows()[0]["reason"], "profile_unavailable")

    def test_no_unauthorized_fallback_or_stale_capacity(self):
        self.job["authorization"]["targets"] = ["east"]
        for stamp in (NOW-90, NOW+1):
            self.data["pools"]["east"]["observed_at"] = stamp
            self.assertEqual(self.rows()[0]["state"], "waiting")
        self.data["pools"]["east"]["observed_at"] = NOW
        self.snaps[0]["stale"] = True
        self.assertEqual(self.rows()[0]["state"], "waiting")
        self.job["authorization"]["expires_at"] = NOW
        self.assertEqual(self.rows()[0]["reason"], "authorization_expired")

    def test_cpu_and_ram_are_charged_once_per_job(self):
        self.snaps = [sample("a", device(), device())]
        self.data = queue(job(), job(2), job(3))
        self.data["jobs"][0]["requires"]["cpu_cores"] = 5
        for key, value in (("cpu_cores", 2), ("memory_mib", 4096)):
            self.data["pools"]["east"] = dict(pool("a"), **{key: value})
            self.assertEqual([r["state"] for r in self.rows()], ["waiting", "planned", "waiting"])

    def test_expiry_takes_shortest_deadline(self):
        self.job["authorization"]["expires_at"] = NOW+92
        self.assertEqual(self.rows()[0]["valid_until"], NOW+2)
        self.data["pools"]["east"]["observed_at"] = NOW-89
        self.assertEqual(self.rows()[0]["valid_until"], NOW+1)

    def test_short_authorization_never_spends_the_last_slot_or_host_budget(self):
        self.data = queue(self.job, job(2))
        self.data["pools"]["east"].update(cpu_cores=2, memory_mib=4096)
        self.snaps = [sample("a", device())]
        for left in (30, 89, 90):
            self.job["authorization"]["expires_at"] = NOW + left
            first, second = self.rows()
            self.assertEqual(first["reason"], "authorization_too_short")
            self.assertNotIn("decision", first)
            self.assertEqual(second["target"], "east")
        self.job["authorization"]["expires_at"] = NOW + 91
        first, second = self.rows()
        self.assertEqual(first["decision"]["valid_until"], NOW + 1)
        self.assertEqual(second["state"], "waiting")

    def test_blocks_malformed_jobs_and_duplicate_identities(self):
        for change in (dict(command="x"), dict(preferred="third"), dict(params={"seed": True}),
                       dict(repeat=-1), dict(versions=dict(versions(), code="../foo")),
                       dict(requires=dict(self.job["requires"], runtime_seconds=101))):
            self.data = queue(dict(self.job, **change))
            with self.assertRaises(Fault):
                self.rows()
        self.data = queue(self.job, job())
        with self.assertRaisesRegex(Fault, "duplicate_experiment"):
            self.rows()

    def test_long_queue_only_reads_each_card_once(self):
        self.data = queue(*(job(i) for i in range(1024)))
        with patch.object(gpu, "free_mib", wraps=gpu.free_mib) as inspect:
            rows = self.rows()
        self.assertEqual(inspect.call_count, 2)
        self.assertEqual(sum(r["state"] == "planned" for r in rows), 2)
        self.assertNotIn(b"processes", encoded(rows))


class PermitTests(TestCase):
    def setUp(self):
        self.root = fixture()
        self.registry = self.root / "registry.json"
        new_json(self.registry, {})
        self.ledger = self.root / "gpu-intents"
        self.ledger.mkdir(mode=0o700)
        self.index = self.ledger / "permits-v2"
        self.index.mkdir(mode=0o700)
        self.job = job()
        self.data = queue(self.job)
        self.op = self.job["operation_id"]
        self.snap = sample("a", device())
        new_json(self.root / "queue.json", self.data)
        new_json(self.root / "snap.json", self.snap)
        self.inputs = ["--also-target", "west", "--queue", str(self.root / "queue.json"),
                       "--snapshot", str(self.root / "snap.json")]
        self.route = Mock(return_value=dict(target="east", network=False, client="pinned"))
        clock = patch.object(v2.time, "time", return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.item = self.run_cli("gpu-plan", *self.inputs)["jobs"][0]

    def run_cli(self, command, *args, target="east"):
        argv = ["--target", target, command, *args]
        return gpu.run(cli.parser().parse_args(argv), self.registry, self.route, cli.parser)

    def issue(self, approval=None):
        return self.run_cli("gpu-permit", *self.inputs, "--operation-id", self.op,
                            "--approve-sha256", approval or self.item["approve_sha256"])

    def test_local_only_restarts_and_expiry_never_resubmit(self):
        result = self.issue()
        self.assertEqual(result["state"], "recorded")
        self.assertFalse(result["submitted"])
        self.assertEqual(self.route.call_count, 1)
        self.assertEqual(self.route.call_args.args[0].action, "check")
        self.assertEqual(self.run_cli("gpu-permit-status", "--operation-id", self.op), result)
        with self.assertRaisesRegex(Fault, "permit_mismatch"):
            self.run_cli("gpu-permit-status", "--operation-id", self.op, target="west")
        self.clock.return_value = NOW+200
        self.assertEqual(self.run_cli("gpu-permit-status", "--operation-id", self.op)["state"],
                         "expired")
        with self.assertRaisesRegex(Fault, "permit_unavailable"):
            self.issue()
        self.assertEqual(self.route.call_count, 1)

    def test_legacy_and_v2_do_not_launch_each_other(self):
        with self.assertRaisesRegex(Fault, "v2_delegation_unavailable"):
            self.run_cli("gpu-delegate", *self.inputs, "--context", "demo", "--project", "test",
                         "--task", "demo", "--operation-id", self.op, "--approve-sha256", "0"*64)
        self.route.assert_not_called()
        self.issue()
        old = gpu.plan(legacy_queue(legacy_job()), ["east"], [sample("lab", device())],
                       NOW, self.ledger)
        self.assertEqual(old["jobs"][0]["state"], "reconcile")
        for changed, expected in ((job(), "reconcile"), (dict(job(), repeat=2), "planned")):
            plan = v2.plan(queue(changed), ["east", "west"], [self.snap], NOW, self.ledger)
            self.assertEqual(plan["jobs"][0]["state"], expected)

    def test_old_ledger_blocks_new_versions(self):
        new_json(self.ledger / (gpu.fingerprint(self.job)+".json"), {"target": "east"})
        row = self.run_cli("gpu-plan", *self.inputs)["jobs"][0]
        self.assertEqual(row["reason"], "legacy_intent_exists")

    def test_no_writes_without_approval_or_binding(self):
        with self.assertRaisesRegex(Fault, "gpu_review_changed"):
            self.issue("0"*64)
        self.route.return_value["target"] = "west"
        with self.assertRaisesRegex(Fault, "gpu_pair_mismatch"):
            self.issue()
        self.assertEqual(list(self.ledger.iterdir()), [self.index])

    def test_same_plan_cannot_overwrite_a_concurrent_claim(self):
        self.issue()
        args = cli.parser().parse_args(["--target", "east", "gpu-permit", *self.inputs,
                                       "--operation-id", self.op, "--approve-sha256",
                                       self.item["approve_sha256"]])
        with self.assertRaisesRegex(Fault, "permit_write_reconcile"):
            v2.issue(args, self.ledger, {"jobs": [self.item]}, self.route, cli.parser, self.registry)
        self.assertEqual(v2.status(self.ledger, "east", self.op)["state"], "recorded")

    def test_partial_write_cannot_pass_as_a_permit(self):
        def partial(path, value):
            if path.name == self.op + ".json":
                raise OSError("synthetic")
            new_json(path, value)
        with patch.object(v2, "persist", side_effect=partial):
            with self.assertRaisesRegex(Fault, "permit_write_reconcile"):
                self.issue()
        with self.assertRaisesRegex(Fault, "incomplete_permit"):
            self.run_cli("gpu-permit-status", "--operation-id", self.op)
        row = v2.plan(queue(job()), ["east", "west"], [self.snap], NOW, self.ledger)["jobs"][0]
        self.assertEqual(row["state"], "reconcile")
        self.assertEqual(row["original_operation_id"], self.op)
        with self.assertRaisesRegex(Fault, "permit_unavailable"):
            self.issue()
