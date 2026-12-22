"""No CUDA, network, real device, or real operation is needed for these tests."""
from copy import deepcopy
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
import time
from uuid import uuid4

from agent_bridge import cli, gpu
from agent_bridge.protocol.core import Fault, new_json
from agent_bridge.scheduler import dispatch, live, planning, pool
from support import fixture

MIB = gpu.MIB


def device(used=0):
    return dict(uuid="GPU-"+str(uuid4()), index=0, minor=0, free_bytes=(49140-604-used)*MIB,
                used_bytes=used*MIB, total_bytes=49140*MIB, reserved_bytes=604*MIB,
                compute_mode="Default", mig_enabled=False, utilization=0, process_count=0)


def snapshot(card):
    return dict(devices=[card], errors=[], sampled_monotonic=time.monotonic())


def declaration():
    now = int(time.time())
    job = dict(task=live.TASK, operation_id=str(uuid4()), params={"seed": 37}, preferred="east",
               repeat=0, requires=live.BUDGET, versions=live.VERSIONS,
               authorization=dict(targets=["east"], expires_at=now+300, max_runtime_seconds=10))
    resources = dict(node="test", profiles=[dict(task=live.TASK, versions=live.VERSIONS)],
                     observed_at=now-2, cpu_cores=1, memory_mib=1024)
    return dict(schema=planning.QUEUE, pools={"east": resources}, jobs=[job])


class DeviceTests(TestCase):
    def verdict(self, card):
        return pool.eligible(card, card, {"gpu": "auto"}, snapshot(card), MIB)

    def test_invisible_process_with_vram_in_use(self):
        for used in (513, 3220, 46352):
            self.assertEqual(self.verdict(device(used)), "memory_in_use")
        self.assertIsNone(self.verdict(device(512)))

    def test_incomplete_memory_is_not_idle(self):
        for changes in [dict(used_bytes=None), dict(reserved_bytes=True), dict(free_bytes=-1),
                        dict(total_bytes=2**60), dict(used_bytes=900*MIB)]:
            self.assertEqual(self.verdict(dict(device(), **changes)), "memory_unknown")

    def test_all_busy_never_opens_a_lock(self):
        card = device(8000)
        with patch.object(pool, "safe_dir") as locks:
            held, report = pool.reserve(dict(gpu="auto"), [card], Path.cwd(), required_bytes=1,
                                        source=lambda: snapshot(card))
        self.assertIsNone(held)
        self.assertEqual(report["devices"][card["uuid"]], "memory_in_use")
        locks.assert_not_called()

    def test_wrong_minor_or_inventory_stops(self):
        card = device()
        cfg = dict(smi_sha256="fake", devices=[dict(card, minor=2)])
        with patch.object(live, "check_file"), patch.object(pool, "read_snapshot", return_value=snapshot(card)):
            with self.assertRaisesRegex(Fault, "device_changed"):
                live.sample(cfg)
            cfg["devices"] = []
            with self.assertRaisesRegex(Fault, "inventory_changed"):
                live.sample(cfg)


