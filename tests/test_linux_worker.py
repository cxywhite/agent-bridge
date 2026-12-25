"""Only synthetic child reports. No fork, model library or live device."""
from unittest.mock import Mock, call, patch

from agent_bridge.protocol.core import Fault, encoded
from agent_bridge.scheduler import linux_worker as worker, progress
from test_runtime import NodeFixture


def frames(count, at, *, pid=42, expected="a"*64):
    rows = [["worker", pid, at-1]]
    for index in range(count):
        for step in ("cuda_ready", "allocated", "first_work"):
            rows.append([index, step, at, at])
    return b"".join(encoded(r)+b"\n" for r in rows + [["result", expected]])


class LinuxWorkerTests(NodeFixture):
    def test_startup_events_order_and_first_layer_boundary(self):
        group = tuple(self.node.devices)
        at = self.now*1_000_000
        ticket = self.ticket()
        events = [[0, step, at, at] for step in worker.STARTUP]
        for index in (0,1):
            events.extend([index, step, at, at] for step in
                          ("cuda_ready","allocated","weights_ready","block_entered","first_work"))
        def collect(items):
            trace = progress.Trace(ticket,group,self.node.wall,self.node.monotonic)
            rows = [["worker",42,at-1], *items, ["result","a"*64]]
            raw = b"".join(encoded(r)+b"\n" for r in rows)
            worker.receipt(group,trace,"a"*64,42,0,raw)
            return trace.records[trace.keys[group[0]]]
        self.assertIn("driver_verified",collect(events))
        measured = collect(events + [["peak", 1234, [56, 78]]])
        self.assertEqual((measured["worker_rss_kib"], measured["torch_peak_bytes"]), (1234, 56))
        for bad in (["peak", -1, [56,78]], ["peak", 1, [56]], ["peak", 1, [1,True]]):
            with self.assertRaisesRegex(Fault,"worker_peak_invalid"):
                collect(events+[bad])
        for invalid in (events[1:], events[:2]+events[3:], events[:6]+events[7:],
                        [[1,*events[0][1:]],*events[1:]], events+[events[-1]]):
            with self.assertRaisesRegex(Fault,"invalid_worker_event"):
                collect(invalid)

    def install(self):
        self.register(self.node, self.task, 2)
        policy = self.node.handlers[self.op].registration
        self.cards_allowed = frozenset(self.node.devices)
        self.node.handlers[self.op] = worker.handler(
            self.task, policy, lambda job: self.approved, lambda job: self.cards_allowed,
            self.prepare, self.worker, "a"*64)
        self.node.evidence = progress.Evidence(self.root / "west", 65536, 2)

    @patch.object(worker, "single_threaded", return_value=True)
    def test_reaped_group_and_fingerprint(self, _):
        self.install()
        self.assertTrue(self.node.prepare(self.task))
        group = self.node.choose(self.task, self.snapshot())

        def finish(cards, seconds, valid, compute):
            self.assertTrue(valid())
            self.assertEqual(set(cards), self.held)
            self.assertEqual(seconds, self.task["requires"]["runtime_seconds"])
            return 42, 0, frames(2, self.now*1_000_000)

        with patch.object(worker, "supervise", side_effect=finish):
            row = self.node.launch(self.task, self.ticket(), group, connected=True)
        self.assertEqual(row["state"], "completed")
        self.assertFalse(self.held)
        record = self.node.evidence.read(1)
        for info in record["records"].values():
            self.assertEqual(info["worker"][0], 42)
            self.assertEqual(info["exit_code"], 0)
            self.assertEqual(info["result_sha256"], "a"*64)
            self.assertIn("first_work", info)
        self.worker.assert_not_called()

    @patch.object(worker, "single_threaded", return_value=True)
    def test_alarm_is_a_reaped_failure(self, _):
        self.install()
        self.node.prepare(self.task)
        group = self.node.choose(self.task, self.snapshot())
        with patch.object(worker, "supervise", return_value=(42, -14, b"")):
            result = self.node.launch(self.task, self.ticket(), group, connected=True)
        self.assertEqual(result["state"], "failed")
        self.assertFalse(self.held)
        for record in self.node.evidence.read(1)["records"].values():
            self.assertEqual(record["exit_code"], -14)
            self.assertNotIn("first_work", record)

    def test_refuse_non_dedicated_parent_before_cpu_prepare(self):
        self.install()
        with patch.object(worker, "single_threaded", return_value=False):
            self.assertFalse(self.node.prepare(self.task))
        self.assertFalse(self.loaded)

    def test_missing_or_invalid_payload_does_not_prove_success(self):
        group = tuple(self.node.devices)
        at = self.now*1_000_000
        ticket = self.ticket()
        for raw in (b"", b"x"*4097, frames(1, at), frames(2, at+1), frames(2, at, pid=23),
                    frames(2, at, expected="b"*64), frames(2, at)[:-1]):
            trace = progress.Trace(ticket, group, self.node.wall, self.node.monotonic)
            with self.assertRaises(Fault):
                worker.receipt(group, trace, "a"*64, 42, 0, raw)

    def test_reviewed_prediction_is_bound_to_both_devices(self):
        from agent_bridge.scheduler import ouro
        group = tuple(self.node.devices)
        task = dict(self.task, task=ouro.PREDICT)
        trace = progress.Trace(self.ticket(), group, self.node.wall, self.node.monotonic)
        data = frames(2, self.now*1_000_000).splitlines(keepends=True)
        raw = b"".join(data[:-1]) + encoded(["token", 42]) + b"\n"
        expected = lambda token: ouro.prediction_digest(task, token)
        self.assertEqual(worker.receipt(group, trace, expected, 42, 0, raw), (0, 0))
        for record in trace.records.values():
            self.assertEqual(record["next_token_id"], 42)
            self.assertEqual(record["result_sha256"], expected(42))

    def test_guarded_handler_requires_persistent_progress_and_matching_registry(self):
        self.install()
        with patch.object(worker, "single_threaded", return_value=True):
            self.assertTrue(self.node.prepare(self.task))
            snap = self.snapshot()
            snap["devices"][0].update(total_bytes=10*1024**3, free_bytes=10*1024**3)
            self.assertFalse(self.node.choose(self.task, snap))
            self.assertEqual(len(self.node.possible(self.task, snap)), 1)
            self.node.evidence = None
            self.assertFalse(self.node.ready(self.task))
            self.assertFalse(self.loaded)

    @patch.object(worker, "single_threaded", return_value=True)
    @patch.object(worker, "signal")
    @patch.object(worker, "os")
    def test_parent_waits_only_for_its_own_child(self, system, signals, _):
        signals.getsignal.return_value = signals.SIG_DFL
        system.O_CLOEXEC, system.O_NONBLOCK = 1, 2
        system.pipe2.return_value = (6, 7)
        system.fork.return_value = 123
        system.waitpid.return_value = (123, 0)
        system.WIFEXITED.return_value = True
        system.waitstatus_to_exitcode.return_value = 0
        system.read.side_effect = [b"verified", b""]
        compute = Mock()
        group = tuple(self.node.devices)
        self.assertEqual(worker.supervise(group, 5, lambda: True, compute), (123, 0, b"verified"))
        system.waitpid.assert_called_once_with(123, 0)
        self.assertEqual(system.close.call_args_list, [call(7), call(6)])
        system.waitpid.return_value = (999, 0)
        with self.assertRaisesRegex(Fault, "worker_exit_unknown"):
            worker.supervise(group, 5, lambda: True, compute)
        with self.assertRaisesRegex(Fault, "launch_reconcile"):
            worker.supervise(group, 5, lambda: False, compute)
        self.assertEqual(system.fork.call_count, 2)
        self.assertEqual(system.close.call_args_list, [call(7), call(6)]*3)
        compute.assert_not_called()

    def test_out_of_order_milestones_cannot_prove_success(self):
        group = tuple(self.node.devices)
        trace = progress.Trace(self.ticket(), group, self.node.wall, self.node.monotonic)
        raw = frames(2, self.now*1_000_000).splitlines(keepends=True)
        raw[1], raw[2] = raw[2], raw[1]
        with self.assertRaisesRegex(Fault, "invalid_worker_event"):
            worker.receipt(group, trace, "a"*64, 42, 0, b"".join(raw))

    @patch.object(worker, "single_threaded", return_value=True)
    def test_terminal_write_failure_does_not_confirm_success(self, _):
        self.install()
        self.node.prepare(self.task)
        group = self.node.choose(self.task, self.snapshot())
        ticket = self.ticket()
        outcome = (42, 0, frames(2, self.now*1_000_000))
        with patch.object(worker, "supervise", return_value=outcome), \
                patch.object(progress.Trace, "finish", side_effect=OSError()):
            with self.assertRaises(OSError):
                self.node.launch(self.task, ticket, group, connected=True)
        with self.assertRaisesRegex(Fault, "unknown"):
            self.node.gate.query(self.task, self.node.handlers[self.op].registration, ticket)
        self.assertFalse(self.held)

    @patch.object(worker, "single_threaded", return_value=True)
    def test_lost_wait_status_remains_unresolved(self, _):
        self.install()
        self.node.prepare(self.task)
        group = self.node.choose(self.task, self.snapshot())
        ticket = self.ticket()
        with patch.object(worker, "supervise", side_effect=ChildProcessError()):
            with self.assertRaises(ChildProcessError):
                self.node.launch(self.task, ticket, group, connected=True)
        state = self.book.status(self.task, self.node.handlers[self.op].registration)
        self.assertEqual(state["state"], "unresolved")
        self.assertEqual(self.node.evidence.read(1)["state"], "incomplete")
