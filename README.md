# Agent Bridge

Delegate work from Windows or Linux to a paired machine, follow the original request across reconnects, and verify the files that come back. An optional GPU scheduler helps one person run experiments on shared nodes.

[Command guide](docs/usage.md) · [Architecture](docs/architecture.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Report an issue](CONTRIBUTING.md#report-an-issue)

## Start offline

Use Python 3.10 or newer from the repository root. The client uses the standard library. On Linux, substitute `python3` if needed.

```sh
python -I -B bridge.py --help
python -I -B tests/run.py
```

These commands make no network connections. Tests keep their synthetic fixtures and use private named pipes on Windows or local abstract Unix sockets on Linux.

## Check an existing pairing

The operator provides a private `.local/registry.json` for the source entry point. Replace `demo` with the registered local label.

```sh
python -I -B bridge.py --target demo check
```

`check` verifies local files and bindings. Missing configuration produces an error. A successful check says nothing about remote availability or permission to run a job.

| I want to… | Start here |
| --- | --- |
| Send a task or continue the right conversation | [Messages and native IDs](docs/usage.md#messages) · [Find a task](docs/usage.md#find-tasks-for-the-current-chat) |
| Tell whether a task finished | [Wait events](docs/usage.md#interpret-a-wait) · [Read results in PowerShell](docs/usage.md#read-task-results-on-windows) |
| Resume an interrupted upload | [Transfer progress](docs/usage.md#track-and-resume-an-upload) |
| Check a new node without starting an experiment | [Read-only inspection](docs/observation.md) · [Python environments](docs/usage.md#check-a-python-environment) |
| Schedule a GPU experiment | [GPU guide](docs/gpu.md) · [Capacity discovery](docs/gpu-runtime.md#discover-observation-capabilities) · [Reviewed inference](docs/gpu-worker.md#run-a-registered-inference-job) |
| Understand the design or release a client | [Scheduler design](docs/scheduler-design.md) · [Rollout and rollback](docs/release.md) |

## How work moves

```mermaid
flowchart LR
    User["Windows or Linux CLI"] --> Route["Verified local pairing"]
    Route --> Msg["Message channel"]
    Route --> Data["File channel"]
    Msg --> Turn["Agent reply and task state"]
    Data --> Receipt["Verified transfer receipt"]
    Turn --> Review["Check results and evidence"]
    Receipt --> Review
```

Windows routes reuse pinned clients and existing records. Linux adapters call registered directory, mailbox, reverse-delegation or incremental-transfer clients. Both platforms also support a separately provisioned v2 client. The repository excludes identities, private routes, message history, inboxes and remote service installers.

**After a disconnect**, keep the native receipt. Query the original operation, message or transfer ID on the same route. If delivery is uncertain, stop new submissions. Verify artifact contents separately, even when the agent reports success.

## Optional GPU scheduling

The scheduler aims to start real work promptly, keep it running, and preserve queue age and reusable preparation after losing a race for capacity. Measure time from availability to first computation, submission to useful output, and the cost of repeating preparation.

Routine sampling, placement and reconciliation use deterministic code. For unfamiliar failures, consult shared knowledge before asking an agent to interpret a short evidence summary. Reuse established model frameworks and existing connections where possible.

1. Connect a node for [read-only observation](docs/observation.md) first. Validate communication, observation and execution separately.
2. Use `gpu-plan` to plan a single-GPU task from local snapshots. Review the plan before using `gpu-delegate` to send one task over an existing message route.
3. Read the pool receipt with `gpu-status`. Only separately deployed node components can sample devices, take locks and execute work. The initiating machine needs no GPU or new listener.

Ordinary messaging and transfers do not start node components. See [scheduler modules](src/agent_bridge/scheduler/) and the [release guide](docs/release.md) for component boundaries and version checks.
