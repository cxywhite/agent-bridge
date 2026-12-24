"""Synthetic transport; never connects to real nodes."""
from threading import Barrier, local
from unittest import TestCase
from unittest.mock import patch

from agent_bridge import cli, gpu
from agent_bridge.protocol.core import Fault, new_json
from agent_bridge.scheduler import dispatch, readiness
from support import fixture
from test_gpu import NOW, device, sample


def response(target="east"):
    free = dict(index=0, used_mib=1, free_mib=24000, utilization=0, reason="candidate")
    idle_busy = dict(free, index=1, used_mib=9000, reason="memory_in_use")
    return dict(target=target, node="node"+target, checks=[[free, idle_busy], [free, idle_busy]],
                candidates=1, stable=[0], cards=2, minimum=2048, remote_clock=1700000000000,
                approved=False, submitted=False, reserved=False)


class ReadinessTests(TestCase):
    def test_pinned_two_target_cli_no_compute(self):
        registry = fixture() / "registry.json"
        new_json(registry, {})
        flags = ["--target", "east", "gpu-readiness", "--also-target", "west", "--gpu-count", "2"]
        args = cli.parser().parse_args(flags)
        def binding(ledger, target, reg):
            return dict(node="node"+target), target
        def call(cfg, cid, verb, packet):
            self.assertEqual((verb, packet), ("readiness", dict(cards=2, minimum=2048)))
            return response(cid)
        def check(args, reg, argv):
            self.assertEqual(args.action, "check")
            return dict(target=args.target, network=False)
        with patch.object(dispatch, "endpoint", side_effect=binding), \
                patch.object(dispatch, "exchange", side_effect=call):
            result = readiness.run(args, registry, check, cli.parser)
        self.assertFalse(result["submitted"] or result["runnable"] or result["permit_issued"])
        for row in result["observations"].values():
            self.assertEqual(row["observed"], [0])
            self.assertEqual(row["observed_group"], [])

    def test_manifest_order_must_not_change(self):
        compile(dispatch.BOOT, "<pinned-dispatch>", "exec")
        row = response()
        row["checks"][1].reverse()
        with self.assertRaisesRegex(Fault, "inventory_changed"):
            readiness.inspect(row, "east", "nodeeast", 2, 2048)

    def test_mismatch_and_changed_load(self):
        for change in (dict(approved=True), dict(target="west"), dict(stable=[0, 1]), dict(cards=True)):
            with self.assertRaises(Fault):
                readiness.inspect(dict(response(), **change), "east", "nodeeast", 2, 2048)
        row = response()
        row["checks"][1][0] = dict(row["checks"][1][0], reason="device_busy")
        with self.assertRaises(Fault):
            readiness.inspect(row, "east", "nodeeast", 2, 2048)
        row.update(candidates=0, stable=[])
        self.assertEqual(readiness.inspect(row, "east", "nodeeast", 2, 2048)["observed"], [])


