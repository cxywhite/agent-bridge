# Agent Bridge

Agent Bridge is a lightweight tool for one person or a small team to delegate work from Windows or Linux to a paired machine, follow the original request across reconnects and verify the files that come back. An optional GPU scheduler helps the same owner plan experiments on shared nodes while keeping observation, authorization, execution and reconciliation separate.

[Command guide](docs/usage.md) · [Project status](docs/project-status.md) · [Architecture](docs/architecture.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Report an issue](CONTRIBUTING.md#report-an-issue)

## What users can do

The project keeps three paths visible so a first-time user can choose the smallest one that fits the task.

| I need to… | Start here | Evidence and limits |
| --- | --- | --- |
| Send a task and continue the same conversation | [Messages and native IDs](docs/usage.md#messages) | Reuse the original operation ID after a disconnect. A result reported by an agent still needs independent artifact checks. |
| Move a file and verify it arrived | [Transfer progress](docs/usage.md#track-and-resume-an-upload) | Message and file channels are separate. Resume only the original transfer after checking its manifest and sender state. |
| Inspect or schedule a GPU task | [GPU guide](docs/gpu.md) | Observation and planning do not reserve a device. Execution requires a reviewed permit and a separately deployed node component. |

The public repository contains generic source, documentation, synthetic fixtures and bounded examples. Private routes, credentials, conversations, logs, deployment records and physical paths stay in the local runtime.

## Start offline

Use Python 3.10 or newer from the repository root. The client uses the standard library. On Linux, substitute `python3` if needed.

```sh
python -I -B bridge.py --help
python -I -B tests/run.py
```

These commands make no network connections. Tests keep their synthetic fixtures and use private named pipes on Windows or local abstract Unix sockets on Linux.

The current offline suite is the shortest reproducible project check. A successful run reports the number of tests and the platform-specific skips. GitHub Actions repeats the same command on Ubuntu and Windows with Python 3.10 and 3.12.

```text
Ran 383 tests
OK
```

## Check an existing pairing

The operator provides a private `.local/registry.json` for the source entry point. Replace `demo` with the registered local label.

```sh
python -I -B bridge.py --target demo check
```

`check` verifies local files and bindings. Missing configuration produces an error. A successful check says nothing about remote availability or permission to run a job.

For a task result, continue with [wait events](docs/usage.md#interpret-a-wait) and [PowerShell readback](docs/usage.md#read-task-results-on-windows). For a new node, use [read-only inspection](docs/observation.md) before any experiment. The [scheduler design](docs/scheduler-design.md) and [rollout guide](docs/release.md) describe boundaries and proposed extensions.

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

## Current status

The [project status page](docs/project-status.md) separates behavior that is reproduced by the current test and CI paths from behavior that is documented as a design proposal. In particular, routine scheduling is deterministic, while cross-host global queues, automatic reassignment and unattended multi-node execution remain outside the current client path.
