"""Agent Bridge: explicitly select a paired target."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from . import diagnostics
from .sessions import client_v2
from .protocol.core import digest, Fault, encoded, need, read_json, safe_path, uid
from .protocol.message_v2 import contract, strict_json
from .routing import resolve, verify_binding


class CommandHelp(argparse.HelpFormatter):
    """Group discovery text without changing command names or parsing."""

    def _format_action(self, action):
        if not isinstance(action, argparse._SubParsersAction):
            return super()._format_action(action)
        descriptions = {item.dest: item.help for item in action._choices_actions}
        tasks = ("check", "capabilities", "tasks", "ask", "continue-task", "query", "wait", "status")
        files = ("upload", "transfer-status", "resume-transfer", "publish-result",
                 "link-artifact", "download", "plan-transfer", "gpu-receive")
        resources = ("gpu-preflight", "gpu-inspect", "gpu-llm", "gpu-completion") + tuple(
            name for name in action.choices if name.startswith("gpu-queue-"))
        known = set(tasks + files + resources)
        maintenance = tuple(name for name in action.choices if name not in known)
        groups = (("Tasks and connection", tasks), ("Files and receipts", files),
                  ("Resources and experiments", resources), ("Maintenance and compatibility", maintenance))
        lines = []
        for title, names in groups:
            lines.append(" " * self._current_indent + title + "\n")
            for name in names:
                description = descriptions.get(name) or "See this command's --help"
                prefix = " " * (self._current_indent + 2) + name.ljust(23)
                wrapped = self._split_lines(description, max(24, self._width - len(prefix)))
                lines.append(prefix + ("\n" + " " * len(prefix)).join(wrapped) + "\n")
            lines.append("\n")
        return "".join(lines)


def parser():
    p = argparse.ArgumentParser(
        description="Delegate experiments, continue tasks and recover recorded results.\n"
                    "Start with check, tasks, ask and wait. Use query after a disconnect.",
        formatter_class=CommandHelp, allow_abbrev=False,
        epilog="Command help: bridge.py --target LABEL COMMAND --help. "
               "JSON output and command availability depend on the registered pairing. "
               "Setup and examples: docs/getting-started.md")
    p.add_argument("--target", required=True, help="Exact target label from the pairing")
    p.add_argument("--ssh-mode", choices=("trial", "original"), default=argparse.SUPPRESS,
                   help="Maintenance only. Test reviewed routes or use the original single connection")
    p.add_argument("--state", type=Path, help="Provisioned runtime for the generic client")
    modes = p.add_subparsers(dest="action", required=True, title="commands", metavar="COMMAND")
    modes.add_parser("check", help="Check local binding without opening a connection")
    env = modes.add_parser("env-preflight", help="Read the registered system Python and reviewed lock subset")
    env.add_argument("--batch", required=True)
    env.add_argument("--interpreter", choices=("system", "empty"), required=True)
    env.add_argument("--details", action="store_true")
    env.add_argument("--verify-reuse", action="store_true", help="Perform a second read and verify session reuse")
    for name, help_text in (
        ("status", "Read connection and broker status"),
        ("tasks", "Find operations by context, project and task"),
        ("capabilities", "Inspect pairing capabilities; generic v2 may connect"),
        ("reconnect", "Reconnect the existing broker without resubmitting tasks"),
        ("stop", "Stop the local broker; does not cancel remote work"),
    ):
        modes.add_parser(name, help=help_text, description=help_text)
    for key in ("context", "project", "task"):
        modes.choices["tasks"].add_argument("--" + key, help="Exact local history filter")
    for name in ("ask", "continue-task"):
        help_text = ("Send a new instruction with a stable operation ID" if name == "ask" else
                     "Follow up in the original conversation with a new operation ID")
        cmd = modes.add_parser(name, help=help_text, description=help_text)
        if name == "ask":
            cmd.add_argument("--context", default=os.environ.get("CODEX_THREAD_ID"))
            cmd.add_argument("--project", required=True)
            cmd.add_argument("--task", required=True)
            cmd.add_argument("--message-format", choices=["v2", "legacy"], default="v2")
        else:
            cmd.add_argument("--from-operation", required=True)
        cmd.add_argument("--operation-id")
        cmd.add_argument("--checks", default=argparse.SUPPRESS, help="Explicit outcome/1 check IDs, comma-separated")
        body = cmd.add_mutually_exclusive_group(required=True)
        body.add_argument("--text")
        body.add_argument("--task-file", type=Path)
    for name in ("query", "wait", "dispatch"):
        help_text = {
            "query": "Read the original operation's recorded state; do not resubmit",
            "wait": "Wait on an existing operation; a timeout does not cancel it",
            "dispatch": "Explicitly dispatch a recorded intent; reconcile uncertain results first",
        }[name]
        cmd = modes.add_parser(name, help=help_text, description=help_text)
        cmd.add_argument("--operation-id", required=True)
        if name == "wait":
            cmd.add_argument("--timeout", type=float, default=180)
            cmd.add_argument("--observe-progress", action="store_true", default=argparse.SUPPRESS,
                             help="Read bound DSH stage markers once after this wait")
            cmd.add_argument("--after-seq", type=int, default=argparse.SUPPRESS)
    for name in ("upload", "transfer-status", "resume-transfer", "download",
                 "publish-result", "link-artifact"):
        help_text = {
            "upload": "Send an approved file and retain its transfer ID",
            "transfer-status": "Read the original transfer's state and receipt",
            "resume-transfer": "Resume a checked upload under its original transfer ID",
            "download": "Verify a result into a new approved directory",
            "publish-result": "Publish an approved result to the restricted data channel",
            "link-artifact": "Associate a transfer with an operation; does not dispatch work",
        }[name]
        cmd = modes.add_parser(name, help=help_text, description=help_text)
        cmd.add_argument("--transfer-id", required=name not in ("upload", "publish-result"))
        if name in ("upload", "transfer-status", "resume-transfer"):
            cmd.add_argument("--progress", action="store_true", help="Show v2 confirmed bytes and phase timings")
        if name == "upload":
            cmd.add_argument("--source", type=Path, required=True)
            cmd.add_argument("--pause-after-chunks", type=int, help="With --progress, stop after N acknowledgements")
        if name == "download":
            cmd.add_argument("--destination", type=Path, required=True)
        if name == "publish-result":
            cmd.add_argument("--relative-path", required=True)
            cmd.add_argument("--operation-id")
        if name == "link-artifact":
            cmd.add_argument("--operation-id", required=True)
    plan = modes.add_parser("plan-transfer", help="Plan a native Linux incremental transfer")
    plan.add_argument("--source", type=Path, required=True)
    plan.add_argument("--label", required=True)
    modes.choices["ask"].add_argument("--conversation")
    modes.choices["transfer-status"].add_argument("--remote", action="store_true")
    for name in ("peer-plan", "peer-send", "peer-query", "peer-wait"):
        sub = modes.add_parser(name, help="Native reverse delegation: " + name.removeprefix("peer-"))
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
    if getattr(args, "progress", False):
        return files.tracked(root, args)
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
        with diagnostics.during("local_input", "not_submitted"):
            path = safe_path(request.pop("task_file"))
            need(path.stat().st_size <= 65536, "task_file_too_large")
            request["contract"] = contract(strict_json(path.read_bytes()))
    return call(root, request, start=action != "stop")


def filtered_tasks(rows, filters):
    need(type(rows) is list, "invalid_task_history")
    result = []
    for row in rows:
        need(type(row) is dict and all(type(row.get(key)) is str for key in filters),
             "invalid_task_history")
        if all(row[key] == value for key, value in filters.items()):
            status = row.get("status")
            need(type(status) is str and status and len(status) <= 64
                 and status.isascii() and status.replace("_", "").isalnum(), "invalid_task_status")
            result.append(dict(operation_id=uid(row.get("operation_id")), status=status))
    return result


def route(args, registry, argv):
    if args.action.startswith("gpu-queue-"):
        from .scheduler import coordinator
        return coordinator.run(args, registry)
    if args.action.startswith("gpu-"):
        from . import gpu
        return gpu.run(args, registry, route, parser)
    if args.action == "wait":
        need(0 < args.timeout <= 1800, "invalid_timeout")
    with diagnostics.during("local_binding", "not_submitted"):
        root, adapter, entry = binding(args, registry)
        pause = getattr(args, "pause_after_chunks", None)
        if pause is not None:
            need(args.progress and pause > 0, "positive_pause_requires_progress")
        if getattr(args, "progress", False):
            need(entry is None, "progress_requires_v2")
        if any(hasattr(args,k) for k in ('checks','observe_progress','after_seq')):
            need(adapter and registry, 'pinned_observer_required')
    if args.action == "env-preflight":
        from . import environment
        need(adapter and registry, "pinned_observer_required")
        from .scheduler import maintenance, dispatch
        if args.verify_reuse:
            cfg, cid = dispatch.endpoint(registry.parent / "gpu-live", args.target, registry, True)
            need(maintenance.managed(cfg["alias"], cid), "maintenance_pool_not_enabled")
        result = environment.remote(args, registry)
        first = maintenance.observation()
        if args.verify_reuse:
            need(first is not None, "maintenance_pool_not_enabled")
            result = environment.remote(args, registry)
            second = maintenance.observation()
            need(second and second["reused"], "maintenance_reuse_unconfirmed")
            result["first_transport"] = first
        if first:
            result["transport"] = maintenance.observation()
        return result
    filters = {}
    if args.action == "tasks":
        filters = {k: v for k in ("context", "project", "task") if (v := getattr(args, k)) is not None}
        if filters:
            with diagnostics.during("local_input", "not_submitted"):
                need(entry is None, "task_filters_require_v2")
                need(all(v.strip() for v in filters.values()), "empty_task_filter")
            if adapter:
                # The pinned client has no filter flags. Never forward user text or
                # write its unfiltered response to stdout on this path.
                cmd = [sys.executable, "-B", str(adapter), "--target", args.target, "tasks"]
                rows = diagnostics.adapter(cmd, args, capture_tasks=True)
                return filtered_tasks(rows, filters)
    if entry is not None:
        from .platforms import native
        return native.run(entry, args)
    if args.action == "check":
        return dict(target=args.target, binding="verified", network=False,
                    client="pinned" if adapter else "package")
    if adapter:
        # Reuse the existing broker and operation ledger. Never clone their state.
        if getattr(args, "progress", False):
            return execute(root, args)
        if hasattr(args,'checks'):
            from . import paired_observation
            return paired_observation.send(root, registry, adapter, args)
        if registry and args.action in ('wait','query'):
            from . import paired_observation
            return paired_observation.receive(root, registry, adapter, args)
        return diagnostics.adapter([sys.executable, "-B", str(adapter), *argv], args)
    if sys.platform == "linux":
        from .platforms.linux import private_dir
        with diagnostics.during("local_binding", "not_submitted"):
            private_dir(root)
        os.umask(0o077)
    if filters:
        rows = execute(root, argparse.Namespace(action="tasks"))
        return filtered_tasks(rows, filters)
    return execute(root, args)


def binding(args, registry):
    if registry is not None and registry.exists():
        need(args.state is None, "registered_routes_do_not_take_state")
        config = read_json(registry)
        need(config["platform"] == sys.platform, "wrong_local_platform")
        if config["kind"] == "native":
            need(sys.platform == "linux", "linux_required")
            entry = config["routes"].get(args.target)
            need(entry and entry["target"] == args.target, "native_target_mismatch")
            return None, None, entry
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
    return root, adapter, None


def main(argv=None, *, registry=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parser().parse_args(argv)
    try:
        managed = args.action.startswith("gpu-") or args.action == "env-preflight" or hasattr(args, "observe_progress")
        mode = vars(args).pop("ssh_mode", None)
        if mode:
            need(managed and args.action != "wait" and registry and sys.platform == "win32",
                 "windows_maintenance_only")
        if managed and registry and sys.platform == "win32":
            from .scheduler import maintenance
            with maintenance.client(registry.parent / "gpu-live" / "ssh-v1", mode):
                result = route(args, registry, argv)
        else:
            result = route(args, registry, argv)
        if type(result) is int:
            return result
        sys.stdout.buffer.write(encoded(result) + b"\n")
        return 0
    except (Fault, OSError, ValueError, TypeError, KeyError, EOFError, subprocess.SubprocessError) as exc:
        error = diagnostics.describe(exc, args.action)
        print(json.dumps(error), file=sys.stderr)
        return getattr(exc, "exit_code", 1)
