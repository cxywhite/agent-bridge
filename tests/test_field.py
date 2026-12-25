"""Isolated field verification protocol, no subprocess or network."""
import json
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from agent_bridge import cli, gpu
from agent_bridge.protocol.core import Fault, digest, encoded, new_json
from agent_bridge.scheduler import attempts, dispatch, field, progress, trial_node
from agent_bridge.transports import transfers
from receiver import DataStore
from support import fixture
from test_runtime import NodeFixture


class FieldTests(TestCase):
    def test_fresh_verified_profile_only_and_idle_first(self):
        proof = dict(state="completed", weights_verified=True, rechecked=True, collection="models",
                     torch="test", sha256="m", timings=dict(prepare_ms=500), observed_at=100)
        sample = dict(slot=True,eligible=[0],possible_cards=2,clock_ms=100500,
                      admission=dict(state="verified",ouro=True))
        def cost(row):
            return field.preparation_cost(row, sample, dict(model="m",torch="test"), "models")
        self.assertEqual(cost(proof), 500)
        for bad in (dict(observed_at=101),dict(observed_at=-200),dict(sha256="changed"),
                    dict(rechecked=False),dict(collection="other"),dict(timings=dict(prepare_ms=True))):
            self.assertIsNone(cost(dict(proof,**bad)))
        east = dict(sample, prepare_ms=2000)
        west = dict(sample, prepare_ms=500, admission=sample["admission"].copy())
        self.assertEqual(field.select([east,west], "ouro", 1), 1)
        self.assertEqual(field.select([east,sample], "ouro", 1), 0)
        self.assertEqual(field.select([east,dict(west,prepare_ms=1900)], "ouro", 1), 0)
        self.assertEqual(field.select([east,dict(west,eligible=[])], "ouro", 1, 5), 0)
        self.assertIsNone(field.select([east,west], "ouro", 2))
        self.assertEqual(field.select([east,west], "ouro", 2, 5), 1)
        field.expire_budget(west)
        self.assertEqual(field.select([east,west], "ouro", 2, 5), 0)

    def test_inspection_nonce_and_client_age_are_checked(self):
        binding=(dict(target='east',node='a'),'container')
        def exchange(cfg,cid,verb,packet):
            return dict(target='east',node='a',batch=packet['batch'],pin=packet['pin'],
                        nonce=packet['nonce'],schema='bridge-inspection/1',submitted=False,
                        reservation=False,gpu=dict(state='observed'))
        with patch.object(dispatch,'exchange',side_effect=exchange):
            result=field.request(binding,'20260101-test','observe',pin='a'*64)
            self.assertTrue(result['gpu']['fresh_for_decision'])
        def wrong(*args):
            row=exchange(*args)
            row['nonce']='0'*32
            return row
        with patch.object(dispatch,'exchange',side_effect=wrong), self.assertRaises(Fault):
            field.request(binding,'20260101-test','observe',pin='a'*64)

    def setUp(self):
        self.registry = fixture() / "registry.json"
        new_json(self.registry, {})
        self.args = cli.parser().parse_args(["--target", "east", "gpu-trial", "--batch",
                                             "20260101-test", "--mode", "probe"])
        self.check = Mock(return_value=dict(target="east", network=False))

    def test_bound_probe_and_interval(self):
        compile(field.program("probe"), "<trial-probe>", "exec")
        cfg = dict(target="east", node="a")
        row = dict(cfg, batch=self.args.batch, clock_ms=129000)
        with patch.object(dispatch, "endpoint", return_value=(cfg, "container")), \
                patch.object(dispatch, "exchange", return_value=row), \
                patch.object(field.time, "time_ns", side_effect=[100000000000, 100100000000]):
            out = gpu.run(self.args, self.registry, self.check, cli.parser)
            self.assertEqual(out["offset_ms"], [-29001, -28899])

    def test_wrong_target_and_invalid_path(self):
        cfg = dict(target="east", node="a")
        with patch.object(dispatch, "endpoint", return_value=(cfg, "container")), \
                patch.object(dispatch, "exchange", return_value=dict(target="west")) as exchange:
            with self.assertRaisesRegex(Fault, "binding_changed"):
                field.run(self.args, self.registry, self.check, cli.parser)
            self.args.batch = "../other"
            with self.assertRaisesRegex(Fault, "invalid_trial"):
                field.run(self.args, self.registry, self.check, cli.parser)
            exchange.assert_called_once()

    def test_allowlisted_checkout_and_all_fixed_programs(self):
        files, pin = field.bundle()
        self.assertEqual(attempts.checksum(files), pin)
        self.assertTrue(all(n.endswith(".py") and ".." not in n for n in files))
        self.assertNotIn("agent_bridge/scheduler/dispatch.py", files)
        for mode in ("stage", "status", "tests", "knowledge", "launch", "query", "observe", "probe", "progress", "prepare"):
            compile(field.program(mode, pin), "<trial>", "exec")
        with self.assertRaisesRegex(Fault, "sources_changed"):
            field.program("stage", "a"*64)
        for bad in ("../x", "run", "cpu"):
            with self.assertRaises(Fault):
                field.program(bad, pin)

    def test_ram_check_never_dispatches_or_replays(self):
        self.coordinator(cpu_only=True)
        args=self.args
        root,previous=field.reviewed(args,self.registry)
        review=dict(previous,schema='bridge-ram-check/1',program=digest(field.PREPARE.encode()))
        review['nodes']['east']['operation_id']=args.operation_id
        new_json(root/'prepare-review.json',review)
        args.mode,args.cards,args.also_target="prepare",None,None
        with patch.object(field,"request",side_effect=Fault("unknown")) as call:
            with self.assertRaisesRegex(Fault,"review_changed"):
                field.prepare_only(args,self.registry,self.east)
            args.review_sha256=attempts.checksum(review)
            with self.assertRaisesRegex(Fault,"unknown"):
                field.prepare_only(args,self.registry,self.east)
            with self.assertRaisesRegex(Fault,"reconcile_original"):
                field.prepare_only(args,self.registry,self.east)
            call.assert_called_once()
            self.assertEqual(call.call_args.args[2],"prepare")
        self.assertNotIn("handler.run",field.PREPARE)
        args.confirm_unstarted_prepare = "b"*64
        current = dict(state="verified", inventory="b"*64, proofs={}, tests=dict(state="passed"),
                       records=["bundle.json","tests.json"])
        with patch.object(field,"request") as call:
            with self.assertRaisesRegex(Fault,"not_proven_unstarted"):
                field.prepare_only(args,self.registry,self.east)
            call.assert_not_called()
        import time
        with patch.object(field.time,"time",return_value=time.time()+120):
            for change in (dict(prepare=dict(state="incomplete")),dict(inventory="f"*64),
                           dict(records=["bundle.json","prepare.json"]),dict(state="partial")):
                with patch.object(field,"request",return_value=dict(current,**change)) as call:
                    with self.assertRaisesRegex(Fault,"not_proven_unstarted"):
                        field.prepare_only(args,self.registry,self.east)
                    self.assertEqual([c.args[2] for c in call.call_args_list],["status"])
            outcome = dict(state="waiting_for_capacity",operation_id=args.operation_id,
                           review=args.review_sha256,gpu_started=False,inference=False)
            with patch.object(field,"request",side_effect=[current,outcome]) as call:
                self.assertEqual(field.prepare_only(args,self.registry,self.east),outcome)
                self.assertEqual([c.args[2] for c in call.call_args_list],["status","prepare"])
                self.assertEqual(call.call_args.kwargs["operation_id"],args.operation_id)

    def test_read_only_ssh_failures_are_classified_without_replaying_writes(self):
        binding = (dict(target="east", node="a", alias="demo", release="demo", manifest="b"*64,
                        identity=[1,2]), "a"*64)
        for stderr, code in ((b"Connection closed by PRIVATE", "connection_closed"),
                             (b"Connection timed out during banner exchange", "ssh_banner_timeout"),
                             (b"PRIVATE", "connection_unavailable")):
            with patch.object(dispatch.subprocess, "run", return_value=Mock(returncode=255, stderr=stderr)), \
                    self.assertRaises(Fault) as caught:
                field.request(binding, self.args.batch, "status", pin="a"*64)
            self.assertEqual(str(caught.exception), code)
            self.assertEqual(caught.exception.submission, "not_submitted")
        with patch.object(dispatch, "exchange", side_effect=ConnectionError("PRIVATE")), \
                self.assertRaisesRegex(Fault, "unconfirmed_query_original"):
            field.request(binding, self.args.batch, "launch")

    def test_one_ssh_session_and_bounded_readonly_recovery(self):
        from agent_bridge.scheduler import maintenance
        compile(maintenance.HOST, '<host>', 'exec')
        closed = Mock(returncode=255, stdout=b'', stderr=b'kex_exchange_identification: Connection closed by PRIVATE')
        success = Mock(returncode=0, stdout=b'{}', stderr=b'')
        def run(readonly):
            return maintenance.invoke('test', 'b'*64, 'pass', b'PRIVATE', timeout=15,
                                      readonly=readonly, with_budget=True)
        with patch.object(maintenance.time,'sleep') as backoff, \
             patch.object(maintenance.time,'monotonic',side_effect=[100,100.5,102]), \
             patch.object(dispatch.subprocess,'run',side_effect=[closed,success]) as ssh:
            self.assertEqual(run(True), (b'{}','ssh_banner_closed'))
            self.assertEqual(ssh.call_count,2)
            first, second = ssh.call_args_list
            self.assertEqual(first.args,second.args)
            self.assertEqual(first.kwargs["timeout"],15)
            self.assertEqual(second.kwargs,dict(first.kwargs,timeout=13))
            self.assertNotIn('PRIVATE',str(ssh.call_args.args[0]))
            backoff.assert_called_once()
        with patch.object(dispatch.subprocess,'run',return_value=closed) as ssh, self.assertRaises(Fault):
            try:
                run(False)
            finally:
                ssh.assert_called_once()
        busy = Mock(returncode=255, stdout=b'', stderr=b'kex_exchange_identification: banner line 0: Exceeded MaxStartups\nConnection closed')
        with patch.object(maintenance.time, 'sleep') as wait, \
             patch.object(dispatch.subprocess, 'run', return_value=busy) as ssh:
            with self.assertRaises(ConnectionError) as caught:
                run(True)
            self.assertEqual(caught.exception.transport_code, 'ssh_maxstartups')
            self.assertEqual(ssh.call_count, 2)
            self.assertEqual(wait.call_count, 1)
            self.assertGreaterEqual(wait.call_args.args[0], 1)
        for err in (b'Host key verification failed', b'Permission denied', b'MaxStartups',
                    b'private failure', b'Connection closed by peer'):
            with patch.object(dispatch.subprocess,'run',return_value=Mock(returncode=255,stdout=b'',stderr=err)) as ssh:
                with self.assertRaises(ConnectionError):
                    run(True)
                ssh.assert_called_once()

    def test_clock_jump_and_per_node_capacity(self):
        now = [1000, 100]
        window = trial_node.bounds([-32000, -28000], lambda: now[0], lambda: now[1])
        self.assertEqual(window(), (-32.2, -27.8))
        now[0] += 1
        self.assertIsNone(window())
        for invalid in ([1, -1], [-100000, 0], [True, 1]):
            with self.assertRaises(Fault):
                trial_node.bounds(invalid)
        first = dict(slot=True, available_mib=16384, eligible=[0])
        self.assertIsNone(field.select([first], "cpu", 1))
        self.assertIsNone(field.select([first], "ouro", 1))
        first["admission"] = dict(state="verified", cpu_trial=True, ouro=True)
        second = dict(first, eligible=[1])
        self.assertIsNone(field.select([first, second], "ouro", 2))
        second["eligible"].append(2)
        self.assertEqual(field.select([first, second], "ouro", 2), 1)
        self.assertEqual(field.select([first, second], "ouro", 1), 0)
        field.expire_budget(first)
        self.assertIsNone(field.select([first], "cpu", 1))

    def test_host_memory_path_and_ancestor_limits(self):
        from agent_bridge.scheduler import maintenance
        from pathlib import PurePosixPath
        ns = dict(expected="b"*64)
        exec(maintenance.HOST.split("expected, program_sha, request_budget =")[0], ns)
        class Path(PurePosixPath):
            def resolve(self):
                return self
        ns.update(Path=Path, os=Mock(readlink=Mock(return_value='cgroup:[4026531835]')))
        for v1 in [False,True]:
            ident = "a"*64
            root = "/sys/fs/cgroup" + ("/memory" if v1 else "")
            files = {"/proc/meminfo":"MemAvailable: 20000000 kB",
                     "/proc/self/mountinfo":f"1 0 0:1 / {root} rw - " + (
                         "cgroup cgroup rw,memory" if v1 else "cgroup2 cgroup rw"),
                     "/proc/12/cgroup":("0::/\n1:memory:" if v1 else "0::")+"/parent/"+ident}
            limit = "/memory.limit_in_bytes" if v1 else "/memory.max"
            for group in ([""] if v1 else []) + ["/parent","/parent/"+ident]:
                files[root+group+limit] = str(2**63-4096) if v1 else "max"
                files[root+group+("/memory.usage_in_bytes" if v1 else "/memory.current")] = "100"
                files[root+group+"/memory.high"] = "max"
            ns["read"] = lambda p: files[str(p)]
            row = ns["budget"](ident,"12",0)
            self.assertEqual((row["levels"],row["memory_bytes"]),(3 if v1 else 2,2**33))
            self.assertFalse(row["finite"])
            files[root+"/parent"+limit] = "200"
            row = ns["budget"](ident,"12",0)
            self.assertEqual(row["memory_bytes"],100)
            self.assertEqual(row["valid_until"]-row["observed_at"],5)
            self.assertEqual(ns["budget"](ident,"12",110)["memory_bytes"],10)
            with self.assertRaises(AssertionError):
                ns["budget"]("d"*64,"12",0)

    def test_pool_scope_is_only_an_additional_bound(self):
        ns = dict(maintenance_identity='x',maintenance_scope=None)
        exec(dispatch.POOL_SCOPE,ns)
        job = dict(requires=dict(memory_mib=1024,cpu_cores=1))
        check = ns['host_allows']
        self.assertFalse(check(job))
        with patch.object(field.time,'time',return_value=100):
            scope = dict(schema='bridge-host-scope/1',identity='x',observed_at=99,
                         valid_until=104,memory_bytes=2**31)
            ns['maintenance_scope'] = scope
            self.assertTrue(check(job))
            for change in (dict(identity='y'),dict(memory_bytes=2**31-1),dict(valid_until=100),
                           dict(observed_at=95),dict(observed_at=101)):
                ns['maintenance_scope']=dict(scope,**change)
                self.assertFalse(check(job))

    def coordinator(self, kind="cpu", declaration=None, cpu_only=False):
        args = self.args
        args.mode, args.cards, args.also_target = kind, 2, "west"
        args.operation_id = str(uuid4())
        args.approve_sha256 = "a"*64
        cfg = dict(driver="b"*64, collection="models")
        review = dict(pin=args.approve_sha256, nodes=dict(east=cfg, west=cfg), batch=args.batch,
                      profile=dict(model="c"*64, logits="d"*64, torch="trial"), until=2**40)
        if declaration is not None:
            review["jobs"] = {args.operation_id: declaration}
            review["nodes"].update({t:cfg for t in declaration["targets"]})
        if cpu_only:
            review["cpu_checks"] = {args.operation_id: "east"}
        args.review_sha256 = attempts.checksum(review)
        root = self.registry.parent / "scheduler" / ("phase9-" + args.batch)
        root.mkdir(mode=0o700, parents=True)
        new_json(root / "review.json", review)
        self.east, self.west = (dict(target="east", node="a"), "x"), (dict(target="west", node="b"), "y")
        self.calls = []
        self.by_target = {}
        def invoke(binding, batch, mode, **data):
            self.calls.append(mode)
            target = binding[0]["target"]
            self.by_target.setdefault(target, []).append(mode)
            if mode == "status":
                return dict(state="verified", tests=dict(state="passed"))
            if mode == "probe":
                return dict(target=target, driver=cfg["driver"], torch="trial", exists=True,
                            slot=True, available_mib=12000, offset_ms=[0, 0],
                            admission=dict(state='verified', cpu_trial=True, ouro=True),
                            eligible=[0, 1] if target == "west" else [0])
            ticket = data["ticket"]
            if mode == "launch":
                self.assertEqual(data["committed"]["ticket"], ticket)
                self.assertEqual(data["committed"]["state"], "unresolved")
                raise Fault("lost_receipt")
            self.assertEqual(mode, "query")
            receipt = dict(ticket=ticket, state="completed", reason="exit", released=True)
            return dict(target=target, receipt=receipt, state="completed", operation_id=args.operation_id,
                        exit_codes=[0, 0], result_sha256="d"*64, first_work_ms=[3, 4])
        return invoke

    def llm_args(self, *extra):
        return cli.parser().parse_args(["--target", "east", "gpu-llm", "--batch", self.args.batch,
                                       "--operation-id", self.args.operation_id,
                                       "--review-sha256", self.args.review_sha256, *extra])

    def test_bounded_wait_never_retries_uncertain_or_submitted_work(self):
        self.coordinator()
        args = self.llm_args("--wait-seconds", "180")
        waiting = dict(operation_id=args.operation_id, query_only=False, state="waiting_for_gpu",
                       submitted=False, permit_issued=False)
        for change in (dict(query_only=True),dict(permit_issued=True),dict(submitted=True),
                       dict(state="reconcile"),dict(state="not_started"),dict(operation_id="other")):
            with patch.object(field, "llm_once", return_value=dict(waiting, **change)) as single:
                self.assertEqual(field.llm(args,None,None,None)["admission_checks"],1)
                single.assert_called_once()
        with patch.object(field.time,"sleep") as sleep, \
                patch.object(field,"llm_once",side_effect=[waiting,waiting,Fault("lost_receipt")]) as call:
            with self.assertRaisesRegex(Fault,"lost_receipt"):
                field.llm(args,None,None,None)
            self.assertEqual(call.call_count,3)
            self.assertEqual([c.args[0] for c in sleep.call_args_list],[5,10])
        with patch.object(field.time,"sleep"), patch.object(field,"llm_once",return_value=waiting):
            self.assertEqual(field.llm(args,None,None,None)["admission_checks"],6)
        with self.assertRaises(Fault):
            field.llm(self.llm_args("--wait-seconds","181"),None,None,None)

    def test_queued_llm_binds_window_only_with_capacity(self):
        invoke = self.coordinator("ouro", dict(task="ouro-forward-check", model="Ouro-1.4B",
                                               cards=2, targets=["east", "west"],queue_seconds=5))
        def exchange(binding,batch,mode,**data):
            if mode == "launch":
                self.assertEqual(data["spec"]["queue_seconds"],5)
                ticket = data["ticket"]
                receipt = dict(ticket=ticket, state="not_started", reason="device", released=True)
                return dict(state="not_started",receipt=receipt,operation_id=self.args.operation_id)
            row = invoke(binding,batch,mode,**data)
            if mode == "probe":
                row.update(eligible=[],possible_cards=2)
            return row
        with patch.object(field,"connect",side_effect=[self.east,self.west]), \
                patch.object(field,"request",side_effect=exchange), \
                patch.object(field,"bundle",return_value=({},self.args.approve_sha256)):
            row = gpu.run(self.llm_args(),self.registry,None,None)
        self.assertEqual((row["target"],row["state"],row["automatic_retry"]), ("east","not_started",False))

    def test_four_way_slow_peer_does_not_block_launch_and_age_survives_wait(self):
        from threading import Event
        targets = ["east", "west", "north", "south"]
        invoke = self.coordinator("ouro", dict(task="ouro-forward-check", model="Ouro-1.4B",
                                               cards=2, targets=targets))
        ready, release, finished = Event(), Event(), Event()
        def connect(args, registry, route, parser, name):
            return dict(target=name, node=name), name
        def exchange(binding, batch, mode, **data):
            target = binding[1]
            if ready.is_set() and target == "east" and mode == "status":
                try:
                    self.assertTrue(release.wait(3))
                    raise Fault("timeout")
                finally:
                    finished.set()
            if mode == "launch":
                self.assertEqual(target, "west")
                self.assertFalse(finished.is_set())
                release.set()
            row = invoke(binding,batch,mode,**data)
            if mode == "probe" and not ready.is_set():
                row["eligible"] = [0]
            return row
        with patch.object(field,"connect",side_effect=connect), patch.object(field,"request",side_effect=exchange), \
                patch.object(field,"bundle",return_value=({},self.args.approve_sha256)):
            first = gpu.run(self.llm_args(),self.registry,None,None)
            self.assertEqual(first["state"], "waiting_for_gpu")
            before = list(self.calls)
            status = gpu.run(self.llm_args("--status"),self.registry,None,None)
            self.assertEqual(status["state"], "queued")
            self.assertEqual(status["queued_at_ns"], first["decision"]["queued_at_ns"])
            self.assertEqual(before, self.calls)
            ready.set()
            with self.assertRaisesRegex(Fault,"lost_receipt"):
                gpu.run(self.llm_args(),self.registry,None,None)
            self.assertTrue(finished.wait(2))
            row = gpu.run(self.llm_args("--status"),self.registry,None,None)
            self.assertEqual(row["decision"]["queued_at_ns"],first["decision"]["queued_at_ns"])
            self.assertEqual(row["decision"]["unavailable"], {"east":"deadline"})
            self.assertEqual(self.calls.count("launch"),1)

    def test_four_simultaneous_ready_choose_one_and_fail_closed_on_identity(self):
        routes = [(dict(target=t),t) for t in ("a","b","c","d")]
        def probe(item):
            return dict(target=item[1], slot=True, admission=dict(state="verified",ouro=True),
                        eligible=[0,1], ready_until=2**40, prepare_ms=1000 if item[1]=="c" else 3000)
        rows,_ = field.discover(routes, [], probe, "ouro", 2)
        self.assertEqual(field.select(rows,"ouro",2), 2)
        def broken(item):
            if item[1]=="a":
                raise Fault("wrong_execution_container")
            return probe(item)
        with self.assertRaisesRegex(Fault,"wrong_execution_container"):
            field.discover(routes, [], broken, "ouro", 2)

    def test_mixed_roles_never_dispatch_to_readers_and_bound_probe_time(self):
        routes = [(dict(target=t),t) for t in ("east","west")]
        readers = [(dict(target=t,batch="batch",pin="pin"),t) for t in ("a","b")]
        def probe(item):
            self.assertIsNotNone(dispatch.DISCOVERY_DEADLINE.get())
            if item[1]=="west":
                raise Fault("timeout")
            return dict(target="east", slot=True, eligible=[1], ready_until=2**40,
                        admission=dict(state="verified",ouro=True))
        def observe(item, batch, mode, **data):
            self.assertEqual(mode,"observe")
            return dict(gpu=dict(state="blocked" if item[1]=="b" else "unavailable"))
        with patch.object(field,"request",side_effect=observe):
            samples, reports = field.discover(routes, readers, probe, "ouro", 1)
        self.assertEqual(set(reports),{"a","b"})
        self.assertEqual(field.select(samples,"ouro",1),0)
        self.assertIsNone(field.select(samples,"ouro",2))
        self.assertIsNone(dispatch.DISCOVERY_DEADLINE.get())

    def test_llm_lost_reply_reuses_original_owner_without_second_launch(self):
        invoke = self.coordinator("ouro", dict(task="ouro-forward-check", model="Ouro-1.4B",
                                               cards=2, targets=["east", "west"]))
        def connect(args, registry, route, parser, name):
            return self.east if name == "east" else self.west
        def run(*flags):
            return gpu.run(self.llm_args(*flags), self.registry, None, None)
        with patch.object(field, "connect", side_effect=connect), patch.object(field, "request", invoke), \
                patch.object(field, "bundle", return_value=({}, self.args.approve_sha256)):
            with self.assertRaisesRegex(Fault, "no_local_intent"):
                run("--status")
            self.assertEqual(self.calls, [])
            with self.assertRaisesRegex(Fault, "lost_receipt"):
                run()
            row = run()
            self.assertEqual(row["target"], "west")
            self.assertTrue(row["query_only"] and row["acknowledged"])
            self.assertEqual(row, run("--status"))
        self.assertEqual(self.calls.count("launch"), 1)

    def test_llm_rejects_unregistered_inputs_before_connect(self):
        self.coordinator("ouro", dict(task="ouro-next-token", input_ids=[True], cards=1,
                                      targets=["east"], model="Ouro-1.4B"))
        with patch.object(field, "connect") as connect:
            with self.assertRaisesRegex(Fault, "invalid_model_tokens"):
                gpu.run(self.llm_args(), self.registry, None, None)
            self.args.operation_id = str(uuid4())
            with self.assertRaisesRegex(Fault, "unregistered_operation"):
                gpu.run(self.llm_args(), self.registry, None, None)
            connect.assert_not_called()

    def test_llm_expired_samples_never_authorize_launch(self):
        invoke = self.coordinator("ouro", dict(task="ouro-forward-check", model="Ouro-1.4B",
                                               cards=2, targets=["east", "west"]))
        with patch.object(field, "connect", side_effect=[self.east, self.west]), \
                patch.object(field, "request", invoke), \
                patch.object(field.time, "monotonic", side_effect=[10, 10, 15]), \
                patch.object(field, "bundle", return_value=({}, self.args.approve_sha256)):
            result = gpu.run(self.llm_args(), self.registry, None, None)
        self.assertEqual(result["observed"], {"east": None, "west": None})
        self.assertFalse(result["submitted"] or result["permit_issued"])
        self.assertNotIn("launch", self.calls)
        self.assertEqual(result["state"],"waiting_for_capacity")

    def test_llm_next_token_job_and_digest_bound_to_reviewed_ids(self):
        declaration = dict(task="ouro-next-token", input_ids=[4, 9], cards=2,
                           targets=["east", "west"], model="Ouro-1.4B")
        invoke = self.coordinator("ouro", declaration)
        def exchange(binding, batch, mode, **data):
            if mode != "launch":
                return invoke(binding, batch, mode, **data)
            spec, ticket = data["spec"], data["ticket"]
            self.assertEqual(spec["input_ids"], [4, 9])
            model = trial_node.pins(spec["profile"], "b"*64, spec["collection"])
            job = trial_node.workload("ouro", self.args.operation_id, spec["targets"],
                                      spec["expires"], 2, model, spec["input_ids"])
            self.assertEqual(job["params"], {"seed": 0, "token0": 4, "token1": 9})
            receipt = dict(ticket=ticket, state="completed", reason="exit", released=True)
            return dict(state="completed", receipt=receipt, operation_id=self.args.operation_id,
                        next_token_id=12, result_sha256=attempts.checksum([job, 12]),
                        first_work_ms=[1, 2], exit_codes=[0, 0])
        with patch.object(field, "connect", side_effect=[self.east, self.west]), \
                patch.object(field, "request", side_effect=exchange), \
                patch.object(field, "bundle", return_value=({}, self.args.approve_sha256)):
            result = gpu.run(self.llm_args(), self.registry, None, None)
        self.assertEqual(result["next_token_id"], 12)
        self.assertFalse(result["reference_verified"])
        self.assertTrue(result["acknowledged"])

    def test_lost_grant_response_new_process_queries_only_original_owner(self):
        invoke = self.coordinator("ouro")
        def run(binding):
            return field.coordinate(self.args, binding, self.registry, None, None)
        with patch.object(field, "connect", return_value=self.west), patch.object(field, "request", invoke):
            with self.assertRaisesRegex(Fault, "lost_receipt"):
                run(self.east)
            with self.assertRaisesRegex(Fault, "reconcile_original"):
                run(self.east)
            self.args.mode = "reconcile"
            with self.assertRaisesRegex(Fault, "wrong_owner"):
                run(self.east)
            self.args.target = "west"
            first = run(self.west)
            self.assertTrue(first["acknowledged"])
            self.assertEqual(first, run(self.west))
        self.assertEqual(self.by_target, {"east": ["status", "probe"],
                                          "west": ["status", "probe", "launch", "query", "query"]})

    def test_no_issue_on_changed_review(self):
        self.coordinator()
        self.args.cards = 1
        self.args.review_sha256 = "0"*64
        with patch.object(field, "request") as send, self.assertRaisesRegex(Fault, "review_changed"):
            field.coordinate(self.args, self.east, self.registry, None, None)
        send.assert_not_called()

    def test_completion_reads_only_original_owner_after_disconnect(self):
        invoke = self.coordinator("ouro")
        with patch.object(field, "connect", return_value=self.west), patch.object(field, "request", invoke):
            with self.assertRaisesRegex(Fault, "lost_receipt"):
                field.coordinate(self.args, self.east, self.registry, None, None)
            self.args.mode, self.args.target = "reconcile", "west"
            field.coordinate(self.args, self.west, self.registry, None, None)
        argv = ["--target", "east", "gpu-completion", "--batch", self.args.batch,
                "--operation-id", self.args.operation_id, "--review-sha256", self.args.review_sha256]
        def read(*flags):
            return gpu.run(cli.parser().parse_args([*argv, *flags]), self.registry, None, None)
        with patch.object(field, "connect", return_value=self.west) as connect, \
                patch.object(dispatch, "exchange", side_effect=TimeoutError("PRIVATE")) as transport, \
                patch.object(attempts.Authority, "grant") as grant, \
                patch.object(attempts.Authority, "acknowledge") as ack:
            self.assertEqual(read()["inventory"]["code"], "not_requested")
            transport.assert_not_called()
            for _ in range(2):
                row = read("--observe")
                self.assertEqual(connect.call_args.args[-1], "west")
                self.assertEqual(row["execution"]["state"], "completed")
                self.assertEqual(row["resource_release"]["state"], "verified")
                self.assertEqual(row["inventory"]["code"], "timeout")
                self.assertNotIn(self.args.operation_id, str(row))
            self.assertEqual([c.args[3]["mode"] for c in transport.call_args_list], ["status", "status"])
            grant.assert_not_called()
            ack.assert_not_called()
        self.assertEqual(self.calls.count("launch"), 1)

    def test_cpu_proof_checks_both_synthetic_devices(self):
        op = str(uuid4())
        devices, source = trial_node.synthetic(op)
        marks = Mock()
        proof = trial_node.cpu_eval(op, devices, marks)
        self.assertEqual(proof, attempts.checksum([op, 523776]))
        self.assertEqual(marks.call_count, 6)
        self.assertEqual(len({d["uuid"] for d in source()["devices"]}), 2)

    def test_cpu_acceptance_review_cannot_launch_model(self):
        self.coordinator("ouro", cpu_only=True)
        self.args.also_target = None
        with patch.object(field, "request") as send, self.assertRaisesRegex(Fault, "unregistered_cpu"):
            field.coordinate(self.args, self.east, self.registry, None, None)
        send.assert_not_called()

    def test_cpu_registration_is_per_node_but_real_jobs_share_authority(self):
        root=self.registry.parent
        a,b=str(uuid4()),str(uuid4())
        review=dict(nodes=dict(east={},west={}),cpu_checks={a:'east',b:'west'})
        self.assertEqual(field.cpu_ledger(root,{},a),field.cpu_ledger(root,{},b))
        jobs=[]
        for op,target in review['cpu_checks'].items():
            path=field.cpu_ledger(root,review,op)
            path.mkdir(mode=0o700)
            task=trial_node.workload('cpu',op,[target],500,2,None)
            policy=attempts.Registration(attempts.checksum(task),2)
            ticket=attempts.Authority(path).grant(task,policy,target,now=200,until=270,expected_generation=0)
            jobs.append(ticket)
        self.assertEqual(jobs[0]['experiment'],jobs[1]['experiment'])
        self.assertNotEqual(jobs[0]['job_id'],jobs[1]['job_id'])

    def test_unissued_cpu_requires_prior_terminal_peer_and_no_local_grant(self):
        root=self.registry.parent
        a,b=str(uuid4()),str(uuid4())
        review=dict(nodes=dict(east={},west={}),cpu_checks={a:'east',b:'west'})
        args=self.args
        args.operation_id,args.target,args.cards,args.review_sha256=b,'west',2,attempts.checksum(review)
        endpoint=({'target':'west'},'fixture')
        for operation,target in review['cpu_checks'].items():
            spec=dict(kind='cpu',operation_id=operation,targets=[target],expires=500,cards=2)
            new_json(root/(operation+'.json'),dict(operation_id=operation,target=target,spec=spec,
                     review=args.review_sha256,endpoint=attempts.checksum(endpoint)))
        task=trial_node.workload('cpu',a,['east'],500,2,None)
        policy=attempts.Registration(attempts.checksum(task),2)
        old=attempts.Authority(root)
        ticket=old.grant(task,policy,'east',now=200,until=270,expected_generation=0)
        with self.assertRaisesRegex(Fault,'collision_unproven'):
            field.unissued_cpu(root,review,args,endpoint)
        receipt=dict(ticket=ticket,state='completed',reason='exit',released=True)
        old.acknowledge(task,policy,ticket,Mock(target='east',query=Mock(return_value=receipt)),now=210)
        field.unissued_cpu(root,review,args,endpoint)
        old.store.put(attempts.checksum(['job',b]),dict(job_id=b))
        with self.assertRaisesRegex(Fault,'collision_unproven'):
            field.unissued_cpu(root,review,args,endpoint)

    def test_delivery_commands_verify_original_transfer_and_destination(self):
        invoke = self.coordinator("ouro")
        with patch.object(field, "connect", return_value=self.west), patch.object(field, "request", invoke):
            with self.assertRaisesRegex(Fault, "lost_receipt"):
                field.coordinate(self.args, self.east, self.registry, None, None)
            self.args.mode, self.args.target = "reconcile", "west"
            field.coordinate(self.args, self.west, self.registry, None, None)
        root = self.registry.parent
        allowed = root / "allowed"
        allowed.mkdir()
        destination = allowed / "new"
        config = dict(allowed_local_roots=[str(allowed)],
                      v2_binding=dict(target_label="west", container_id_sha256="y"))
        new_json(root / "config.json", config)
        source = allowed / "synthetic.json"
        new_json(source, dict(value=42))
        store = DataStore(root / "synthetic-storage")
        transport = Mock()
        transport.call.side_effect = store.handle
        record = transfers.plan(root, source)
        receipt = transfers.upload(root, record, transport=transport)
        tid = receipt["transfer_id"]
        def run(action, *flags):
            argv = ["--target", "east", action, "--batch", self.args.batch,
                    "--operation-id", self.args.operation_id, "--review-sha256", self.args.review_sha256,
                    "--transfer-id", tid, *flags]
            return gpu.run(cli.parser().parse_args(argv), self.registry, None, None)
        flags = ["--manifest-sha256", receipt["manifest_sha256"], "--destination"]
        with patch.object(field, "connect", return_value=self.west), \
                patch.object(cli, "binding", return_value=(root, "adapter", None)), \
                patch.object(transfers, "DataClient") as channel:
            channel.return_value.__enter__.return_value = transport
            with self.assertRaisesRegex(Fault, "outside_authorized"):
                run("gpu-receive", *flags, str(root / "outside"))
            channel.assert_not_called()
            self.assertEqual(run("gpu-receive", *flags, str(destination))["artifacts"]["verified"], 1)
            self.assertEqual((destination / source.name).read_bytes(), source.read_bytes())
            row = run("gpu-completion")
            self.assertEqual(row["artifacts"]["verified"], 1)
            self.assertNotIn(str(destination), str(row))
            self.assertNotIn(tid, str(row))
            channel.assert_called_once()

    def test_remote_inventory_limit_precedes_large_read(self):
        import os
        from pathlib import Path
        root = self.registry.parent / "oversize"
        root.mkdir()
        with (root / "large").open("xb") as stream:
            stream.write(b"x" * (gpu.MIB + 1))
        ns = dict(os=os, Path=Path, read=Mock())
        exec(field.ISOLATED, ns)
        ns["private"] = Mock()
        with self.assertRaises(ns["InventoryLimit"]):
            ns["tree"](root)
        ns["read"].assert_not_called()


