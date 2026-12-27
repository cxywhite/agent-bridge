"""Bounded, public CLI metadata. Never include exception text from an OS or a peer."""
from contextlib import contextmanager
import re
import subprocess
import sys
import time

from .protocol.core import Fault, strict_json_loads, uid


STAGES = {"local_binding", "local_input", "broker_ipc", "adapter_start", "transport",
          "remote_policy", "unknown"}
SUBMISSION = {"submitted", "not_submitted", "unknown"}
READ_ONLY = {"check", "status", "tasks", "capabilities", "query", "wait", "transfer-status",
             "peer-query", "peer-wait", "gpu-readiness", "gpu-preflight", "gpu-pool-status",
             "gpu-completion", "gpu-receive", "gpu-inspect", "env-preflight"}
POLICY = {"action_denied", "policy_denied", "remote_policy_denied", "data_action_denied"}
CONNECTION = {"connection_unavailable", "connection_closed", "response_unknown",
              "connection_unavailable_before_submission"}
# Older adapters may return arbitrary exception strings. Only relay known
# identifiers from unstructured or legacy sources.
LEGACY_ERRORS = POLICY | CONNECTION | {
    "PermissionError", "FileNotFoundError", "FileExistsError", "OSError", "TimeoutExpired",
    "TimeoutError", "ConnectionError", "ConnectionResetError", "BrokenPipeError", "EOFError",
    "ValueError", "KeyError", "TypeError", "operation_conflict", "unknown_operation",
    "query_original_operation_required", "conversation_has_unresolved_operation_use_original_id",
    "local_response_unknown_query_original_operation", "broker_start_failed_check_retained_log",
    "query_original_operation_before_continuing", "continuation_operation_not_in_this_pair",
    "capability_target_mismatch", "capability_container_mismatch", "capability_policy_mismatch",
    "wrong_pair", "wrong_target_identity", "required_capability_missing", "invalid_id",
    "invalid_timeout", "invalid_task_contract", "structured_protocol_not_supported",
    "delivery_unknown", "execution_unknown", "transfer_unknown", "invalid_transfer_id",
    "transfer_id_conflict", "transfer_plan_mismatch", "local_path_outside_authorized_roots",
}


@contextmanager
def during(stage, submission="unknown"):
    try:
        yield
    except (Fault, OSError, EOFError, KeyError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        if not hasattr(exc, "stage"):
            exc.stage, exc.submission = stage, submission
        raise


def identifier(value):
    try:
        return uid(value)
    except (Fault, ValueError):
        return None


def public_code(value):
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,95}", value):
        return value
    return "unclassified_error"


def describe(exc, action):
    error = public_code(str(exc)) if isinstance(exc, Fault) else type(exc).__name__
    stage = getattr(exc, "stage", "unknown")
    state = getattr(exc, "submission", "unknown")
    if action in READ_ONLY or error == "connection_unavailable_before_submission":
        state = "not_submitted"
    if stage == "unknown" and error in CONNECTION:
        stage = "transport"
    if error == "PermissionError":
        code, hint = "permission_denied", "check_local_access" if stage in (
            "local_binding", "local_input", "broker_ipc", "adapter_start") else "check_access_scope"
    elif error in ("TimeoutError", "TimeoutExpired", "response_unknown",
                   "local_response_unknown_query_original_operation"):
        code, hint = "timeout", "check_connection"
    elif stage == "remote_policy":
        code, hint = "remote_policy_denied", "check_remote_policy"
    else:
        code = error
        hint = {"local_binding": "check_binding", "local_input": "check_input",
                "broker_ipc": "check_local_broker", "transport": "check_connection"}.get(
                    stage, "inspect_local_diagnostics")
    if action == "gpu-queue-status" and code == "private_queue_directory_required":
        hint = "check_private_queue_directory"
    if state != "not_submitted" or action in ("wait", "query") and code == "timeout":
        hint = "reconcile_original_id"
    row = dict(error=error, code=code, stage=stage, submission_state=state, next_action=hint)
    if hasattr(exc, "transfer_progress"):
        row.update(progress=exc.transfer_progress, next_action="reconcile_original_transfer")
        if error in ("source_changed_after_plan", "existing_transfer_source_changed"):
            row["next_action"] = "stop_review_source"
    reason = getattr(exc, "transport_code", None)
    hop = getattr(exc, "failure_hop", None)
    if hop in ("gateway", "destination", "direct", "unknown"):
        row["failure_hop"] = hop
    if reason in ("ssh_maxstartups", "ssh_banner_closed", "ssh_banner_timeout", "ssh_identity_rejected",
                  "ssh_proxy_forward_failed", "timeout", "connection_closed", "connection_unavailable"):
        row.update(transport_code=reason, stage="transport", submission_retried=False)
    for key in ("operation_id", "transfer_id"):
        value = identifier(getattr(exc, key, None))
        if value:
            row[key] = value
    return row


