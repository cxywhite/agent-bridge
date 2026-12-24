"""Opt-in projections on a pinned Windows pairing. Never start a second receiver."""
import re
import subprocess
import sys
from uuid import uuid4

from . import diagnostics
from .protocol import dsh
from .protocol.core import Fault, digest, encoded, need, new_json, read_json, safe_path, uid

ERRORS = (Fault, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError,
          EOFError, subprocess.SubprocessError)


def selection(registry, target):
    need(registry and re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}',target), 'unregistered_observer')
    row = read_json(registry.parent/'scheduler'/('dsh-observe-'+target+'.json'))
    need(row['target']==target and row['schema']=='bridge-dsh-observer/1'
         and re.fullmatch('[0-9]{8}-[a-z0-9]{1,16}', row['batch'])
         and all(re.fullmatch('[0-9a-f]{64}',row[k]) for k in ('pin','binding','plan')),
         'invalid_observer_selection')
    return row


def receipt_path(registry, target, op):
    return safe_path(registry.parent/'scheduler'/('dsh-checks-'+target+'-'+uid(op)+'.json'))


def send(root, registry, adapter, args):
    with diagnostics.during('local_input', 'not_submitted'):
        need(args.text is not None and getattr(args,'message_format','v2')=='v2' and args.operation_id,
             'checks_require_text_and_operation_id')
        selection(registry,args.target)
        op = uid(args.operation_id)
        keys = dsh.identifiers(args.checks)
        text = dsh.prompt(args.text, keys)
        cmd = [sys.executable,'-B',str(adapter),'--target',args.target,args.action,'--operation-id',op]
        if args.action=='ask':
            need(args.context and args.project and args.task, 'missing_check_context')
            cmd.extend(['--context',args.context,'--project',args.project,'--task',args.task])
        else:
            cmd.extend(['--from-operation',uid(args.from_operation)])
        cmd.extend(['--text',text])
        path = receipt_path(registry,args.target,op)
        receipt = dict(operation_id=op, target=args.target, ids=args.checks,
                       pairing=digest(encoded(read_json(root/'protocol-v2.json'))))
        need(not path.exists(), 'query_original_operation_required')
        new_json(path,receipt)
    result = diagnostics.adapter(cmd,args,capture_tasks=True)
    need(result.get('operation_id')==op, 'operation_response_mismatch')
    return dsh.project(result,keys)


def observe(root, registry, args, row):
    from .scheduler import dispatch, field
    selected = selection(registry, args.target)
    endpoint = dispatch.endpoint(registry.parent/'gpu-live', args.target, registry)
    path = safe_path(root/'deployment-plan.private.json')
    need(path.stat().st_size <= 1048576, 'observer_plan_changed')
    from .protocol.core import strict_json_loads
    raw = path.read_bytes()
    need(digest(raw) == selected['plan'], 'observer_plan_changed')
    plan = strict_json_loads(raw)
    binding = read_json(root/'protocol-v2.json')
    need(plan['pair_id']==binding['pair_id'] and digest(plan['container_id'].encode())==endpoint[1],
         'observer_pair_changed')
    nonce = uuid4().hex
    answer_sha = digest(row['answer'].encode()) if row['status']=='agent_completed' else None
    result = field.request(endpoint, selected['batch'], 'progress', pin=selected['pin'],
                           base=plan['remote_base'], binding=selected['binding'],
                           operation_id=args.operation_id, nonce=nonce, answer_sha=answer_sha)
    need(result['operation_id']==args.operation_id and result['nonce']==nonce and result['submitted'] is False,
         'observer_response_mismatch')
    detail = result['evidence']
    need(detail['source']=='receiver_markers' and 1<=len(detail['stages'])<=4
         and detail['latest']==detail['stages'][-1], 'invalid_observer_result')
    return detail


def receive(root, registry, adapter, args):
    live = getattr(args,'observe_progress',False)
    after = getattr(args,'after_seq',None)
    need(after is None or live and after >= 0, 'after_seq_requires_progress')
    cmd = [sys.executable,'-B',str(adapter),'--target',args.target]
    request = [args.action,'--operation-id',uid(args.operation_id)]
    if args.action=='wait':
        request.extend(['--timeout',str(args.timeout)])
        row = diagnostics.adapter(cmd+request,args)
    else:
        row = diagnostics.adapter(cmd+request,args,capture_tasks=True)
    need(isinstance(row,dict) and row.get('operation_id')==args.operation_id, 'operation_response_mismatch')
    try:
        path = receipt_path(registry,args.target,args.operation_id)
        if path.is_file():
            record = read_json(path)
            need(record['operation_id']==args.operation_id and record['target']==args.target
                 and record['pairing']==digest(encoded(read_json(root/'protocol-v2.json'))),
                 'check_registration_changed')
            row = dsh.project(row,dsh.identifiers(record['ids']))
    except ERRORS:
        row['check_result'] = dict(state='registration_unverified', decision_ready=False)
    if live:
        info = row['wait']
        if after is not None and type(row.get('seq')) is int:
            info['event_advanced'] = row['seq']>after
        try:
            status = diagnostics.adapter(cmd+['status'],args,capture_tasks=True)
            if status.get('target_label') in (None,args.target) and type(status.get('connected')) is bool:
                info.update(connected=status['connected'], connection_source='broker_status')
        except ERRORS:
            info['connected'] = None
        try:
            detail = observe(root,registry,args,row)
            info.update(progress=detail['latest']['stage'],business_progress=detail,
                        progress_source=detail['source'])
        except ERRORS as exc:
            code = str(exc) if isinstance(exc,Fault) and str(exc) in (
                'ssh_maxstartups','ssh_banner_timeout','ssh_banner_closed','ssh_identity_rejected',
                'observer_plan_changed','observer_pair_changed','timeout') else 'progress_unverified'
            info['progress_error'] = code
    return row
