"""Dual-result receiver candidate for the existing persistent DSH engine.

The embedding service supplies its reviewed engine module and marker reader.
No installer, daemon, session store, transport or independent runner lives here.
"""
import threading
import uuid

from . import message_v2
from .core import Fault, digest, encoded


def receiver_type(legacy, progress_reader):
    """Keep the existing /1 path and event kinds so the old reader can replay them."""
    class Receiver(legacy.StructuredEngine):
        def handle(self, request, sink):
            action = request.get('action')
            result = super().handle(request,sink)
            if action in ('hello','capabilities'):
                card = result['capabilities'] if action=='hello' else result
                card['response_formats'] = list(message_v2.RESPONSES)
                if progress_reader:
                    card['features'] = [*card['features'],'query_dsh_stages']
            if action=='query' and progress_reader and result.get('status') in ('running','agent_completed'):
                try:
                    op = result['operation_id']
                    answer = digest(result['answer'].encode()) if result.get('answer') else None
                    detail = progress_reader(op,answer)
                    if detail and len(encoded(detail))<=2048 and len(encoded(result))+2112<legacy.MAX_TEXT*15:
                        result = dict(result,dsh_progress=detail)
                except (OSError,KeyError,Fault,ValueError,TypeError,legacy.Fault):
                    pass
            return result

        def submit_structured(self, envelope):
            try:
                task = message_v2.validate(envelope,self.binding['target_label'],self.binding['policy_ref'])
            except (Fault,KeyError,TypeError,ValueError,RecursionError) as exc:
                raise legacy.Fault('invalid_structured_message') from exc
            if task['response']=='structured-outcome/1':
                return super().submit_structured(envelope)
            op,conv = envelope['operationId'],envelope['conversationId']
            mid,signature = envelope['message']['messageId'],digest(encoded(envelope))
            pair = uuid.UUID(self.binding['pair_id'])
            with self.mutex:
                if op in self.operations:
                    legacy.need(self.operations[op]['request_hash']==signature,'operation_conflict')
                    return self.view(op)
                legacy.need(mid not in self.message_ids,'message_identity_conflict')
                legacy.need(conv not in self.busy,'conversation_busy_or_unknown')
                legacy.need(sum(x['status'] in ('accepted','running') for x in self.operations.values())<4,
                            'worker_capacity')
                for ref in task['inputs']:
                    legacy.describe(self.incoming,ref['transferId'],ref['manifestSha256'])
                self._record('accepted',operation_id=op,conversation_id=conv,request_hash=signature,
                             envelope=envelope,message_format=message_v2.FORMAT,message_id=mid,
                             task_id=str(uuid.uuid5(pair,op+':task')),context_id=str(uuid.uuid5(pair,conv+':context')),
                             task_state='submitted')
                threading.Thread(target=self._run_checks,args=(op,conv,task,self.sessions.get(conv)),
                                 daemon=True).start()
                return self.view(op)

        def _run_checks(self, op, conv, task, previous):
            self._record('running',operation_id=op,conversation_id=conv,task_state='working')
            try:
                inputs = [legacy.describe(self.incoming,x['transferId'],x['manifestSha256'],True)
                          for x in task['inputs']]
                prompt = message_v2.render(task,inputs,self.task_root)
                reply = self.structured_runner(op,conv,prompt,previous)
                session,answer = reply
                legacy.need(isinstance(session,str) and isinstance(answer,str)
                            and len(answer.encode())<=legacy.MAX_TEXT*2,'invalid_agent_result')
                report = message_v2.outcome(answer,task['response'])
                result = dict(operation_id=op,conversation_id=conv,agent_session=session,answer=answer,
                              task_state=report['state'],task_result=report,
                              input_artifacts=[legacy.public_descriptor(x,op,self.binding['pair_id']) for x in inputs])
                if hasattr(legacy,'MAX_FRAME'):
                    try:
                        usage = getattr(reply,'usage_receipt',None)
                        if (usage is not None and len(encoded(usage))<=legacy.MAX_FRAME//8
                                and len(encoded(result))<=legacy.MAX_FRAME*5//8):
                            result['usage_receipt'] = usage
                    except (TypeError,ValueError,RecursionError):
                        pass
            except Exception as exc:
                self._record('execution_unknown',operation_id=op,conversation_id=conv,
                             reason=type(exc).__name__,task_state='execution_unknown')
                return
            self._record('agent_completed',**result)

    return Receiver
