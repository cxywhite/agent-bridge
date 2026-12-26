# Agent Bridge

Agent Bridge helps you delegate experiments and other work to remote agents, continue a task across sessions, and recover its recorded status after a disconnect.

Built for personal use on Windows and Linux, it combines paired communication with optional GPU scheduling for shared machines. Routine routing, resource checks and reconciliation use deterministic code; agents handle the task itself and unfamiliar failures.

[Command guide](docs/usage.md) · [Project status](docs/project-status.md) · [Architecture](docs/architecture.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Report an issue](CONTRIBUTING.md#report-an-issue)

## One task, from request to checked result

Ask a paired agent to summarize approved notes, follow up in the same conversation, and retrieve a new report through the file channel. If the connection closes while waiting, query the original operation ID to recover the recorded status. Check the report's transfer receipt separately from the agent's answer.

```mermaid
flowchart TD
    Ask["Delegate a task"] --> Reply["Check the reply and task state"]
    Ask --> Lost["Connection interrupted"]
    Lost --> Query["Query the original operation ID"]
    Query -->|Completed turn| Reply
    Query -->|Still unknown| Hold["Preserve ID and reconcile"]
    Reply -->|Task ready to continue| Follow["Follow up in the same conversation"]
    Follow --> File["Retrieve the report and verify its receipt"]
```

Follow the [task walkthrough](docs/usage.md#walk-through-one-task) for commands and expected states. This is an illustrative workflow; the [evidence map](docs/project-status.md#capability-map) identifies its offline checks and the limits of public verification.

| I need to… | Start here | What to check |
| --- | --- | --- |
| Continue a task from another chat | [Task history and IDs](docs/usage.md#which-id-to-keep) | Find the original task; a follow-up uses a new operation ID in the same conversation. |
| Recover after a disconnect | [Recovery decisions](docs/usage.md#recover-after-a-disconnect) | Query or wait on the original ID; an unknown result is not a reason to resubmit. |
| Move a file and verify it arrived | [Transfer progress](docs/usage.md#track-and-resume-an-upload) | Check the transfer manifest and final receipt independently of the message. |
| Inspect or schedule a GPU task | [GPU guide](docs/gpu.md) | Observation and planning do not reserve a device. Execution requires a reviewed permit and a separately deployed node component. |

## Start offline

Use Python 3.10 or newer from the repository root. The client uses the standard library. On Linux, substitute `python3` if needed.

```sh
python -I -B bridge.py --help
python -I -B tests/run.py
```

These commands make no network connections. Tests keep their synthetic fixtures and use private named pipes on Windows or local abstract Unix sockets on Linux.

The suite reports its test count, failures and platform-specific skips. GitHub Actions uses the same command on Ubuntu and Windows with Python 3.10 and 3.12. See [versioned results](docs/project-status.md#recorded-verification) rather than treating a sample count as the expected output for every checkout.

## Check an existing pairing

For an existing pairing, the maintainer supplies the private route configuration, target label and permitted task/file scope. From the repository root, replace `demo` with that label.

```sh
python -I -B bridge.py --target demo check
```

`check` verifies local files and bindings. Missing configuration produces an error. A successful check says nothing about remote availability or permission to run a job.

Callers can then follow the [task walkthrough](docs/usage.md#walk-through-one-task). Provisioning a new pairing is a maintainer task: this checkout does not install a receiver or create trust automatically. See [architecture](docs/architecture.md) and [rollout](docs/release.md) for those dependencies.

## How work moves

Local agents such as Codex can invoke the CLI to delegate to a paired receiver, including an independently provisioned DSH receiver. Windows routes reuse pinned clients and existing records. Linux adapters call registered directory, mailbox, reverse-delegation or incremental-transfer clients. Both platforms also support a separately provisioned v2 client. Available commands depend on the pairing; see the [command matrix](docs/usage.md).

Messages and files use separate channels. Private routes, credentials, conversations, raw logs and deployment records stay local. Recovery reads recorded state; it does not by itself establish that an arbitrary external experiment executed exactly once.

## Optional GPU scheduling

The scheduler aims to start real work promptly, keep it running, and preserve queue age and reusable preparation after losing a race for capacity. Measure time from availability to first computation, submission to useful output, and the cost of repeating preparation.

Routine sampling, placement and reconciliation use deterministic code. For unfamiliar failures, consult shared knowledge before asking an agent to interpret a short evidence summary. Reuse established model frameworks and existing connections where possible.

1. Connect a node for [read-only observation](docs/observation.md) first. Validate communication, observation and execution separately.
2. Use `gpu-plan` to plan a single-GPU task from local snapshots. Review the plan before using `gpu-delegate` to send one task over an existing message route.
3. Read the pool receipt with `gpu-status`. Only separately deployed node components can sample devices, take locks and execute work. The initiating machine needs no GPU or new listener.

Ordinary messaging and transfers do not start node components. See [scheduler modules](src/agent_bridge/scheduler/) and the [release guide](docs/release.md) for component boundaries and version checks.

## Current status

The [project status page](docs/project-status.md) links capabilities to specific checks and recorded versions. Offline regressions, live node acceptance and design proposals have separate evidence requirements. Cross-host global queues and automatic reassignment remain outside the current client path.