class FieldEvidenceTests(NodeFixture):
    def test_startup_report_reads_original_worker_timestamps(self):
        from agent_bridge.scheduler import linux_worker, ouro
        gate, evidence = Mock(), Mock()
        gate.query.return_value = dict(state="completed")
        ticket = dict(id=1)
        steps = ("initializing",*linux_worker.STARTUP,"cuda_ready","allocated","weights_ready",
                 "block_entered","first_work","released")
        record = {name:[1000+i*200,0,i] for i,name in enumerate(steps)}
        record.update(exit_code=0,result_sha256="d"*64)
        evidence.read.return_value = dict(state="recorded", sha256="a"*64, records=dict(card=record),
            header=dict(ticket=attempts.checksum(ticket),devices=["card"],at=[1000]))
        result = trial_node.report(gate,dict(task=ouro.TASK,operation_id=self.op),Mock(cards=1),ticket,evidence)
        self.assertEqual(result["startup_ms"]["torch_loaded"],.4)
        self.assertEqual(result["startup_ms"]["block_entered"],1.4)
        self.assertEqual(result["startup_ms"]["first_work"],result["first_work_ms"][0])

    def test_actual_gate_and_timeline_require_matching_summary(self):
        self.check_timeline("cpu")

    def test_model_timeline_rejects_changed_import_measurement(self):
        self.check_timeline("ouro")

    def check_timeline(self, kind):
        self.register(self.node, self.task, 1)
        gate = self.node.gate
        policy = self.node.handlers[self.op].registration
        self.node.evidence = progress.Evidence(self.root / "west", 65536, 2)
        ticket = self.ticket()
        self.node.prepare(self.task)
        group = self.node.choose(self.task, self.snapshot())
        def worker(_, devices, trace):
            card = devices[0]["uuid"]
            trace.worker(card, 42, 1)
            steps = ("cuda_ready", "allocated", "first_work")
            if kind == "ouro":
                steps = ("import_start", "torch_loaded", "driver_verified", "cuda_ready",
                         "allocated", "weights_ready", "block_entered", "first_work")
            for step in steps:
                trace.records[trace.keys[card]][step] = trace.stamp()
            trace.records[trace.keys[card]].update(exit_code=0, result_sha256="d"*64)
            return (0,)
        self.worker.side_effect = worker
        self.node.launch(self.task, ticket, group, connected=True)
        row = trial_node.report(gate, self.task, policy, ticket, self.node.evidence)
        intent = dict(pin="a"*64, ticket=ticket, spec=dict(operation_id=self.op, kind=kind))
        name = kind+"-1"
        items = {name+"/intent.json": encoded(intent)}
        for part, folder in (("gate", "east"), ("evidence", "west")):
            for entry in (self.root / folder).iterdir():
                items[name+"/"+part+"/"+entry.name] = entry.read_bytes()
        ns = dict(json=json, approved=intent["pin"], manifest=dict(target="east"), wire=encoded, sha=digest)
        exec(field.PROOF, ns)
        verify = ns["proof"]
        self.assertTrue(verify(items, name, row)["released"])
        if kind == "ouro":
            with self.assertRaises(AssertionError):
                verify(items,name,dict(row,startup_ms=dict(row["startup_ms"],torch_loaded=123)))
        for change in (dict(elapsed_ms=1), dict(exit_codes=[1]), dict(state="not_started"),
                       dict(operation_id=str(uuid4())), dict(result_sha256="f"*64)):
            with self.assertRaises(AssertionError):
                verify(items, name, dict(row, **change))
        damaged = dict(items)
        damaged[name+"/evidence/000001.begin"] = b"{}"
        with self.assertRaises(AssertionError):
            verify(damaged, name, row)

    def test_transient_low_utilization_changes_before_commit(self):
        # An idle looking small allocation alone cannot predict the next observation.
        card = self.cards[1]
        card.update(total_bytes=48*1024*gpu.MIB, used_bytes=400*gpu.MIB,
                    free_bytes=(48*1024-400)*gpu.MIB, utilization=0)
        self.node.devices[card["uuid"]] = dict(card)
        self.register(self.node, self.task, 2)
        self.assertTrue(self.node.prepare(self.task))
        group = self.node.choose(self.task, self.snapshot())
        self.assertEqual(len(group), 2)
        card.update(used_bytes=16384*gpu.MIB, free_bytes=32768*gpu.MIB, utilization=100)
        result = self.node.launch(self.task, self.ticket(), group, connected=True)
        self.assertEqual((result["state"], result["reason"]), ("not_started", "device"))
        self.worker.assert_not_called()
        self.assertFalse(self.held)
        self.assertTrue(self.node.ready(self.task))
