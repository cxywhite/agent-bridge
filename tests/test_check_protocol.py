"""Result negotiation and progress under synthetic operation replay."""
import json
import time
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from agent_bridge.protocol import checks, message_v2, progress
from agent_bridge.protocol.core import Engine, Fault, Journal, read_json
from agent_bridge import diagnostics
from agent_bridge.sessions.broker import Broker, Simulated
from agent_bridge.sessions.client_v2 import verify_response
from support import fixture, pairing


class CheckProtocolTests(TestCase):
    def test_paired_markers_no_pid_session_or_forged_completion(self):
        from agent_bridge.protocol import dsh
        start = dict(pid=8123,started_at=21)
        opened = dict(pid=8123,session_id='private-session',observed_at=22)
        finished = (dict(pid=8123,exit_code=0),23)
        reply = dict(session_id='private-session',completed_at=24,answer_sha256='a'*64)
        facts = dsh.markers(start,opened,None,None)
        self.assertEqual(facts['latest']['stage'],'session_opened')
        self.assertNotIn('private-session',str(facts))
        self.assertNotIn('8123',str(facts))
        self.assertIsNone(facts['checked_items'])
        self.assertEqual(len(dsh.markers(start,opened,finished,reply,answer_sha='a'*64)['stages']),4)
        for change in [dict(opened=dict(opened,pid=2)), dict(answer_sha='b'*64),
                       dict(completed=dict(reply,completed_at=20)), dict(finished=None)]:
            with self.assertRaises(Fault):
                dsh.markers(**dict(dict(start=start,opened=opened,finished=finished,completed=reply),**change))

    def test_dsh_legacy_projection_is_explicit_and_cannot_claim_verification(self):
        from agent_bridge.protocol import dsh
        keys = dsh.identifiers('model,gpu')
        def project(summary):
            report = dict(state='completed',summary=summary,evidence='agent_reported',verified=False)
            return dsh.project(dict(status='agent_completed',task_result=report,usage_receipt='retained'),keys)
        good = 'BCHK1|model=passed,checked|gpu=blocked,policy|done'
        row = project(good)
        self.assertEqual(row['usage_receipt'],'retained')
        self.assertEqual(row['task_result']['summary'],good)
        self.assertEqual(row['check_result']['incomplete'],['gpu'])
        self.assertFalse(any(x['verified'] for x in row['task_result']['checks']))
        for raw in [good.replace('gpu=', 'model='),good.replace('blocked','verified'),
                    'BCHK1|model=passed,checked|done',good.replace('policy','policy,verified'),'ordinary']:
            result = project(raw)
            self.assertEqual(result['check_result']['state'],'unclassified')
            self.assertNotIn('checks',result['task_result'])
        for raw in ('x,x','model,','../data','a,'*50+'z'):
            with self.assertRaises(Fault):
                dsh.identifiers(raw)

    def test_new_results_roundtrip_through_broker_and_continue(self):
        root=fixture()
        pairing(root)
        binding=read_json(root/'protocol-v2.json')
        config=dict(read_json(root/'config.json'),backend='simulated',synthetic_only=True)
        seen=[]
        class Runner:
            def run_with_progress(self, op, conv, text, previous, emit):
                seen.append((op,previous))
                emit('checking_model_shards',1,2)
                return previous or 'synthetic-session',json.dumps(dict(state='completed',summary='partial inspection',
                    artifactPaths=[],checks=[dict(id='gpu',state='blocked',reason='maintenance_required',observed_at=1)]))
        class Peer(Simulated):
            def __init__(self,engine,sink):
                super().__init__(Engine(root/'v2-worker',Runner(),binding),sink)
        with patch('agent_bridge.sessions.broker.Simulated',Peer):
            broker=Broker(root,config)
            try:
                task=message_v2.default_contract('synthetic inspection')
                task['response']='structured-outcome/2'
                op=str(uuid4())
                request=dict(action='ask',context='fixture',project='test',task='observe',operation_id=op,contract=task)
                broker.handle(request)
                first=broker.handle(dict(action='wait',operation_id=op,timeout=5))
                self.assertEqual(first['status'],'agent_completed')
                self.assertEqual(first['task_result']['checks'][0]['state'],'blocked')
                self.assertFalse(first['task_result']['checks'][0]['verified'])
                broker.handle(request)
                nxt=str(uuid4())
                broker.handle(dict(action='continue-task',from_operation=op,operation_id=nxt,contract=task))
                second=broker.handle(dict(action='wait',operation_id=nxt,timeout=5))
                self.assertEqual(second['conversation_id'],first['conversation_id'])
                self.assertEqual(seen,[(op,None),(nxt,'synthetic-session')])
                with self.assertRaisesRegex(Fault,'artifact_capability_missing'):
                    broker.handle(dict(action='attach-artifact',operation_id=op,transfer_id=str(uuid4())))
            finally:
                broker.handle(dict(action='stop'))
                broker.manager.join(5)
                self.assertFalse(broker.manager.is_alive())

    def test_missing_capability_is_v1_only(self):
        verify_response({}, 'structured-outcome/1')
        with self.assertRaises(Fault):
            verify_response({}, 'structured-outcome/2')
        verify_response({'capabilities':{'response_formats':['structured-outcome/1','structured-outcome/2']}}, 'structured-outcome/2')

    def test_explicit_version_and_untrusted_claim(self):
        value = dict(state='completed', summary='checked', artifactPaths=[], checks=[
            dict(id='gpu', state='blocked', reason='maintenance_required', observed_at=1)])
        answer = json.dumps(value)
        self.assertEqual(message_v2.outcome(answer)['state'], 'unclassified')
        result = message_v2.outcome(answer, 'structured-outcome/2')
        self.assertEqual(result['checks'][0]['state'], 'blocked')
        self.assertFalse(result['checks'][0]['verified'])
        value['checks'][0]['verified'] = True
        self.assertEqual(message_v2.outcome(json.dumps(value), 'structured-outcome/2')['state'], 'unclassified')

    def test_decision_is_required_scope_and_time_bound(self):
        items = checks.validate([dict(id='gpu',state='passed',reason='sampled',observed_at=100)])
        self.assertFalse(checks.decision(items,['gpu'], now=101)['decision_ready'])
        self.assertTrue(checks.decision(items,['gpu'],trusted_ids=['gpu'],now=101)['decision_ready'])
        self.assertFalse(checks.decision(items,['gpu','memory'],trusted_ids=['gpu'],now=101)['decision_ready'])
        self.assertFalse(checks.decision(items,['gpu'],trusted_ids=['gpu'],now=106)['decision_ready'])
        with self.assertRaises(Fault):
            checks.validate([dict(id='gpu',state='passed',reason='x',observed_at=1)]*2)

    def test_progress_cap_before_sequence_allocation(self):
        rows = []
        ticks = [0]
        producer = progress.Producer(rows.append, lambda:ticks[0])
        for i in range(1000):
            ticks[0] += 1
            producer('checking',i,1000)
        self.assertEqual(len(rows),64)
        self.assertTrue(rows[-1]['truncated'])

    def test_late_progress_cannot_replace_terminal_in_engine_or_broker(self):
        root, op, conv = fixture(),str(uuid4()),str(uuid4())
        log=Journal(root/'events')
        log.add('accepted',operation_id=op,conversation_id=conv)
        log.add('agent_completed',operation_id=op,conversation_id=conv,agent_session='synthetic')
        row=dict(stage='checking',completed=1,total=2,observed_at=1,truncated=False)
        late=log.add('progress',operation_id=op,progress=row)
        engine=Engine(root,lambda *_:self.fail('replayed execution'))
        self.assertEqual(engine.view(op)['status'],'agent_completed')
        broker=object.__new__(Broker)
        broker.cursor=0
        broker.results={op:dict(status='agent_completed')}
        broker._apply(late)
        self.assertEqual(broker.results[op]['status'],'agent_completed')

    def test_structured_execution_preserves_id_and_reports_progress(self):
        op,conv=str(uuid4()),str(uuid4())
        binding=dict(target_label='test',policy_ref='policy',container_id_sha256='a'*64)
        executions=[]
        class Runner:
            def run_with_progress(self, operation, conversation, text, previous, emit):
                executions.append(operation)
                emit('checking',1,1)
                return 'synthetic',json.dumps(dict(state='completed',summary='ok',artifactPaths=[],checks=[]))
        engine=Engine(fixture(),Runner(),binding)
        task=message_v2.default_contract('inspect synthetic')
        task['response']='structured-outcome/2'
        env=message_v2.build(op,conv,'test','policy',task)
        req=dict(action='send-structured',envelope=env)
        engine.handle(req,lambda _:None)
        for _ in range(100):
            if engine.view(op)['status']=='agent_completed':
                break
            time.sleep(.005)
        row=engine.handle(req,lambda _:None)
        self.assertEqual(executions,[op])
        self.assertEqual(row['task_result']['checks_schema'],'bridge-checks/1')
        receipt=diagnostics.wait_result(row,.1,expired=False,connected=True,heartbeat_age=2)
        self.assertEqual(receipt['wait']['progress'],'checking')
        self.assertEqual(receipt['wait']['heartbeat_age_seconds'],2)