class DiscoveryTests(TestCase):
    def setUp(self):
        self.root = fixture()
        self.registry = self.root / "registry.json"
        new_json(self.registry, {})
        for target in ("east", "west"):
            path = self.root / "gpu-live" / "endpoints" / (target + ".json")
            path.parent.mkdir(parents=True, exist_ok=True)
            new_json(path, {})

    def binding(self, root, target, registry):
        return dict(node="node"+target, target=target), target

    def check(self, args, registry, command):
        self.assertEqual(command, ["--target", args.target, "check"])
        return dict(client="pinned", target=args.target, network=False)

    def discover(self, *flags, exchange=None, binding=None, clock=None):
        args = cli.parser().parse_args(["--target", "east", "gpu-preflight", "--gpu-count", "2", *flags])
        with patch.object(dispatch, "endpoint", side_effect=binding or self.binding), \
                patch.object(dispatch, "exchange", side_effect=exchange) as send, \
                patch.object(readiness.time, "time", return_value=NOW), \
                patch.object(readiness.time, "monotonic", side_effect=clock, return_value=10):
            result = gpu.run(args, self.registry, self.check, cli.parser)
        if exchange is None:
            send.assert_not_called()
        self.assertFalse(any(result[k] for k in ("submitted", "permit_issued", "runnable", "reservation",
                                                 "automatic_retry")))
        for row in result["observations"].values():
            self.assertFalse(row["can_submit"])
        return result["observations"]

    def test_local_discovery_and_missing_endpoint_do_not_call_transport(self):
        rows = self.discover("--also-target", "other")
        self.assertEqual(rows["other"]["state"], "not_configured")
        self.assertEqual(rows["east"]["query"], "gpu-readiness")
        for row in rows.values():
            self.assertIsNone(row["inventory"])
            self.assertIsNone(row["group_available"])

    def test_inspection_is_not_a_group_grant_and_expires_during_batch_wait(self):
        from agent_bridge.scheduler import field
        sample=dict(gpu=dict(state='observed',reason='sampled',observed_at=NOW,
                             fresh_for_decision=True,devices=[{}]),resources={})
        flags=('--observe','--inspection-batch','20260101-read','--inspection-sha256','a'*64)
        with patch.object(field,'request',return_value=sample):
            rows=self.discover(*flags)
            self.assertEqual(rows['east']['inventory'],1)
            self.assertIsNone(rows['east']['candidates'])
            self.assertIsNone(rows['east']['group_available'])
            self.assertEqual(rows['east']['sampled_clock'], 'node')
            self.assertEqual(rows['east']['valid_clock'], 'client')
            self.assertEqual(rows['east']['query_ms'], 0)
        with patch.object(field,'request',return_value=sample):
            rows=self.discover(*flags,clock=[10,10,16])
            self.assertEqual(rows['east']['reason'],'expired')
            self.assertFalse(rows['east']['gpu']['fresh_for_decision'])
            self.assertEqual(rows['east']['gpu']['sample_age_upper_ms'], 6000)

    def test_inspection_failure_preserves_bounded_reason_and_selected_source(self):
        from agent_bridge.scheduler import field
        flags=('--observe','--inspection-batch','20260101-read','--inspection-sha256','a'*64)
        for error, state, reason in (
                (Fault('connection_closed'), 'unobservable', 'connection_closed'),
                (TimeoutError('PRIVATE'), 'unobservable', 'timeout'),
                (Fault('remote_policy_denied'), 'forbidden', 'remote_policy_denied'),
                (Fault('PRIVATE'), 'unobservable', 'observation_unverified')):
            with patch.object(field, 'request', side_effect=error):
                row=self.discover(*flags)['east']
            self.assertEqual((row['state'], row['reason']), (state, reason))
            self.assertEqual(row['source'], 'approved_inspection')
            self.assertIsNone(row['inventory'])
            self.assertNotIn('PRIVATE', str(row))

    def test_mixed_live_results_and_unknown_counts(self):
        def exchange(cfg, cid, verb, packet):
            self.assertEqual(verb, "readiness")
            if cid == "west":
                raise TimeoutError("PRIVATE")
            return response(cid)
        rows = self.discover("--observe", "--also-target", "other", "--also-target", "west", exchange=exchange)
        self.assertEqual(rows["east"]["inventory"], 2)
        self.assertEqual(rows["east"]["candidates"], 1)
        self.assertFalse(rows["east"]["group_available"])
        self.assertEqual(rows["other"]["state"], "not_configured")
        self.assertEqual(rows["west"]["state"], "unobservable")
        self.assertIsNone(rows["west"]["candidates"])
        self.assertNotIn("PRIVATE", str(rows))

    def test_default_observation_reports_bounded_ssh_signals(self):
        for signal, expected in [('ssh_maxstartups','ssh_maxstartups'),('PRIVATE','connection_closed')]:
            failure=ConnectionError('PRIVATE')
            failure.transport_code=signal
            row=self.discover('--observe',exchange=failure)['east']
            self.assertEqual(row['reason'],expected)
            self.assertIsNone(row['candidates'])

    def test_denied_and_duplicate_endpoints_never_fall_back(self):
        denied = self.discover("--observe", binding=PermissionError("PRIVATE"))
        self.assertEqual(denied["east"]["state"], "forbidden")
        rows = self.discover("--observe", "--also-target", "west",
                             binding=lambda *args: (self.binding(*args)[0], "same"))
        self.assertEqual({r["reason"] for r in rows.values()}, {"duplicate_binding"})

    def concurrent_pair(self, east, west):
        # Both requests must enter the transport before either can finish.
        together = Barrier(2, timeout=3)
        clock = local()
        clock.now = max(east, west)

        def exchange(cfg, cid, verb, packet):
            self.assertEqual((verb, packet), ("readiness", dict(cards=2, minimum=2048)))
            together.wait()
            clock.now = east if cid == "east" else west
            return response(cid)

        return self.discover("--observe", "--also-target", "west", "--also-target", "other",
                             "--also-target", "missing", exchange=exchange,
                             clock=lambda: getattr(clock, "now", 0))

    def test_four_targets_overlap_without_extending_lifetime(self):
        rows = self.concurrent_pair(3.75, 4)
        self.assertEqual(list(rows), ["east", "west", "other", "missing"])
        for target in ("east", "west"):
            self.assertEqual(rows[target]["candidates"], 1)
            self.assertEqual(rows[target]["valid_until"], NOW + 5)
        self.assertEqual(rows["east"]["wait_for_batch_ms"], 250)
        self.assertEqual(rows["east"]["query_ms"], 3750)
        for target in ("other", "missing"):
            self.assertEqual(rows[target]["state"], "not_configured")

    def test_slow_peer_explains_expiry_and_withholds_capacity(self):
        rows = self.concurrent_pair(1, 5)
        self.assertEqual(rows["east"]["expired_during"], "batch_wait")
        self.assertEqual(rows["east"]["wait_for_batch_ms"], 4000)
        self.assertEqual(rows["west"]["expired_during"], "query")
        for target in ("east", "west"):
            row = rows[target]
            self.assertEqual((row["state"], row["reason"]), ("unknown", "expired"))
            for key in ("inventory", "candidates", "group_available"):
                self.assertIsNone(row[key])
            self.assertFalse({"deadline", "finished"} & row.keys())

    def test_concurrency_is_bounded_and_each_target_is_queried_once(self):
        targets = ["east", "west", "north", "south", "center"]
        for target in targets[2:]:
            new_json(self.root / "gpu-live" / "endpoints" / (target + ".json"), {})
        flags = [part for target in targets[1:] for part in ("--also-target", target)]
        calls = []

        def exchange(cfg, cid, *_):
            calls.append(cid)
            return response(cid)

        with patch.object(readiness, "ThreadPoolExecutor", wraps=readiness.ThreadPoolExecutor) as workers:
            rows = self.discover("--observe", *flags, exchange=exchange)
        workers.assert_called_once_with(max_workers=4)
        self.assertCountEqual(calls, targets)
        self.assertEqual(list(rows), targets)

    def test_unknown_activity(self):
        row = response()
        row["checks"][0][1]["reason"] = "activity_unknown"
        result = self.discover("--observe", exchange=lambda *_: row)
        self.assertIsNone(result["east"]["candidates"])

    def test_observer_visibility_busy_and_idle(self):
        card = device()
        busy = dict(card, processes=[dict(name="PRIVATE")], state="occupied")
        for index, (snap, state, inventory, available) in enumerate([
            (sample("nodeeast"), "unobservable", None, None),
            (dict(sample("nodeeast"), scope="host"), "supported", 0, False),
            (dict(sample("nodeeast", card), stale=True), "unknown", None, None),
            (sample("nodeeast", dict(card, memory={})), "unobservable", None, None),
            (sample("nodeeast", busy), "supported", 1, False),
            (sample("nodeeast", card, device()), "supported", 2, True),
            (sample("nodewest", card), "unobservable", None, None),
        ]):
            path = self.root / f"snapshot{index}.json"
            new_json(path, snap)
            row = self.discover("--snapshot", str(path))["east"]
            self.assertEqual((row["state"], row["inventory"], row["group_available"]),
                             (state, inventory, available))
            self.assertNotIn("PRIVATE", str(row))
            self.assertNotIn(card["uuid"], str(row))
