"""Agent Bridge: explicitly select a paired target."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from .sessions import client_v2
from .protocol.core import digest, Fault, encoded, need, read_json, safe_path, uid
from .protocol.message_v2 import contract, strict_json
from .routing import resolve, verify_binding


def parser():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--target", required=True, help="Exact target label from the pairing")
    p.add_argument("--state", type=Path, help="Provisioned runtime for the generic client")
    modes = p.add_subparsers(dest="action", required=True)
    modes.add_parser("check", help="Check local binding without opening a connection")
    for name in ("status", "tasks", "capabilities", "reconnect", "stop"):
        modes.add_parser(name)
    for name in ("ask", "continue-task"):
        cmd = modes.add_parser(name)
        if name == "ask":
            cmd.add_argument("--context", default=os.environ.get("CODEX_THREAD_ID"))
            cmd.add_argument("--project", required=True)
            cmd.add_argument("--task", required=True)
            cmd.add_argument("--message-format", choices=["v2", "legacy"], default="v2")
        else:
            cmd.add_argument("--from-operation", required=True)
        cmd.add_argument("--operation-id")
        body = cmd.add_mutually_exclusive_group(required=True)
        body.add_argument("--text")
        body.add_argument("--task-file", type=Path)
    for name in ("query", "wait", "dispatch"):
        cmd = modes.add_parser(name)
        cmd.add_argument("--operation-id", required=True)
        if name == "wait":
            cmd.add_argument("--timeout", type=float, default=180)
    for name in ("upload", "transfer-status", "resume-transfer", "download",
                 "publish-result", "link-artifact"):
        cmd = modes.add_parser(name)
        cmd.add_argument("--transfer-id", required=name not in ("upload", "publish-result"))
        if name == "upload":
            cmd.add_argument("--source", type=Path, required=True)
        if name == "download":
            cmd.add_argument("--destination", type=Path, required=True)
        if name == "publish-result":
            cmd.add_argument("--relative-path", required=True)
            cmd.add_argument("--operation-id")
        if name == "link-artifact":
            cmd.add_argument("--operation-id", required=True)
    plan = modes.add_parser("plan-transfer")
    plan.add_argument("--source", type=Path, required=True)
    plan.add_argument("--label", required=True)
    modes.choices["ask"].add_argument("--conversation")
    modes.choices["transfer-status"].add_argument("--remote", action="store_true")
    for name in ("peer-plan", "peer-send", "peer-query", "peer-wait"):
        sub = modes.add_parser(name)
        sub.add_argument("--context", default=os.environ.get("CODEX_THREAD_ID"))
        if name == "peer-plan":
            sub.add_argument("--task-file", type=Path, required=True)
        else:
            sub.add_argument("--operation-id", required=True)
    from . import gpu
    gpu.arguments(modes)
    from .scheduler import coordinator, planning
    planning.arguments(modes)
    coordinator.arguments(modes)
    for sub in modes.choices.values():
        sub.allow_abbrev = False
    return p


def execute(root, args):
    from .sessions.client import call
    from .transports import transfers as files

    action = args.action
    if action == "upload":
        plan = files.plan(root, args.source, args.transfer_id)
        return files.upload(root, plan)
    if action == "resume-transfer":
        tid = uid(args.transfer_id)
        plan = read_json(root / "transfers" / tid / "plan.json")
        need(plan["transfer_id"] == tid, "transfer_plan_mismatch")
        return files.upload(root, plan)
    if action == "download":
        return files.download(root, args.transfer_id, args.destination)
    if action == "transfer-status":
        tid = uid(args.transfer_id)
        with files.DataClient(files.runtime_config(root)) as wire:
            return wire.call(dict(action="status", transfer_id=tid))
    if action == "publish-result":
        receipt = files.publish_result(root, args.relative_path, args.transfer_id)
        if not args.operation_id:
            return receipt
        link = client_v2.link_artifact(root, call, args.operation_id, receipt["transfer_id"])
        return dict(receipt=receipt, artifact=link)
    if action == "link-artifact":
        return client_v2.link_artifact(root, call, args.operation_id, args.transfer_id)
    request = {k: v for k, v in vars(args).items()
               if k not in ("target", "state") and v is not None}
    if request.get("task_file"):
        path = safe_path(request.pop("task_file"))
        need(path.stat().st_size <= 65536, "task_file_too_large")
        request["contract"] = contract(strict_json(path.read_bytes()))
    return call(root, request, start=action != "stop")


def route(args, registry, argv):
    if args.action.startswith("gpu-queue-"):
        from .scheduler import coordinator
        return coordinator.run(args, registry)
    if args.action.startswith("gpu-"):
        from . import gpu
        return gpu.run(args, registry, route, parser)
    if args.action == "wait":
        need(0 < args.timeout <= 1800, "invalid_timeout")
    if registry is not None and registry.exists():
        need(args.state is None, "registered_routes_do_not_take_state")
        config = read_json(registry)
        need(config["platform"] == sys.platform, "wrong_local_platform")
        if config["kind"] == "native":
            from .platforms import native
            need(sys.platform == "linux", "linux_required")
            entry = config["routes"].get(args.target)
            need(entry and entry["target"] == args.target, "native_target_mismatch")
            return native.run(entry, args)
        need(config["kind"] == "pinned" and os.name == "nt", "wrong_route_type")
        legacy = safe_path(config["registry"])
        need(legacy.is_file() and digest(legacy.read_bytes()) == config["sha256"],
             "registry_changed")
        root, adapter = resolve(args.target, None, legacy)
    else:
        root, adapter = resolve(args.target, args.state, None)
    verify_binding(root, args.target)
    need(not args.action.startswith("peer-") and args.action != "plan-transfer" and
         getattr(args, "conversation", None) is None and not getattr(args, "remote", False),
         "native_action_only")
    if args.action == "check":
        return dict(target=args.target, binding="verified", network=False,
                    client="pinned" if adapter else "package")
    if adapter:
        # Reuse the existing broker and operation ledger. Never clone their state.
        return subprocess.run([sys.executable, "-B", str(adapter), *argv], check=False).returncode
    if sys.platform == "linux":
        from .platforms.linux import private_dir
        private_dir(root)
        os.umask(0o077)
    return execute(root, args)


def main(argv=None, *, registry=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parser().parse_args(argv)
    try:
        result = route(args, registry, argv)
        if type(result) is int:
            return result
        sys.stdout.buffer.write(encoded(result) + b"\n")
        return 0
    except (Fault, OSError, ValueError, TypeError, KeyError, EOFError) as exc:
        error = {"error": str(exc) if isinstance(exc, Fault) else type(exc).__name__}
        if hasattr(exc, "transfer_id"):
            error["transfer_id"] = exc.transfer_id
        print(json.dumps(error), file=sys.stderr)
        return 1
