"""Linux native adapters. Translate only an explicit set of supported actions."""
import json
from pathlib import Path
import re
import subprocess
import sys
import uuid

from agent_bridge import diagnostics
from agent_bridge.protocol.core import digest, need, safe_path, uid, new_json, read_json

# Isolated interpreter, only the reviewed client's own folder is added.
START = ("import sys,runpy,os; sys.argv=sys.argv[1:]; "
         "sys.path.insert(0,os.path.dirname(sys.argv[0])); "
         "runpy.run_path(sys.argv[0], run_name='__main__')")
ACTIONS = {
    "directory": ("status", "tasks", "ask", "wait"),
    "mailbox": ("status", "ask", "wait"),
    "peer": ("peer-plan", "peer-query", "peer-wait", "peer-send"),
}
DATA = ("plan-transfer", "transfer-status", "resume-transfer")


def verify(route):
    need(sys.platform == "linux", "linux_required")
    mode = route["kind"]
    need(mode in ACTIONS, "unknown_native_backend")
    for label in ("messages", "data") if mode != "peer" else ("messages",):
        part = route[label]
        base = safe_path(part["path"])
        need(Path(part["path"]).is_absolute() and base.is_dir(), "bad_client_directory")
        required = ({"client.py", "common.py", "features.py", "transport.py"} if label == "data"
                    else {"peer.py"} if mode == "peer"
                    else {"mail_request.py", "agent_mail.py", "session_ctl.py", "events.py"})
        if mode == "directory" and label == "messages":
            required.update({"directory_store.py", "task_directory.py"})
        need(required <= part["files"].keys(), "missing_client_pin")
        for name, expected in part["files"].items():
            need(re.fullmatch(r"[a-zA-Z0-9_]+\.py", name), "bad_module_name")
            path = safe_path(base / name)
            need(path.is_file() and path.stat().st_size <= 4194304 and
                 digest(path.read_bytes()) == expected, "native_client_changed")
    if mode != "peer":
        cfg = safe_path(route["session"])
        need(cfg.is_file() and safe_path(route["data_config"]).is_file(),
             "route_configuration_missing")
        if mode == "mailbox":
            mailbox = safe_path(route["mailbox"])
            need(mailbox.is_dir() and mailbox.parent == cfg.parent, "mailbox_missing")


def value(text):
    need(isinstance(text, str) and text.strip() and "\x00" not in text, "missing_argument")
    return text


def command(route, args):
    """Build argv only. Keep all native identifiers unchanged."""
    mode = route["kind"]
    need(args.target == route["target"], "native_target_mismatch")
    action = args.action
    supported = ACTIONS[mode] + (() if mode == "peer" else DATA)
    need(action in supported, "unsupported_native_action")
    msg = Path(route["messages"]["path"])
    if action in DATA:
        entry = Path(route["data"]["path"]) / "client.py"
        base = [str(entry), "--config", route["data_config"]]
        if action == "plan-transfer":
            source = safe_path(args.source)
            need(args.source.is_absolute() and source.is_dir(), "absolute_source_directory_required")
            return base + ["plan", "--source", str(source), "--label=" + value(args.label)]
        tid = args.transfer_id
        need(re.fullmatch("[0-9a-f]{32}", tid), "native_transfer_id_required")
        if action == "transfer-status":
            return base + ["status", tid] + (["--remote"] if args.remote else [])
        return base + ["run", tid, "--attempts", "1"]
    if mode == "peer":
        need(value(args.context).lower() != "default", "independent_context_required")
        base = [str(msg / "peer.py"), "--context=" + value(args.context)]
        if action == "peer-plan":
            path = safe_path(args.task_file)
            need(path.is_file() and path.stat().st_size <= 65536, "invalid_contract")
            return base + ["plan", "--backend", "windows-reverse", "--contract", str(path)]
        op = uid(args.operation_id)
        # Restrict this route to reverse plans produced by this adapter.
        saved = read_json(Path(route["plans"]) / (op + ".json"))
        need(saved == {"operation_id": op, "backend": "windows-reverse",
                       "owner": digest(value(args.context).encode())}, "reverse_plan_mismatch")
        return base + [action[5:], "--operation", op]
    if action == "status":
        return [str(msg / "session_ctl.py"), "--config", route["session"], "status"]
    if mode == "directory":
        need(not getattr(args, "conversation", None), "directory_uses_registered_conversation")
        base = [str(msg / "task_directory.py")]
        if action == "tasks":
            return base + ["list"]
        if action == "wait":
            return base + ["wait", "--operation", uid(args.operation_id), "--timeout", str(args.timeout)]
    else:
        base = [str(msg / "mail_request.py"), "--root",
                str(safe_path(route["mailbox"])),
                "--session-config", route["session"]]
        if action == "wait":
            return base + ["--timeout", str(args.timeout), "wait", "--message-id", uid(args.operation_id)]
    need(args.text is not None and args.task_file is None and args.message_format == "v2",
         "native_text_only")
    context = value(args.context)
    need(context.lower() != "default", "independent_context_required")
    project, task = value(args.project), value(args.task)
    operation = uid(args.operation_id) if args.operation_id else str(uuid.uuid4())
    if mode == "directory":
        return base + ["--context=" + context, "ask", "--project=" + project, "--task=" + task,
                       "--operation", operation, "--text=" + value(args.text), "--no-wait"]
    # A mailbox request has both a client idempotency ID and a receiver message ID.
    # The latter must be retained for wait. Do not guess a saved conversation.
    need(args.conversation is not None, "explicit_mailbox_conversation_required")
    return base + ["ask", "--token", operation, "--conversation", uid(args.conversation),
                   "--text=" + value(args.text), "--no-wait"]


def run(route, args):
    with diagnostics.during("local_binding", "not_submitted"):
        verify(route)
    if args.action in ("check", "capabilities"):
        return {"target": args.target, "client": route["kind"], "binding": "local_files_verified",
                "network": False, "actions": list(ACTIONS[route["kind"]]) +
                ([] if route["kind"] == "peer" else list(DATA))}
    argv = command(route, args)
    cmd = [sys.executable, "-I", "-B", "-c", START, *argv]
    if args.action == "peer-plan":
        folder = safe_path(route["plans"])
        need(folder.is_dir(), "plan_directory_missing")
        response = subprocess.run(cmd, cwd=Path(argv[0]).parent, stdout=subprocess.PIPE)
        if response.returncode:
            return response.returncode
        report = json.loads(response.stdout)
        need(report["backend"] == "windows-reverse" and report["state"] == "planned",
             "unexpected_backend")
        op = uid(report["operation_id"])
        new_json(folder / (op + ".json"), dict(operation_id=op, backend="windows-reverse",
                                                owner=digest(value(args.context).encode())))
        return report
    return subprocess.run(cmd, cwd=Path(argv[0]).parent, check=False).returncode
