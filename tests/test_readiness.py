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
    def test_device_view_distinguishes_absent_and_denied_without_opening_devices(self):
        import stat
        from types import SimpleNamespace
        def fake(path):
            if path in ("/dev/nvidiactl", "/dev/nvidia3"):
                return SimpleNamespace(st_mode=stat.S_IFCHR)
            raise FileNotFoundError()
        context = dict(stat=stat, os=SimpleNamespace(lstat=fake))
        exec(dispatch.DEVICE_VIEW, context)
        view = context["device_view"]
        self.assertEqual(view(), dict(control=True, numbered_devices=1, index_limit=32))
        def absent(path):
            if path == "/dev/nvidiactl":
                raise PermissionError()
            raise FileNotFoundError()
        context["os"].lstat = absent
        self.assertEqual(view(), dict(control=None, numbered_devices=0, index_limit=32))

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

    def binding(self, root, target, registry, allow_inspection):
        self.assertTrue(allow_inspection)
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

    def test_observer_only_discovers_and_never_claims_capacity(self):
        from agent_bridge.scheduler import field
        def limited(*args):
            cfg, cid = self.binding(*args)
            return dict(cfg, scope="inspection_only", batch="20260101-read", pin="a"*64), cid
        self.assertEqual(self.discover(binding=limited)["east"]["query"], "gpu-inspect")
        sample = dict(gpu=dict(state="observed", reason="sampled", observed_at=NOW,
                               fresh_for_decision=True, devices=[{}, {}]), resources={})
        with patch.object(field, "request", return_value=sample) as request:
            row = self.discover("--observe", binding=limited)["east"]
            self.assertEqual(request.call_args.args[1:], ("20260101-read", "observe"))
            self.assertEqual(row["inventory"], 2)
            self.assertIsNone(row["group_available"])
            self.assertIsNone(row["candidates"])
            wrong = self.discover("--observe", "--inspection-batch", "20260101-read",
                                  "--inspection-sha256", "b"*64, binding=limited)["east"]
            self.assertEqual(wrong["reason"], "inspection_binding_changed")
            request.assert_called_once()

    def test_observer_only_rejects_execution_before_transport(self):
        compile(dispatch.OBSERVE_ONLY, "<inspection>", "exec")
        cfg = dict(target="east", node="nodeeast", scope="inspection_only",
                   batch="20260101-read", pin="a"*64)
        with patch.object(dispatch.maintenance, "invoke") as send:
            for verb, mode in (("submit", "observe"), ("phase9", "launch"), ("phase9", "stage"),
                               ("phase9", "prepare"), ("readiness", "observe")):
                with self.assertRaisesRegex(Fault, "inspection_only_endpoint"):
                    dispatch.exchange(cfg, "id", verb, dict(mode=mode))
            with self.assertRaisesRegex(Fault, "inspection_binding_changed"):
                dispatch.exchange(cfg, "id", "phase9", dict(cfg, mode="observe", target="west"))
            send.assert_not_called()

    def test_execution_endpoint_cannot_open_an_observer_registration(self):
        with patch.object(dispatch.sys, "platform", "win32"), \
                patch.object(gpu, "load", return_value={"scope": "inspection_only"}), \
                patch.object(dispatch, "read_json") as routes:
            with self.assertRaisesRegex(Fault, "inspection_only_endpoint"):
                dispatch.endpoint(self.root, "east", self.registry)
            routes.assert_not_called()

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

    def test_stream_delivers_fast_node_before_slow_peer(self):
        from threading import Event
        sent = Event()
        def exchange(cfg, cid, *_):
            if cid == "east":
                self.assertTrue(sent.wait(3))
            return response(cid)
        def emit(target, row, count):
            if target == "west":
                sent.set()
        with patch.object(readiness,"emit_sample",side_effect=emit) as events:
            rows = self.discover("--observe","--as-ready","--also-target","west",exchange=exchange)
        self.assertEqual([c.args[0] for c in events.call_args_list],["west","east"])
        self.assertEqual(list(rows),["east","west"])
        with self.assertRaisesRegex(Fault,"stream_requires_observation"):
            self.discover("--as-ready")

    def test_stream_suppresses_expired_capacity(self):
        import io, json
        row = dict(source="approved_maintenance_receipt", state="supported", reason="observed",
                   sampled_at=NOW, valid_until=NOW+1,
                   deadline=2, candidates=2, inventory=3)
        stream = io.BytesIO()
        with patch.object(readiness.sys,"stdout") as out, patch.object(readiness.time,"time",return_value=NOW), \
                patch.object(readiness.time,"monotonic",return_value=2):
            out.buffer = stream
            readiness.emit_sample("east", row, 2)
        event = json.loads(stream.getvalue())
        self.assertEqual(event["reason"],"expired")
        self.assertEqual(event["remaining_ms"], 0)
        self.assertIsNone(event["transport"]["attempts"])
        self.assertIsNone(event["group_available"])
        self.assertFalse(event["can_submit"])

    def test_stream_remaining_lifetime_and_only_public_transport_counters(self):
        import io, json
        row = dict(source="approved_inspection", state="supported", reason="observed",
                   sampled_at=NOW+27, valid_until=NOW+2, deadline=10.75, inventory=2, candidates=None,
                   transport=dict(gate_ms=4, handshake_ms=700, attempts=2, request_ms=True, route="PRIVATE"))
        stream = io.BytesIO()
        with patch.object(readiness.sys, "stdout") as out, patch.object(readiness.time, "time",
                side_effect=[NOW, NOW+1.75, NOW+2]), patch.object(readiness.time, "monotonic", return_value=10):
            out.buffer = stream
            for _ in range(3):
                readiness.emit_sample("east", row, 2)
            readiness.emit_sample("west", readiness._empty("local_binding", "unknown", "missing"), 2)
        events = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual([e["remaining_ms"] for e in events], [750, 250, 0, None])
        self.assertEqual(events[0]["source"], "approved_inspection")
        self.assertEqual(events[0]["transport"], dict(gate_ms=4, handshake_ms=700, attempts=2,
                                                      request_ms=None))
        self.assertNotIn(b"PRIVATE", stream.getvalue())
        self.assertTrue(all(e["group_available"] is None and not e["can_submit"] for e in events))

    def test_snapshot_failure_reasons_leave_capacity_unknown(self):
        for i, (stamp, reason) in enumerate(((NOW+27, "future_timestamp"), (NOW-91, "expired"),
                                             (None, "invalid"))):
            path = self.root / f"time{i}.json"
            new_json(path, dict(sample("nodeeast", device()), observed_at=stamp))
            row = self.discover("--snapshot", str(path))["east"]
            self.assertEqual(row["reason"], reason)
            self.assertIsNone(row["inventory"])
            self.assertIsNone(row["candidates"])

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
