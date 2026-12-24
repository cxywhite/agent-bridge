'Structured client requests; capability mismatch never downgrades silently.'
import threading, time, uuid
from agent_bridge.protocol.core import encoded, need, new_json, read_json, uid
from agent_bridge.protocol.message_v2 import FORMAT, build, contract, default_contract


def load_binding(root, config):
    path = root / 'protocol-v2.json'
    if not path.exists():
        return None
    binding = read_json(path)
    need(binding['pair_id'] == config['pair_id'], 'local_v2_pair_mismatch')
    return binding


def verify_peer(binding, result):
    if binding is None:
        return
    peer = result.get('capabilities', {})
    need(peer.get('target_label') == binding['target_label'], 'capability_target_mismatch')
    need(peer.get('container_id_sha256') == binding['container_id_sha256'], 'capability_container_mismatch')
    need(peer.get('policy_ref') == binding['policy_ref'], 'capability_policy_mismatch')
    need(FORMAT in peer.get('message_formats', []), 'structured_protocol_not_supported')
    need(set(['structured_messages', 'original_id_reconciliation']) <= set(peer.get('features', [])), 'required_capability_missing')


def verify_response(peer, response):
    need(response in peer.get('capabilities', {}).get('response_formats', ['structured-outcome/1']),
         'response_contract_not_supported')


def ask(broker, request):
    need(broker.v2_binding is not None, 'v2_not_configured')
    for field in ['context', 'project', 'task']:
        need(isinstance(request.get(field), str) and 0 < len(request[field]) <= 200, 'missing_or_invalid_' + field)
    need(not ('contract' in request and 'text' in request), 'ambiguous_task_input')
    value = contract(request['contract']) if 'contract' in request else default_contract(request.get('text'))
    op = uid(request.get('operation_id') or str(uuid.uuid4()))
    conv = str(uuid.uuid5(uuid.UUID(broker.config['pair_id']), encoded([request['context'], request['project'], request['task']]).decode()))
    envelope = build(op, conv, broker.v2_binding['target_label'], broker.v2_binding['policy_ref'], value)
    intent = dict(operation_id=op, conversation_id=conv, text=value['objective'], context=request['context'], project=request['project'], task=request['task'], envelope=envelope)
    with broker.cv:
        if op in broker.intents:
            need(broker.intents[op] == intent, 'operation_conflict')
            return broker.view(op)
        if not broker.manager.is_alive() and (not broker.stop.is_set()):
            broker.started = time.time()
            broker.deadline = time.monotonic() + broker.config.get('session_seconds', 43200)
            broker.manager = threading.Thread(target=broker.manage, daemon=True)
            broker.manager.start()
    need(broker.ready.wait(12), 'connection_unavailable_before_submission')
    verify_peer(broker.v2_binding, broker.peer)
    verify_response(broker.peer, value['response'])
    if value['inputs']:
        need('artifact_receipts' in broker.peer.get('capabilities', {}).get('features', []),
             'artifact_capability_missing')
    with broker.cv:
        need(not any((old['conversation_id'] == conv and broker.view(oid)['status'] != 'agent_completed' for oid, old in broker.intents.items())), 'conversation_has_unresolved_operation_use_original_id')
        broker.log.add('intent', operation_id=op, request=intent)
        broker.intents[op] = intent
    return broker.dispatch(op)


def wire_request(intent):
    if 'envelope' in intent:
        return dict(action='send-structured', envelope=intent['envelope'])
    return dict(action='send', operation_id=intent['operation_id'], conversation_id=intent['conversation_id'], text=intent['text'])


def link_artifact(root, call, op, tid):
    op = uid(op)
    tid = uid(tid)
    folder = root / 'artifact-links'
    folder.mkdir(exist_ok=True)
    path = folder / (op + '-' + tid + '.json')
    intent = dict(operation_id=op, transfer_id=tid)
    if path.exists():
        need(read_json(path) == intent, 'artifact_intent_conflict')
    else:
        new_json(path, intent)
    # Linking a receipt never submits a new task.
    return call(root, dict(action='attach-artifact', **intent))


def continue_task(broker, request):
    """Reuse an explicitly selected task; transmit only the new instruction."""
    allowed = {'action', 'from_operation', 'operation_id', 'text', 'contract'}
    need(set(request) <= allowed, 'continuation_routing_override_denied')
    original = uid(request['from_operation'])
    with broker.cv:
        need(original in broker.intents, 'continuation_operation_not_in_this_pair')
        previous = broker.intents[original]
        need(broker.view(original)['status'] == 'agent_completed', 'query_original_operation_before_continuing')
        routing = {key: previous[key] for key in ['context', 'project', 'task']}
    next_request = dict(action='ask', **routing)
    if 'operation_id' in request:
        need(uid(request['operation_id']) != original, 'continuation_needs_new_operation_id')
        next_request['operation_id'] = request['operation_id']
    for key in ['text', 'contract']:
        if key in request:
            next_request[key] = request[key]
    return ask(broker, next_request)
