"""Synthetic errors and event snapshots only. Never start an adapter or contact a peer."""
import io
import json
from pathlib import Path
import subprocess
import threading
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from agent_bridge import cli, diagnostics
from agent_bridge.protocol.core import Fault, encoded, new_json
from agent_bridge.sessions import broker, client
from support import fixture


class DiagnosticsTests(TestCase):
    def setUp(self):
        self.op = str(uuid4())

    def test_real_observation_packet_preserves_transport_and_receiver_bindings(self):
        from agent_bridge import paired_observation
        from agent_bridge.scheduler import dispatch
        from agent_bridge.protocol.core import digest
        root=fixture()
        plan=root/'deployment-plan.private.json'
        new_json(plan,dict(pair_id='p',container_id='test',remote_base='/fixture'))
        new_json(root/'protocol-v2.json',dict(pair_id='p'))
        checked=dict(batch='20260101-ab',pin='b'*64,binding='c'*64,plan=digest(plan.read_bytes()))
        args=cli.parser().parse_args(['--target','demo','wait','--operation-id',self.op,'--observe-progress'])
        endpoint=(dict(target='demo',node='test'),digest(b'test'))
        def exchange(cfg,cid,verb,packet):
            self.assertEqual(packet['binding'],checked['binding'])
            self.assertEqual(packet['answer_sha'],digest(b'answer'))
            self.assertEqual((cfg,cid),endpoint)
            detail=dict(stage='reply_recorded',observed_at=50)
            return dict(packet,submitted=False,evidence=dict(source='receiver_markers',latest=detail,stages=[detail]))
        with patch.object(paired_observation,'selection',return_value=checked), \
             patch.object(dispatch,'endpoint',return_value=endpoint), patch.object(dispatch,'exchange',side_effect=exchange):
            row=paired_observation.observe(root,root/'registry',args,dict(status='agent_completed',answer='answer'))
            self.assertEqual(row['latest']['stage'],'reply_recorded')

    def test_original_adapter_with_checks_and_independent_observation_failure(self):
        from agent_bridge import paired_observation
        root = fixture()
        (root/'scheduler').mkdir(mode=0o700)
        new_json(root/'protocol-v2.json',dict(pair_id='fixture'))
        new_json(root/'scheduler'/'dsh-observe-demo.json',dict(target='demo',schema='bridge-dsh-observer/1',
                 batch='20260101-ab',plan='b'*64,binding='a'*64,pin='c'*64))
        def run(action,*flags):
            argv=['--target','demo',action,'--operation-id',self.op,*flags]
            return cli.route(cli.parser().parse_args(argv),root/'registry.json',argv)
        def invoke(cmd,*args,**kwargs):
            self.assertNotIn('--observe-progress',cmd)
            self.assertNotIn('--checks',cmd)
            if cmd[5]=='status':
                return dict(connected=True)
            if cmd[5]=='continue-task':
                self.assertIn('BCHK1|model=',cmd[-1])
                return dict(operation_id=self.op,status='accepted')
            return dict(operation_id=self.op,status='agent_completed',seq=3,wait=dict(terminal=True),
                        task_result=dict(summary='BCHK1|model=passed,config|done',evidence='agent_reported',
                                         verified=False,state='completed'))
        with patch.object(cli,'binding',return_value=(root,Path('adapter'),None)), \
                patch.object(diagnostics,'adapter',side_effect=invoke) as adapter, \
                patch.object(paired_observation,'observe',side_effect=Fault('ssh_maxstartups')) as observe:
            flags = ['--from-operation',str(uuid4()),'--text','fixture','--checks','model']
            run('continue-task',*flags)
            with self.assertRaises(Fault):
                run('continue-task',*flags)
            adapter.assert_called_once()
            self.assertEqual(run('query')['task_result']['checks'][0]['id'],'model')
            observe.assert_not_called()
            row = run('wait','--observe-progress','--after-seq','2')
            self.assertEqual(row['wait']['progress_error'],'ssh_maxstartups')
            self.assertTrue(row['wait']['connected'] and row['wait']['event_advanced'] and row['wait']['terminal'])
            self.assertEqual(row['task_result']['state'],'completed')

    def test_scoped_history_calls_only_plain_tasks_and_projects_ids(self):
        first = dict(context="chat-a", project="demo", task="report", operation_id=self.op,
                     status="agent_completed", text="PRIVATE", answer="PRIVATE")
        follow = dict(first, operation_id=str(uuid4()), status="running")
        rows = [first, dict(first, context="chat-b"), dict(first, task="Report"),
                dict(first, project="demo2"), follow]
        argv = ["--target", "demo", "tasks", "--context", "chat-a", "--project", "demo",
                "--task", "report"]
        response = subprocess.CompletedProcess([], 0, encoded(rows), b"")
        with patch.object(cli, "binding", return_value=(None, Path("adapter"), None)), \
                patch.object(subprocess, "run", return_value=response) as invoke:
            result = cli.route(cli.parser().parse_args(argv), None, argv)
            invoke.assert_called_once()
            self.assertEqual(invoke.call_args.args[0][3:], argv[:3])
        self.assertEqual(result, [dict(operation_id=r["operation_id"], status=r["status"])
                                  for r in (first, follow)])
        self.assertEqual(cli.filtered_tasks(rows, {"context": "absent"}), [])
        self.assertEqual(len(cli.filtered_tasks(rows, {"task": "report"})), 4)

    def test_history_failure_is_not_an_empty_match(self):
        with patch.object(cli, "binding", return_value=(None, Path("adapter"), None)), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 7, b"PRIVATE", b"")) as invoke:
            self.failure("tasks", "--task", "report", exit_code=7)
            invoke.assert_called_once()
        for rows in ({"tasks": []}, [{}], [dict(context="x", status="PRIVATE DATA")]):
            with self.assertRaises(Fault):
                cli.filtered_tasks(rows, {"context": "x"})

    def test_v2_history_is_filtered_on_client_and_unfiltered_by_default(self):
        rows = [dict(context="x", project="p", task="t", operation_id=self.op, status="running")]
        with patch.object(cli, "binding", return_value=(fixture(), None, None)), \
                patch.object(client, "call", return_value=rows) as call:
            for flags in ([], ["--context", "y"]):
                argv = ["--target", "demo", "tasks", *flags]
                result = cli.route(cli.parser().parse_args(argv), None, argv)
                self.assertEqual(result, [] if flags else rows)
                self.assertEqual(call.call_args.args[1], {"action": "tasks"})

    def failure(self, *args, exit_code=1):
        with patch("sys.stderr", new_callable=io.StringIO) as errors:
            self.assertEqual(cli.main(["--target", "demo", *args]), exit_code)
        raw = errors.getvalue()
        for value in ("PRIVATE", "Traceback", "credentials", "Bearer"):
            self.assertNotIn(value, raw)
        return json.loads(raw)

    def test_local_binding_does_not_claim_requested_id(self):
        with patch.object(cli, "resolve", side_effect=PermissionError("PRIVATE")):
            row = self.failure("query", "--operation-id", self.op)
        self.assertEqual((row["stage"], row["error"], row["code"]),
                         ("local_binding", "PermissionError", "permission_denied"))
        self.assertEqual(row["submission_state"], "not_submitted")
        self.assertNotIn("operation_id", row)

    def test_denied_ipc_never_starts_another_broker(self):
        root = fixture()
        new_json(root / "config.json", {})
        with patch.object(client.ipc, "connect", side_effect=PermissionError("PRIVATE")), \
                patch.object(subprocess, "Popen") as spawn, self.assertRaises(PermissionError) as caught:
            client.call(root, dict(action="ask"))
        row = diagnostics.describe(caught.exception, "ask")
        self.assertEqual((row["stage"], row["submission_state"]), ("broker_ipc", "not_submitted"))
        spawn.assert_not_called()

    def test_ipc_timeout_does_not_claim_an_operation_was_recorded(self):
        connection = Mock()
        connection.poll.return_value = False
        with patch.object(client, "ensure", return_value=connection), patch.object(client.ipc, "send") as send, \
                self.assertRaises(Fault) as caught:
            client.call(fixture(), dict(action="ask", operation_id=self.op))
        row = diagnostics.describe(caught.exception, "ask")
        self.assertEqual((row["stage"], row["code"], row["submission_state"]),
                         ("broker_ipc", "timeout", "unknown"))
        self.assertNotIn("operation_id", row)
        self.assertEqual(row["next_action"], "reconcile_original_id")
        send.assert_called_once()

    def test_legacy_error_is_bounded_and_no_stage_is_guessed(self):
        for output in (encoded(dict(error="PermissionError", detail="PRIVATE")),
                       b"Traceback Bearer PRIVATE", encoded(dict(error="/PRIVATE/credentials")),
                       encoded(dict(error="PRIVATE_opaque_value"))):
            result = subprocess.CompletedProcess([], 7, b"", output)
            with patch.object(cli, "binding", return_value=(None, Path("adapter"), None)), \
                    patch.object(subprocess, "run", return_value=result) as invoke:
                row = self.failure("tasks", exit_code=7)
            self.assertEqual(row["stage"], "unknown")
            if output.startswith(b'{"detail"'):
                self.assertEqual(row["code"], "permission_denied")
            invoke.assert_called_once()

    def test_legacy_remote_refusal_preserves_confirmed_id(self):
        data = dict(error="policy_denied", stage="remote_policy", operation_id=self.op,
                    submission_state="submitted", next_action="PRIVATE")
        with patch.object(cli, "binding", return_value=(None, Path("adapter"), None)), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"", encoded(data))):
            row = self.failure("dispatch", "--operation-id", self.op)
        self.assertEqual((row["stage"], row["operation_id"], row["submission_state"]),
                         ("remote_policy", self.op, "submitted"))
        self.assertEqual(row["next_action"], "reconcile_original_id")

    def test_compatibility_client_does_not_echo_unrelated_operation(self):
        exc = diagnostics.from_report(dict(error="PermissionError", operation_id=str(uuid4())),
                                      expected=self.op, legacy=True)
        self.assertNotIn("operation_id", diagnostics.describe(exc, "dispatch"))

    def test_old_broker_wait_is_wrapped_without_extra_ipc(self):
        request = dict(action="wait", timeout=1, operation_id=self.op)
        data = dict(result=dict(status="running", operation_id=self.op, at=101, seq=7))
        with patch.object(client, "ensure", return_value=Mock()), patch.object(client.ipc, "send") as send, \
                patch.object(client.ipc, "receive", return_value=data), \
                patch.object(client.time, "monotonic", side_effect=[5, 6.1]):
            result = client.call(None, request)
        self.assertTrue(result["wait"]["timed_out"])
        self.assertEqual(result["wait"]["source"], "client_elapsed")
        self.assertNotIn("wait", data["result"])
        send.assert_called_once()

    def test_legacy_wait_preserves_old_event_and_exit_code(self):
        args = cli.parser().parse_args(["--target", "demo", "wait", "--operation-id", self.op, "--timeout", "45"])
        event = dict(status="running", seq=8, at=123, operation_id=self.op)
        for elapsed, expected in ((45.1, True), (0.01, None)):
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, encoded(event), b"")) as run, \
                    patch.object(diagnostics.time, "monotonic", side_effect=[100, 100+elapsed]):
                row = diagnostics.adapter([], args)
            meta = row.pop("wait")
            self.assertEqual(row, event)
            self.assertIs(meta["timed_out"], expected)
            self.assertIsNone(meta["connected"])
            self.assertEqual(meta["progress"], "unknown")
            run.assert_called_once()