class LiveTests(TestCase):
    def setUp(self):
        self.root = fixture()
        self.ledger = self.root / "gpu-live"
        self.ledger.mkdir(mode=0o700)
        self.queue = declaration()
        self.job = self.queue["jobs"][0]
        self.card = device()
        self.cfg = dict(target="east", node="test", schema=live.SCHEMA, devices=[self.card])
        self.route = Mock(return_value=dict(network=False, target="east"))

    def inspect(self, card=None, approved=False):
        with patch.object(live, "sample", return_value=snapshot(card or self.card)), \
             patch.object(live, "headroom", return_value=True), \
             patch.object(live, "authorization", return_value=9999999999 if approved else 0):
            return live.inspect(self.root, self.cfg, self.job)

    def test_free_card_no_grant_cannot_start_or_lock(self):
        self.assertEqual(self.inspect()["state"], "approval_required")
        with patch.object(live, "sample") as read, patch.object(pool, "reserve") as reserve, \
             patch.object(live, "run_check") as worker:
            with self.assertRaisesRegex(Fault, "pool_approval_required"):
                live.handle(self.root, self.cfg, "submit", {"job": self.job})
            read.assert_not_called()
            reserve.assert_not_called()
            worker.assert_not_called()
        self.assertFalse((self.root / "state").exists())

    def test_no_raw_identity_in_status(self):
        status = self.inspect(dict(self.card, process_count=1))
        self.assertEqual(status["state"], "waiting_for_gpu")
        self.assertNotIn(self.card["uuid"], str(status))
        self.assertNotIn("process_count", str(status))
        self.assertFalse(status["automatic_retry"] or status["submitted"] or status["reserved"])

    def test_fixed_task_and_budget(self):
        for change in (dict(task="other"), dict(params={"seed": 1, "case": 0}), dict(command="x"),
                       dict(requires=dict(live.BUDGET, runtime_seconds=11))):
            with self.assertRaises(Fault):
                live.workload(dict(self.job, **change), "east")

    def test_status_rejects_cross_node_and_invented_grants(self):
        for change in (dict(target="west"), dict(node="other"), dict(task_approved=False),
                       dict(automatic_retry=True), dict(submitted=True)):
            row = dict(self.inspect(approved=True), **change)
            with patch.object(dispatch, "endpoint", return_value=(self.cfg, "demo")), \
                 patch.object(dispatch, "exchange", return_value=row):
                with self.assertRaises(Fault):
                    live.probe(self.ledger, self.root/"registry.json", "east", self.route, cli.parser, self.job)

    def plan(self, status, action="gpu-plan", extra=()):
        args = ["--target", "east", action, "--pool", "--queue", str(self.root/"job.json"), *extra]
        if action == "gpu-permit":
            args += ["--operation-id", self.job["operation_id"], "--approve-sha256", "a"*64]
        with patch.object(dispatch, "endpoint", return_value=(self.cfg, "demo")), \
             patch.object(dispatch, "exchange", return_value=status):
            return gpu.run(cli.parser().parse_args(args), self.root/"registry.json", self.route, cli.parser)

    def test_fresh_approved_capacity_has_stable_review_digest(self):
        new_json(self.root/"job.json", self.queue)
        status = self.inspect(approved=True)
        first, second = (self.plan(status)["jobs"][0] for _ in range(2))
        self.assertEqual(first, second)
        self.assertEqual(first["state"], "planned")
        self.assertEqual(first["valid_until"], self.queue["pools"]["east"]["observed_at"]+90)

    def test_busy_and_unapproved_cannot_issue(self):
        new_json(self.root/"job.json", self.queue)
        for status in (self.inspect(dict(device(5000), uuid=self.card["uuid"])), self.inspect()):
            result = self.plan(status)
            self.assertEqual(result["jobs"][0]["state"], "waiting")
            with self.assertRaisesRegex(Fault, "pool_approval_required"):
                self.plan(status, action="gpu-permit")
        self.assertEqual(list(self.ledger.iterdir()), [])

    def test_no_snapshot_substitution_or_other_target(self):
        new_json(self.root/"job.json", self.queue)
        for extra in [("--snapshot", "fake.json"), ("--also-target", "west")]:
            with self.assertRaisesRegex(Fault, "single_live_pool_required"):
                self.plan(self.inspect(), extra=extra)

    def test_deterministic_output_bound_to_input(self):
        changed = deepcopy(self.job)
        changed["params"]["seed"] += 1
        self.assertEqual(len(live.payload(self.job)), 4096)
        self.assertNotEqual(live.payload(self.job), live.payload(changed))

    def test_driver_roundtrip_with_memory_only_stand_in(self):
        import ctypes
        from uuid import UUID
        data = live.payload(self.job)
        card = self.card["uuid"]
        api = Mock()
        memory = ctypes.create_string_buffer(4096)

        def put(ptr, n):
            ptr._obj.value = n
            return 0

        api.cuInit.return_value = 0
        api.cuDeviceGetCount.side_effect = lambda p: put(p, 1)
        api.cuDeviceGet.side_effect = lambda p, i: put(p, 0)
        api.cuDeviceGetUuid.side_effect = lambda p, d: (ctypes.memmove(p, UUID(card[4:]).bytes, 16), 0)[1]
        api.cuDevicePrimaryCtxRetain.side_effect = lambda p, d: put(p, 1)
        api.cuCtxSetCurrent.return_value = 0
        api.cuMemAlloc_v2.side_effect = lambda p, n: put(p, 1)
        api.cuMemcpyHtoD_v2.side_effect = lambda p, b, n: (ctypes.memmove(memory, b, n.value), 0)[1]
        api.cuMemcpyDtoH_v2.side_effect = lambda b, p, n: (ctypes.memmove(b, memory, n.value), 0)[1]
        with patch.object(ctypes, "CDLL", return_value=api), patch.object(live.os, "environ", {}):
            with self.assertRaisesRegex(Fault, "cuda_device_mismatch"):
                live.driver_roundtrip(device()["uuid"], data)
            api.cuDevicePrimaryCtxRetain.assert_not_called()
            self.assertEqual(live.driver_roundtrip(card, data), live.digest(data))
            api.cuMemcpyDtoH_v2.side_effect = lambda *a: 0
            with self.assertRaisesRegex(Fault, "cuda_payload_mismatch"):
                live.driver_roundtrip(card, data)

    def test_report_and_queue_must_agree_on_node(self):
        self.queue["pools"]["east"]["node"] = "elsewhere"
        new_json(self.root/"job.json", self.queue)
        with self.assertRaisesRegex(Fault, "wrong_pool_declaration"):
            self.plan(self.inspect(approved=True))

    def test_submission_cannot_start_without_node_grant_even_with_local_permit(self):
        path = self.root / "job.json"
        new_json(path, self.queue)
        row = self.plan(self.inspect(approved=True))["jobs"][0]
        argv = ["--target", "east", "gpu-execute", "--pool", "--queue", str(path),
                "--operation-id", self.job["operation_id"], "--approve-sha256", row["approve_sha256"]]
        permit = dict(state="recorded", decision=row["decision"], approve_sha256=row["approve_sha256"])
        with patch.object(planning, "status", return_value=permit), \
             patch.object(dispatch, "endpoint", return_value=(self.cfg, "demo")), \
             patch.object(dispatch, "exchange", return_value=self.inspect()) as send:
            with self.assertRaisesRegex(Fault, "live_pool_unavailable"):
                gpu.run(cli.parser().parse_args(argv), self.root/"registry.json", self.route, cli.parser)
            send.assert_called_once_with(self.cfg, "demo", "capacity", self.job)
        self.assertEqual(list(self.ledger.iterdir()), [])

    def test_grant_binds_exact_job_release_and_deadline(self):
        from agent_bridge.scheduler.execution import checksum
        path = Mock()
        path.lstat.return_value = Mock(st_mode=0o100600, st_uid=0)
        expires = self.job["authorization"]["expires_at"]
        grant = dict(operation_id=self.job["operation_id"], target="east", expires_at=expires,
                     task_sha256=checksum(self.job), release_sha256=checksum(self.cfg))
        with patch.object(live, "safe_path", return_value=path), \
             patch.object(gpu, "load", return_value=grant), \
             patch.object(time, "time", return_value=expires-10) as clock:
            self.assertEqual(live.authorization(self.root, self.cfg, self.job), expires)
            for cfg, job in [(dict(self.cfg, node="other"), self.job),
                             (self.cfg, dict(self.job, params={"seed": 4}))]:
                with self.assertRaisesRegex(Fault, "pool_approval_mismatch"):
                    live.authorization(self.root, cfg, job)
            clock.return_value += 1
            self.assertEqual(live.authorization(self.root, self.cfg, self.job), 0)
            path.lstat.return_value.st_mode = 0o100644
            with self.assertRaisesRegex(Fault, "invalid_approval_file"):
                live.authorization(self.root, self.cfg, self.job)

    def test_lost_pool_reply_recovered_after_grant_ends(self):
        from contextlib import nullcontext
        import os
        from agent_bridge.scheduler import execution
        path = self.root / "job.json"
        registry = self.root / "registry.json"
        new_json(path, self.queue)
        new_json(registry, {})
        for folder in ("executions", "permits-v2"):
            (self.ledger / folder).mkdir(mode=0o700)
        node = self.root / "node"
        for folder in ("operations", "claims", "locks", "slots/0"):
            (node / "state" / folder).mkdir(mode=0o700, parents=True)

        def run(action, *args):
            argv = ["--target", "east", action, "--pool", *args]
            return gpu.run(cli.parser().parse_args(argv), registry, self.route, cli.parser)

        def exchange(cfg, cid, verb, packet):
            result = live.handle(node, cfg, verb, packet)
            if verb == "submit":
                self.assertEqual(result["state"], "completed")
                raise TimeoutError
            return result

        end = self.job["authorization"]["expires_at"]
        expected = live.digest(live.payload(self.job))
        held = Mock(device=self.card)
        held.__enter__ = Mock(return_value=held)
        held.__exit__ = Mock(return_value=False)
        # Supply a fresh closable descriptor for each simulated directory check.
        with patch.object(dispatch, "endpoint", return_value=(self.cfg, "demo")), \
             patch.object(dispatch, "exchange", side_effect=exchange) as transport, \
             patch.object(live, "authorization", return_value=end) as grant, \
             patch.object(live, "sample", return_value=snapshot(self.card)), \
             patch.object(live, "headroom", return_value=True), \
             patch.object(pool, "safe_dir", side_effect=lambda _: os.open(path, os.O_RDONLY)), \
             patch.object(execution, "sync_dir"), \
             patch.object(execution, "locked", return_value=nullcontext(True)), \
             patch.object(pool, "reserve", return_value=(held, {})) as reserve, \
             patch.object(live, "run_check", return_value=("completed", 0, expected)) as worker:
            row = run("gpu-plan", "--queue", str(path))["jobs"][0]
            op = ["--operation-id", self.job["operation_id"]]
            reviewed = [*op, "--queue", str(path), "--approve-sha256", row["approve_sha256"]]
            self.assertEqual(run("gpu-permit", *reviewed)["state"], "recorded")
            with self.assertRaisesRegex(Fault, "execution_unknown"):
                run("gpu-execute", *reviewed)
            with self.assertRaisesRegex(Fault, "execution_exists"):
                run("gpu-execute", *reviewed)
            grant.return_value = 0
            with patch.object(time, "time", return_value=end+1):
                reply = run("gpu-execution-status", *op)
                self.assertEqual(reply["state"], "completed")
                self.assertEqual(reply["result_sha256"], expected)
                self.assertEqual(run("gpu-execution-status", *op), reply)
            self.assertEqual([c.args[2] for c in transport.call_args_list],
                             ["capacity", "capacity", "capacity", "submit", "query", "query"])
            reserve.assert_called_once()
            held.__enter__.assert_called_once()
            held.__exit__.assert_called_once()
            worker.assert_called_once()
