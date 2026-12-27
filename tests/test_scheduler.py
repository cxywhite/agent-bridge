"""Synthetic samples only. Linux lock checks use private test directories."""
import sys
import time
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from uuid import uuid4

from agent_bridge import gpu
from agent_bridge.protocol.core import Fault
from agent_bridge.scheduler import broker, observer, placement, pool, router
from support import fixture


def request(seed=1):
    return dict(id=uuid4().hex, task="trial", params={"seed": seed}, gpu="auto")


def device():
    return dict(index=0, uuid="GPU-" + str(uuid4()), minor=0, process_count=0,
                utilization=0, compute_mode="Default", mig_enabled=False,
                free_bytes=8 * pool.GIB, total_bytes=8 * pool.GIB, used_bytes=0, reserved_bytes=0)


def sample(card):
    return dict(devices=[card], sampled_monotonic=time.monotonic())


class ObserverTests(TestCase):
    def setUp(self):
        self.state = observer.State("lab", "container")
        self.card = dict(index=0, uuid=device()["uuid"], processes=[], errors=[],
                         memory=dict(total=8 * pool.GIB, used=0, free=8 * pool.GIB),
                         utilization_pct=0, mig_mode=0)
        self.row = dict(ok=True, gpus=[self.card], observed_at=1000)

    def test_v2_reservations_are_separate_through_offer_and_pool(self):
        def query(handle, pointer):
            memory = pointer._obj
            self.assertEqual(memory.version, (2 << 24) | 40)
            memory.total = 8 * pool.GIB
            memory.used, memory.reserved = used * gpu.MIB, 604 * gpu.MIB
            memory.free = memory.total - memory.used - memory.reserved
            return 0
        lib = Mock(nvmlDeviceGetMemoryInfo_v2=query)
        for used in (1, 512, 513, 4096):
            mem = self.card["memory"] = observer.device_memory(lib, None)
            self.assertEqual(mem["source"], "nvml_v2")
            self.state.update(self.row, time.monotonic(), 1000, 1)
            snap = self.state.snapshot()
            offer = placement.offer("east", "lab", snap, 1001)
            card = dict(device(), used_bytes=mem["used"], reserved_bytes=mem["reserved"],
                        free_bytes=mem["free"])
            reason = pool.eligible(card, card, request(), sample(card), gpu.MIB)
            self.assertEqual(reason, None if used <= 512 else "memory_in_use")
            self.assertEqual(list(offer["devices"].values()), [8192-604-used if reason is None else 0])
            self.assertEqual(snap["gpus"][0]["state"], reason or "idle_candidate")

    def test_unverified_or_legacy_memory_cannot_infer_reserved_bytes(self):
        with self.assertRaisesRegex(ValueError, "unavailable"):
            observer.device_memory(object(), None)
        for rc, error in [(3, RuntimeError), (0, ValueError)]:
            lib = Mock()
            lib.nvmlDeviceGetMemoryInfo_v2.return_value = rc
            with self.assertRaises(error):
                observer.device_memory(lib, None)
        idle = dict(self.card, state="idle_candidate")
        for mem in (None, dict(total=8*pool.GIB, used=604*gpu.MIB, free=7*pool.GIB),
                    dict(total=8*pool.GIB, used=0, reserved=1, free=8*pool.GIB, source="nvml_v2"),
                    dict(total=8*pool.GIB, used=0, reserved=None, free=8*pool.GIB, source="nvml_v2")):
            self.assertEqual(gpu.free_mib(dict(idle, memory=mem)), 0)
        self.card.update(memory=None, errors=["nvml_v2_memory_unavailable"])
        self.state.update(self.row, time.monotonic(), 1000, 1)
        self.assertEqual(self.state.snapshot()["gpus"][0]["state"], "unknown")

    def test_snapshot_to_bridge_to_pool(self):
        self.state.update(self.row, time.monotonic(), 1000, 1)
        snap = self.state.snapshot()
        self.assertFalse(snap["policy"]["task_dispatch"])
        packet = router.aggregate({"lab": snap}, now=1001)
        op = uuid4()
        queue = dict(schema="bridge-gpu-queue/1",
                     pools={"east": dict(node="lab", tasks=["trial"])},
                     jobs=[dict(operation_id=str(op), task="trial",
                                params=dict(seed=1), min_free_mib=1024)])
        planned = gpu.plan(queue, ["east"], [packet], 1002)["jobs"][0]
        req = planned["request"]
        broker.validate_request(req)
        self.assertEqual(req["id"], op.hex)
        self.assertEqual(req["gpu"], "auto")
        self.assertNotIn("uuid", req)

    def test_unknown_on_probe_failure_and_expiry(self):
        self.assertTrue(self.state.snapshot()["stale"])
        self.state.update(self.row, time.monotonic() - 95, 1000, 1)
        self.assertEqual(self.state.snapshot()["gpus"][0]["state"], "unknown")
        self.state.update(dict(ok=False, gpus=[], error="gap"), time.monotonic(), 1100, 1)
        self.assertTrue(self.state.snapshot()["stale"])

    def test_observation_gap_does_not_mean_gpu_release(self):
        self.card["processes"] = [dict(pid=1, identity="demo", used_memory_bytes=123)]
        self.state.update(self.row, time.monotonic(), 1000, 1)
        self.assertEqual(self.state.snapshot()["gpus"][0]["state"], "occupied")
        self.state.update(dict(ok=False, gpus=[], error="gap"), time.monotonic(), 1001, 1)
        self.assertEqual(self.state.history[-1]["end_reason"], "observation_gap")

    def test_aggregation_does_not_refresh_old_samples(self):
        self.state.update(self.row, time.monotonic(), 1000, 1)
        snap = self.state.snapshot()
        with self.assertRaisesRegex(Fault, "identity_mismatch"):
            router.aggregate({"different": snap}, now=1001)
        rows = router.aggregate({"lab": snap, "other": None}, now=1100)["nodes"]
        self.assertEqual([r["status"] for r in rows], ["stale", "unavailable"])

    def test_read_only_requests(self):
        observer.request_valid(dict(op="snapshot"))
        observer.request_valid(dict(op="wait", epoch="epoch", after=0, timeout=1))
        for req in [dict(op="submit"), dict(op="snapshot", timeout=20),
                    dict(op="wait", epoch="epoch", after=True), dict(op="snapshot", command="x")]:
            with self.assertRaises(ValueError):
                observer.request_valid(req)


