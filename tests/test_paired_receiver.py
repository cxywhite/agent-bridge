"""Use private fixtures only. Real engine tests use injected, pinned node modules."""
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from uuid import uuid4

from agent_bridge.protocol import core, message_v2
from agent_bridge.protocol.paired_receiver import receiver_type


def exercise(root, legacy):
    bound=dict(pair_id=str(uuid4()),target_label='test',policy_ref='fixture',container_id_sha256='a'*64)
    calls,events=[],[]
    started,release,done=Event(),Event(),Event()
    class Reply(tuple):
        usage_receipt={'test_tokens':1}
    def run(op,conv,text,previous):
        calls.append(previous)
        data=dict(state='completed',summary='fixture',artifactPaths=[])
        if 'observed_at' in text:
            started.set()
            assert release.wait(6)
            data['checks']=[dict(id='gpu',state='blocked',reason='policy',observed_at=None)]
        return Reply(('fixture-session',json.dumps(data)))
    def sink(value):
        if 'event' in value:
            events.append(value['event']['kind'])
            if events[-1]=='agent_completed':
                done.set()
    def sample(op,answer):
        return dict(stage='session_opened' if answer is None else 'reply_recorded')
    def make(cls):
        return cls(root/'journal',None,bound,run,root/'incoming',root/'results')
    def send(receiver,op,version,objective='fixture'):
        task=dict(message_v2.default_contract(objective),response='structured-outcome/'+version)
        value=message_v2.build(op,conversation,'test','fixture',task)
        return receiver.handle(dict(action='send-structured',envelope=value),sink)
    first,second,conversation=[str(uuid4()) for _ in range(3)]
    old=make(legacy.StructuredEngine)
    old.handle(dict(action='hello'),sink)
    send(old,first,'1')
    assert done.wait(6)
    done.clear()
    events.clear()
    receiver=make(receiver_type(legacy,sample))
    hello=receiver.handle(dict(action='hello',after=3),sink)
    assert hello['capabilities']['response_formats']==message_v2.RESPONSES
    assert 'artifact_receipts' in hello['capabilities']['features']
    assert 'query_dsh_stages' in hello['capabilities']['features']
    assert send(receiver,first,'1')['status']=='agent_completed'
    send(receiver,second,'2')
    assert started.wait(6)
    request=dict(action='query',operation_id=second)
    running=receiver.handle(request,sink)
    assert running['status']=='running' and running['dsh_progress']['stage']=='session_opened'
    release.set()
    assert done.wait(6)
    row=receiver.handle(request,sink)
    assert row['status']=='agent_completed' and row['dsh_progress']['stage']=='reply_recorded'
    assert events==['accepted','running','agent_completed']
    assert row['task_result']['checks'][0]['verified'] is False
    assert row['task_result']['checks'][0]['state']=='blocked'
    if hasattr(legacy,'MAX_FRAME'):
        assert row['usage_receipt']==Reply.usage_receipt
    assert send(receiver,second,'2')['status']=='agent_completed'
    try:
        send(receiver,second,'2','changed')
    except legacy.Fault:
        pass
    else:
        raise AssertionError('conflicting intent')
    assert calls==[None,'fixture-session']
    restored=make(legacy.StructuredEngine)
    assert restored.view(second)['task_result']==row['task_result']
    assert restored.view(first)['status']=='agent_completed'
    assert restored.sessions[conversation]=='fixture-session' and not restored.busy
    return dict(checks=True,prior_session=True,usage=hasattr(legacy,'MAX_FRAME'),
                old_reader=True,progress=True,events=len(events),calls=len(calls))


class ReceiverTests(TestCase):
    def test_dual_engine_fixture(self):
        from support import fixture
        class Stub(core.Engine):
            def __init__(self,root,runner,binding,structured,incoming,results):
                self.message_ids={}
                self.structured_runner,self.incoming,self.task_root=structured,incoming,results
                super().__init__(root,runner,binding)
            def handle(self,request,sink):
                if request['action']=='send-structured':
                    return self.submit_structured(request['envelope'])
                result=super().handle(request,sink)
                if request['action']=='hello':
                    result['capabilities']=message_v2.card(self.binding)
                return result
            def submit_structured(self,envelope):
                self.runner=SimpleNamespace(run_operation=self.structured_runner)
                return self.submit(dict(envelope=envelope))
        legacy=SimpleNamespace(StructuredEngine=Stub,Fault=core.Fault,need=core.need,
                               MAX_TEXT=core.MAX_TEXT,MAX_FRAME=core.MAX_FRAME)
        self.assertTrue(exercise(Path(fixture()),legacy)['old_reader'])