def from_report(report, *, expected=None, legacy=False):
    """Only accept a structured error and explicit evidence from the local client."""
    code = public_code(report.get("error"))
    if legacy and code not in LEGACY_ERRORS:
        code = "unclassified_error"
    exc = Fault(code)
    stage, state = report.get("stage"), report.get("submission_state")
    exc.stage = stage if isinstance(stage, str) and stage in STAGES else "unknown"
    exc.submission = state if isinstance(state, str) and state in SUBMISSION else "unknown"
    if code in POLICY and exc.stage == "unknown":
        exc.stage = "remote_policy"
    op = identifier(report.get("operation_id"))
    if code != "unknown_operation" and (expected is None or op == expected):
        exc.operation_id = op
    exc.transfer_id = identifier(report.get("transfer_id"))
    return exc


def wait_result(row, elapsed, *, expired, connected=None, advanced=None, source="broker", heartbeat_age=None):
    """Terminal means that this wait must stop, including unresolved execution."""
    status = row.get("status")
    terminal = status in ("agent_completed", "execution_unknown")
    wait = dict(terminal=terminal, timed_out=False if terminal else expired,
                waited_seconds=round(elapsed, 6), source=source, connected=connected,
                event_advanced=advanced, progress="unknown")
    if heartbeat_age is not None:
        wait['heartbeat_age_seconds'] = round(heartbeat_age, 3)
    if 'progress_detail' in row:
        from .protocol.progress import validate
        detail = validate(row['progress_detail'])
        wait.update(progress=detail['stage'], business_progress=detail)
    if status in ("execution_unknown", "delivery_unknown"):
        wait["next_action"] = "reconcile_original_id"
    return dict(row, wait=wait)


def client_wait(row, op, elapsed, timeout):
    if row.get("operation_id") != op:
        raise Fault("wait_operation_mismatch")
    if "wait" in row:
        return row
    # Client time includes startup. It does not reveal the broker deadline.
    expired = True if elapsed >= timeout and row.get("status") in (
        "running", "accepted", "prepared", "delivery_unknown") else None
    return wait_result(row, elapsed, expired=expired, source="client_elapsed")


def adapter(cmd, args, *, capture_tasks=False):
    """One invocation of the existing Windows client. Preserve successful data verbatim."""
    started = time.monotonic()
    with during("adapter_start", "not_submitted"):
        proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode:
        for data in (proc.stderr, proc.stdout):
            try:
                report = strict_json_loads(data)
            except (Fault, ValueError, RecursionError):
                continue
            if isinstance(report, dict) and "error" in report:
                exc = from_report(report, expected=getattr(args, "operation_id", None), legacy=True)
                break
        else:
            exc = Fault("adapter_failed")
        exc.exit_code = proc.returncode
        raise exc
    if capture_tasks:
        return strict_json_loads(proc.stdout)
    if args.action == "wait":
        row = strict_json_loads(proc.stdout)
        if isinstance(row, dict) and "status" in row:
            return client_wait(row, args.operation_id, time.monotonic()-started, args.timeout)
    sys.stdout.buffer.write(proc.stdout)
    return proc.returncode