class SchedulerTests(TestCase):
    def setUp(self):
        self.card = device()
        self.registry = [dict(uuid=self.card["uuid"], minor=0)]
        self.root = fixture() / "locks"
        self.root.mkdir(mode=0o700)

    def test_fixed_request_and_node_budget(self):
        source = Mock()
        scan = broker.DispatchPass(self.registry, self.root, source)
        for change in (dict(command="x"), dict(gpu="0"), dict(params={"seed": "string"})):
            with self.assertRaises(Fault):
                scan.consider(dict(request(), **change), required_bytes=1)
        self.assertEqual(scan.consider(request(), required_bytes=None)[1]["state"], "not_admitted")
        with self.assertRaises(pool.Rejected):
            scan.consider(request(), required_bytes=0)
        source.assert_not_called()

    def test_previous_fingerprint_or_id_blocks_rescheduling(self):
        req = request()
        scan = broker.DispatchPass(self.registry, self.root, Mock(),
                                   known_ids={req["id"]}, known_fingerprints={gpu.fingerprint(req)})
        for item in [request(), dict(request(2), id=req["id"])]:
            self.assertEqual(scan.consider(item, required_bytes=1)[1]["state"], "reconcile")
        scan.source.assert_not_called()

    def test_held_skips_queries_and_busy_scan_is_shared(self):
        source = Mock(side_effect=lambda: sample(dict(self.card, process_count=1)))
        scan = broker.DispatchPass(self.registry, self.root, source, held={self.card["uuid"]})
        for i in range(80):
            self.assertIsNone(scan.consider(request(i), required_bytes=1)[0])
        source.assert_not_called()
        scan.released(self.card["uuid"])
        for i in range(80):
            self.assertIsNone(scan.consider(request(i), required_bytes=1)[0])
        self.assertEqual(source.call_count, 1)

    def test_completion_precedes_timeout(self):
        proc = Mock()
        proc.poll.return_value = 0
        self.assertEqual(broker.completion_reason(proc, 0, cancelled=True), "exited")
        proc.poll.return_value = None
        self.assertEqual(broker.completion_reason(proc, 0), "timeout")

    def test_smi_parse_and_identity(self):
        xml = f"""<nvidia_smi_log><gpu><uuid>{self.card['uuid']}</uuid>
          <minor_number>0</minor_number><processes/>
          <utilization><gpu_util>0 %</gpu_util></utilization>
          <fb_memory_usage><total>8 GiB</total><reserved>768 MiB</reserved>
          <used>256 MiB</used><free>7 GiB</free></fb_memory_usage>
          <mig_mode><current_mig>Disabled</current_mig></mig_mode>
          <compute_mode>Default</compute_mode></gpu></nvidia_smi_log>"""
        snap = pool.parse_snapshot(xml, 100, 1000)
        card = snap["devices"][0]
        self.assertEqual(card["free_bytes"], 7 * pool.GIB)
        self.assertIsNone(pool.eligible(card, self.registry[0], request(), snap, 1, now=100))
        for change in [dict(minor=1), dict(mig_enabled=True), dict(utilization=None),
                       dict(process_count=None), dict(free_bytes=0)]:
            self.assertIsNotNone(pool.eligible(dict(card, **change), self.registry[0],
                                                request(), snap, 1, now=100))

    def test_unavailable_and_expired_discovery(self):
        scan = broker.DispatchPass(self.registry, self.root, Mock(side_effect=OSError()))
        scan._cache["snapshot"] = dict(sample(self.card), sampled_monotonic=time.monotonic()-10)
        self.assertEqual(scan.consider(request(), required_bytes=1)[1]["reason"], "query_unavailable")

    @skipUnless(sys.platform == "linux", "Linux file locks")
    def test_fresh_recheck_and_release(self):
        busy = dict(self.card, process_count=1)
        source = Mock(side_effect=[sample(self.card), sample(busy)])
        scan = broker.DispatchPass(self.registry, self.root, source)
        self.assertIsNone(scan.consider(request(), required_bytes=1)[0])
        self.assertEqual(source.call_count, 2)
        source = lambda: sample(self.card)
        first = broker.DispatchPass(self.registry, self.root, source)
        other = broker.DispatchPass(self.registry, self.root, source)
        with first.consider(request(), required_bytes=1)[0] as reservation:
            self.assertEqual(reservation.device["uuid"], self.card["uuid"])
            self.assertIsNone(other.consider(request(), required_bytes=1)[0])
        with other.consider(request(), required_bytes=1)[0] as second:
            self.assertEqual(second.device["uuid"], self.card["uuid"])
