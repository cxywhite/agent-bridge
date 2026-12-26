# Agent Bridge

**Personal experiment coordination across machines.**

Delegate experiments to remote agents, continue across chats, and coordinate shared GPU resources. Recover recorded state and verify returned files from Windows or Linux.

**[Get started →](docs/getting-started.md)** · [Evidence](docs/project-status.md)

<picture>
  <source media="(max-width: 600px)" srcset="docs/assets/task-receipt-mobile.svg">
  <img src="docs/assets/task-receipt.svg" alt="Illustrative receipt: query the original task after a disconnect; distinguish an agent-reported result, a verified file transfer and GPU resources that were not checked." width="1200">
</picture>

*Illustrative receipt, not a live run.* **A completed agent turn is not the same as verified work.**

**[Run offline checks](#start-offline)** — `python -I -B tests/run.py` (synthetic fixtures, not an interactive demo).

**[Validate an existing pairing](#check-an-existing-pairing)** — choose a registered target before running `check`.

Run from the repository root with Python 3.10+. A fresh clone has no paired targets. Tests and `check` run offline; `check` verifies local bindings, not remote task execution. See [verified scope](docs/project-status.md#recorded-verification) for measured results; the illustration is not a built-in dashboard.

## One task, from request to checked result

1. **Delegate:** ask a paired agent to summarize approved experiment notes.
2. **Continue:** find that task from another chat and ask for a report in the same conversation.
3. **Recover:** if a reply is lost, query the original operation ID. Keep an unknown result open for reconciliation.
4. **Verify:** retrieve the new report through the restricted file channel; check bytes and hashes independently of the agent's answer.

The [complete walkthrough](docs/usage.md#walk-through-one-task) includes commands, expected states and failure handling. The [ID guide](docs/usage.md#which-id-to-keep) explains what stays the same and what changes for a follow-up.

A **conversation** groups related instructions; an **operation** identifies one instruction; a **transfer** identifies a file delivery. The illustration's `op-1` is a placeholder. Real queries use the original operation UUID.

## Choose your starting point

| Your situation | First step |
| --- | --- |
| Exploring the project | Run the [offline checks](#start-offline). They use synthetic fixtures, not remote agents. |
| A maintainer has already paired your machines | [Check the pairing](#check-an-existing-pairing), then send one bounded task. |
| Starting from unpaired machines | Review the [minimum deployment requirements](docs/getting-started.md#from-unpaired-machines). A receiver and trust configuration are separate dependencies. |

## Start offline

Use Python 3.10 or newer from the repository root. The client uses the standard library. On Linux, substitute `python3` if needed.

```sh
python -I -B bridge.py --help
python -I -B tests/run.py
```

These commands make no network connections. Tests keep their synthetic fixtures and use private named pipes on Windows or local abstract Unix sockets on Linux.

GitHub Actions uses the same command on Ubuntu and Windows with Python 3.10 and 3.12. [Versioned results](docs/project-status.md#recorded-verification) record the counts and platform-specific skips.

## Check an existing pairing

First obtain the exact registered target label from your maintainer's local pairing instructions. The maintainer also supplies the private route configuration and permitted task/file scope. **Replace `YOUR_REGISTERED_TARGET` below before running the command.** It is a placeholder; the repository does not install a target named `demo`.

```sh
python -I -B bridge.py --target YOUR_REGISTERED_TARGET check
```

Success reports `network: false` and `binding: verified` (`local_files_verified` for native Linux routes). If you get `target_not_registered`, the selected label is absent from the local route table: use the registered label from the pairing instructions. No remote task was submitted. Without an existing pairing, start with the [deployment prerequisites](docs/getting-started.md#from-unpaired-machines).

`check` verifies local files and bindings. A successful check says nothing about remote availability or permission to run a job.

Next: [send a task and recover its result](docs/usage.md#walk-through-one-task). Existing pairings keep their original records and omit `--state`.

## How work moves

Local agents such as Codex invoke the CLI; paired receivers, including independently provisioned DSH receivers, perform the delegated work. Windows and Linux adapters preserve existing route bindings and records. Available commands depend on the pairing. See [recommended paths](docs/architecture.md#choose-an-execution-path) and the [command matrix](docs/usage.md).

Messages and files use separate channels. Private routes, credentials, conversations, raw logs and deployment records stay local. Recovery reads recorded state; it does not by itself establish that an arbitrary external experiment executed exactly once.

## Optional GPU scheduling

Resource efficiency is a core goal: start real work promptly, preserve queue age, and avoid repeating preparation when capacity changes. GPU components are opt-in and deployed independently of messaging.

Routine sampling, placement and reconciliation use deterministic code. For unfamiliar failures, consult shared knowledge before asking an agent to interpret a short evidence summary. Reuse established model frameworks and existing connections where possible.

| Step | Entry point | Scope |
| --- | --- | --- |
| Discover | [`gpu-preflight`](docs/gpu-runtime.md#discover-observation-capabilities) | Offline by default; authorized online observation is explicit. |
| Plan | [`gpu-queue-*`](docs/gpu-queue.md) | Local queue, dependencies and whole-group placement previews. |
| Execute | [`gpu-llm`](docs/gpu-worker.md#run-a-registered-inference-job) | Reviewed Ouro-1.4B forward check; one node, one or two GPUs. |
| Reconcile | [`gpu-completion`](docs/gpu-worker.md#reconcile-delivery) | Separate execution, release, artifact and inventory evidence. |

Ordinary messaging and transfers do not start node components. See [scheduler modules](src/agent_bridge/scheduler/) and the [release guide](docs/release.md) for component boundaries and version checks.

## Current status

The [evidence map](docs/project-status.md) links capabilities to checks and recorded versions. A public live end-to-end demonstration, a turnkey pairing installer, a general model-serving entry point and automatic cross-host reassignment remain gaps. Routine checks use no model calls; token savings are not claimed without measurements.

Explore by purpose: [Use](docs/index.md#use) · [Operate](docs/index.md#operate) · [Develop](docs/index.md#develop) · [Research](docs/index.md#research). Small documentation fixes and detailed agent feedback are both welcome through the [issue guide](CONTRIBUTING.md#report-an-issue).