class WaitTests(TestCase):
    def setUp(self):
        self.op = str(uuid4())
        self.local = broker.Broker.__new__(broker.Broker)
        self.local.intents = {self.op: {}}
        self.local.sent = {self.op}
        self.local.results = {self.op: dict(status="running", seq=12, at=99, operation_id=self.op)}
        self.local.cv = threading.Condition()
        self.local.ready = threading.Event()
        self.local.transport = Mock()
        self.req = dict(action="wait", operation_id=self.op, timeout=0.002)

    def test_repeated_wait_with_stale_event_and_recovery(self):
        for connected in (False, True):
            if connected:
                self.local.ready.set()
            row = self.local.handle(self.req)
            self.assertEqual((row["seq"], row["at"]), (12, 99))
            meta = row["wait"]
            self.assertTrue(meta["timed_out"])
            self.assertFalse(meta["terminal"] or meta["event_advanced"])
            self.assertIs(meta["connected"], connected)
            self.assertNotIn("wait", self.local.view(self.op))
        self.local.transport.call.assert_not_called()
        self.local.transport.call.return_value = dict(status="agent_completed", operation_id=self.op, seq=13)
        self.local.handle(dict(self.req, action="query"))
        result = self.local.handle(self.req)
        self.assertTrue(result["wait"]["terminal"])
        self.assertFalse(result["wait"]["timed_out"])
        self.local.transport.call.assert_called_once_with(dict(action="query", operation_id=self.op))

    def test_unknown_execution_stops_wait_without_reporting_success(self):
        self.local.results[self.op]["status"] = "execution_unknown"
        result = self.local.handle(self.req)
        self.assertEqual(result["status"], "execution_unknown")
        self.assertTrue(result["wait"]["terminal"])
        self.assertFalse(result["wait"]["timed_out"])
        self.assertEqual(result["wait"]["next_action"], "reconcile_original_id")

    def test_new_event_in_window_and_late_query(self):
        def complete(_):
            self.local.results[self.op].update(status="agent_completed", seq=13)
        with patch.object(self.local.cv, "wait", side_effect=complete):
            result = self.local.handle(dict(self.req, timeout=1))
        self.assertTrue(result["wait"]["event_advanced"])
        self.local.ready.set()
        self.local.transport.call.return_value = dict(status="running", seq=12, operation_id=self.op)
        row = self.local.handle(dict(self.req, action="query"))
        self.assertEqual(row["status"], "agent_completed")

    def test_late_reply_and_wrong_operation_never_replace_newer_event(self):
        old = dict(operation_id=self.op, status="accepted", seq=11)
        self.assertEqual(self.local.merge_response(self.op, old)["status"], "running")
        with self.assertRaisesRegex(Fault, "operation_response_mismatch"):
            self.local.merge_response(self.op, dict(old, seq=18, operation_id=str(uuid4())))
        self.assertEqual(self.local.view(self.op)["seq"], 12)

    def test_transport_timeout_and_id_provenance(self):
        self.local.ready.set()
        self.local.transport.call.side_effect = TimeoutError("PRIVATE")
        req = dict(self.req, action="query")
        with self.assertRaises(TimeoutError) as caught:
            self.local.handle(req)
        report = self.local.error_report(req, caught.exception)
        self.assertEqual((report["stage"], report["operation_id"]), ("transport", self.op))
        self.assertNotIn("PRIVATE", encoded(report).decode())
        bad = dict(req, operation_id=str(uuid4()))
        self.assertNotIn("operation_id", self.local.error_report(bad, Fault("unknown_operation")))
