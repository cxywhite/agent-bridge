"""Read-only DSH evidence and an explicit check contract for outcome/1 peers."""
import math
from pathlib import Path
import re
import stat
import time

from . import checks
from .core import Fault, digest, encoded, need, safe_path, strict_json_loads, uid


def identifiers(raw):
    keys = raw.split(',')
    need(1 <= len(keys) <= 32 and len(set(keys)) == len(keys)
         and all(re.fullmatch('[a-z][a-z0-9_]{0,63}', k) for k in keys), 'invalid_check_ids')
    return keys


def prompt(text, keys):
    need(type(text) is str and text.strip(), 'checks_text_required')
    example = '|'.join(key+'=unavailable,not_observed' for key in keys)
    value = (text + '\n本回合仍只返回原有 JSON 的 state、summary、artifactPaths 三个字段。'
             'summary 必须是单行字符串，使用下列格式和标识顺序，逐项替换示例状态及原因，末尾给出简短真实依据。'
             '状态限 passed/failed/blocked/unavailable/partial/unsupported/not_requested，'
             '原因用小写英文下划线代码，未执行不可报通过。\nBCHK1|' + example + '|简短依据')
    need(len(value.encode()) <= 32768, 'checks_prompt_too_large')
    return value


def project(row, keys):
    """Keep the original summary, artifacts, usage and task state intact."""
    if row.get('status') != 'agent_completed':
        return row
    report = row.get('task_result')
    if not isinstance(report, dict) or 'checks' in report:
        return row
    try:
        need(report.get('verified') is False and report.get('evidence') == 'agent_reported',
             'unclassified_check_reply')
        raw = report.get('summary')
        need(type(raw) is str and len(raw.encode()) <= 65536, 'invalid_check_reply')
        fields = raw.split('|', len(keys)+1)
        need(len(fields) == len(keys)+2 and fields[0] == 'BCHK1' and fields[-1].strip(),
             'invalid_check_reply')
        facts = []
        for key, field in zip(keys,fields[1:-1]):
            name, pair = field.split('=')
            state, reason = pair.split(',')
            need(key == name, 'unexpected_check')
            facts.append(dict(id=name,state=state,reason=reason,observed_at=None))
        items = checks.validate(facts)
        report = dict(report, checks=items, checks_schema=checks.SCHEMA,
                      check_summary=fields[-1], checks_transport='outcome_1_summary')
        return dict(row, task_result=report, check_result=dict(state='reported', decision_ready=False,
                    incomplete=[x['id'] for x in items if x['state'] != 'passed']))
    except (Fault, ValueError, TypeError):
        return dict(row, check_result=dict(state='unclassified',decision_ready=False,incomplete=keys))


def markers(start, opened, finished, completed, *, answer_sha=None, now=None):
    """Only emit stages and timestamps. The agent session and PID stay on the node."""
    now = time.time() if now is None else now
    pid = start['pid']
    need(type(pid) is int and pid > 0, 'invalid_dsh_pid')
    events = []
    def record(stage, stamp):
        need(type(stamp) in (int,float) and math.isfinite(stamp) and 0 < stamp <= now+1
             and (not events or events[-1]['observed_at'] <= stamp), 'invalid_dsh_time')
        events.append(dict(stage=stage, observed_at=stamp))
    record('process_started',start['started_at'])
    if opened:
        need(opened['pid']==pid and type(opened['pid']) is int and opened['session_id'], 'dsh_session_mismatch')
        record('session_opened',opened['observed_at'])
    if finished:
        item, stamp = finished
        need(item['pid']==pid and type(item['pid']) is int, 'dsh_process_mismatch')
        record('process_finished',stamp)
    if completed:
        need(opened and finished and item['exit_code']==0 and opened['session_id']==completed['session_id']
             and (answer_sha is None or completed['answer_sha256']==answer_sha), 'dsh_completion_mismatch')
        record('reply_recorded',completed['completed_at'])
    return dict(source='receiver_markers', stages=events, latest=events[-1],
                checked_items=None, total_items=None, heartbeat=None)


def read_markers(packet, identity):
    """Fixed filenames in the original pairing. No journal scan or command from a task."""
    need(set(packet)=={'target','node','batch','mode','pin','base','binding','operation_id','answer_sha','nonce'}
         and packet['mode']=='progress' and re.fullmatch('[0-9a-f]{32}', packet['nonce']), 'invalid_progress_probe')
    root = safe_path(Path(packet['base']))
    need(root.is_relative_to('/root/test_agent/work') or root.is_relative_to('/root/test_agent/tmp'),
         'invalid_receiver_root')
    op = uid(packet['operation_id'])
    folder = safe_path(root/'state'/'agent-runs-v2'/op)
    for path in (root,root/'state',folder.parent,folder):
        info = path.lstat()
        need(stat.S_ISDIR(info.st_mode) and info.st_uid==0 and not info.st_mode & 0o022
             and info.st_dev==Path('/').stat().st_dev, 'invalid_receiver_directory')
    def read(path, optional=False):
        try:
            info = safe_path(path).lstat()
        except FileNotFoundError:
            if optional:
                return None
            raise
        need(stat.S_ISREG(info.st_mode) and info.st_uid==0 and not info.st_mode & 0o022
             and info.st_nlink==1 and info.st_size<=65536, 'invalid_receiver_marker')
        with path.open('rb') as stream:
            data = stream.read(65537)
        after = path.lstat()
        need(len(data)==info.st_size and info.st_ino==after.st_ino and info.st_mtime_ns==after.st_mtime_ns,
             'receiver_marker_changed')
        return strict_json_loads(data), info.st_mtime
    binding,_ = read(root/'protocol-v2.json')
    need(binding['container_id_sha256']==identity and binding['target_label']==packet['target']
         and digest(encoded(binding))==packet['binding'], 'receiver_binding_changed')
    start,_ = read(folder/'process-started.json')
    opened = read(folder/'session-opened.json', True)
    finished = read(folder/'process-finished.json', True)
    completed = read(folder/'completed.json', True)
    evidence = markers(start, opened[0] if opened else None, finished, completed[0] if completed else None,
                       answer_sha=packet['answer_sha'])
    return dict(evidence=evidence,operation_id=op,nonce=packet['nonce'],submitted=False)
