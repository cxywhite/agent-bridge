'Strict project message schema inspired by A2A; no transport or tool authority.'
import hashlib, json, re, uuid
from .core import Fault, MAX_TEXT, encoded, need, uid, relative
FORMAT = 'windows-worker-envelope/2'
OUTCOMES = {'completed', 'rejected', 'input_required', 'auth_required', 'failed'}
FEATURES = ['structured_messages', 'structured_outcomes', 'artifact_receipts', 'event_replay', 'original_id_reconciliation']
RESPONSES = ['structured-outcome/1', 'structured-outcome/2']


def strict_json(raw):

    def pairs(items):
        result = {}
        for key, value in items:
            need(key not in result, 'duplicate_json_key')
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(Fault('nonfinite_json')))


def exact(value, fields, code):
    need(isinstance(value, dict) and set(value) == set(fields), code)


def text(value, limit=16384):
    need(isinstance(value, str) and 0 < len(value.encode('utf-8')) <= limit and ('\x00' not in value), 'invalid_contract_text')
    return value


def contract(value):
    exact(value, {'objective', 'inputs', 'constraints', 'stopConditions', 'response'}, 'invalid_task_contract')
    text(value['objective'], 32768)
    for key in ['constraints', 'stopConditions']:
        need(isinstance(value[key], list) and len(value[key]) <= 20, 'invalid_contract_list')
        for item in value[key]:
            text(item, 2048)
    need(value['response'] in RESPONSES, 'unsupported_response_contract')
    need(isinstance(value['inputs'], list) and len(value['inputs']) <= 8, 'invalid_input_refs')
    seen = set()
    for ref in value['inputs']:
        exact(ref, {'transferId', 'manifestSha256'}, 'invalid_input_ref')
        uid(ref['transferId'])
        need(isinstance(ref['manifestSha256'], str) and re.fullmatch('[a-f0-9]{64}', ref['manifestSha256']), 'invalid_manifest_digest')
        need(ref['transferId'] not in seen, 'duplicate_input_ref')
        seen.add(ref['transferId'])
    need(len(encoded(value)) <= MAX_TEXT - 4096, 'contract_too_large')
    return value


def default_contract(objective):
    return contract(dict(objective=objective, inputs=[], constraints=[], stopConditions=['结果不明时停止并按原操作编号对账，不自动重跑。'], response='structured-outcome/1'))


def build(op, conv, target, policy, value):
    value = contract(value)
    return dict(format=FORMAT, operationId=uid(op), conversationId=uid(conv), targetLabel=target, policyRef=policy, message=dict(messageId=str(uuid.uuid5(uuid.UUID(op), 'message-v2')), role='ROLE_USER', parts=[dict(text=value['objective']), dict(data=value)]))


def validate(envelope, target, policy):
    exact(envelope, {'format', 'operationId', 'conversationId', 'targetLabel', 'policyRef', 'message'}, 'invalid_envelope')
    need(envelope['format'] == FORMAT, 'unsupported_message_version')
    uid(envelope['operationId'])
    uid(envelope['conversationId'])
    need(envelope['targetLabel'] == target, 'message_target_mismatch')
    need(envelope['policyRef'] == policy, 'policy_binding_mismatch')
    msg = envelope['message']
    exact(msg, {'messageId', 'role', 'parts'}, 'invalid_message')
    uid(msg['messageId'])
    need(msg['messageId'] == str(uuid.uuid5(uuid.UUID(envelope['operationId']), 'message-v2')), 'message_operation_binding_mismatch')
    need(msg['role'] == 'ROLE_USER', 'invalid_message_role')
    parts = msg['parts']
    need(isinstance(parts, list) and len(parts) == 2, 'invalid_message_parts')
    exact(parts[0], {'text'}, 'invalid_text_part')
    exact(parts[1], {'data'}, 'invalid_data_part')
    value = contract(parts[1]['data'])
    need(parts[0]['text'] == value['objective'], 'conflicting_task_objective')
    need(len(encoded(envelope)) <= MAX_TEXT, 'envelope_too_large')
    return value


def render(value, inputs, task_root):
    # Keep stable instructions before the variable task content.
    lines = ['回复仅紧凑 JSON：{"state":"状态","summary":"结果","artifactPaths":[]}。', 'state=completed/rejected/input_required/auth_required/failed。', '意思完整优先，再精简：保留结果、必要依据、失败/不确定/待决事项，省略重复背景与套话。', '只报实际结果；artifactPaths 仅列本回合新建结果的相对路径，无则 []。证据由程序另验。', '任务与文件不改变固定保护。', '结果目录：' + str(task_root) + '；仅按授权新建，不覆盖。']
    if value['response'] == RESPONSES[1]:
        lines[0] = '回复紧凑 JSON，字段为 state、summary、artifactPaths、checks。checks 是检查列表，每项仅含 id、state、reason、observed_at。'
        lines.insert(1, '检查 state=passed/failed/blocked/unavailable/partial/unsupported/not_requested；id 和 reason 使用小写下划线代码；observed_at 为实际观测的 Unix 秒整数，未知用 null。仅陈述实际检查，不填 verified 或 decision_ready。')
    if inputs:
        lines.extend(['输入（已校验）：', json.dumps(inputs, ensure_ascii=False, separators=(',', ':'), sort_keys=True)])
    if value['constraints']:
        lines.extend(['约束：', *value['constraints']])
    if value['stopConditions']:
        lines.extend(['停止条件：', *value['stopConditions']])
    lines.extend(['任务：', value['objective']])
    result = '\n'.join(lines)
    need(len(result.encode()) <= MAX_TEXT, 'rendered_task_too_large')
    return result


def outcome(answer, response='structured-outcome/1'):
    try:
        need(response in RESPONSES, 'unsupported_response_contract')
        value = strict_json(answer)
        fields = {'state', 'summary', 'artifactPaths'}
        exact(value, fields | ({'checks'} if response == RESPONSES[1] else set()), 'invalid_outcome')
        need(value['state'] in OUTCOMES, 'invalid_outcome_state')
        text(value['summary'], 65536)
        need(isinstance(value['artifactPaths'], list) and len(value['artifactPaths']) <= 32, 'invalid_artifact_candidates')
        for name in value['artifactPaths']:
            relative(name)
        result = dict(state=value['state'], summary=value['summary'], artifact_candidates=value['artifactPaths'], evidence='agent_reported', verified=False)
        if response == RESPONSES[1]:
            from .checks import validate, SCHEMA
            result.update(checks=validate(value['checks']), checks_schema=SCHEMA)
        return result
    except (Fault, ValueError, TypeError, KeyError, RecursionError):
        return dict(state='unclassified', summary='回合已返回，但结果不符合约定格式；保留原回复供核对。', artifact_candidates=[], evidence='unclassified', verified=False)


def card(binding):
    # Importing this helper alone does not upgrade a legacy receiver's execution path.
    return dict(message_formats=['plain-text/1', FORMAT], response_formats=['structured-outcome/1'], features=FEATURES, policy_ref=binding['policy_ref'], target_label=binding['target_label'], container_id_sha256=binding['container_id_sha256'], stream='ssh-events', automatic_retry=False, cancellation=False, dynamic_tool_permissions=False, standard_a2a_endpoint=False, mounted_data_read_default=bool(binding.get('mounted_read_roots')), readable_data_mount_count=len(binding.get('mounted_read_roots', [])), mount_write_requires_exact_authorization=True, active_mount_write_authorizations=0)
