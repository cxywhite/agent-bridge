# Getting started

Agent Bridge coordinates personal experiments through existing paired agents and optional node workers. Choose the smallest path that matches your setup.

| You have… | Start with… | A successful first result |
| --- | --- | --- |
| A checkout and Python 3.10+ | [Offline exploration](#explore-offline) | The isolated test suite completes with its platform-specific skips reported. |
| A maintainer-provided pairing | [An existing pairing](#use-an-existing-pairing) | One real agent reply is recovered by its original operation ID. |
| Two unpaired machines | [Deployment prerequisites](#from-unpaired-machines) | A compatible receiver and authenticated route are established before sending work. |

## Explore offline

From the repository root, run:

```sh
python -I -B bridge.py --help
python -I -B tests/run.py
```

Use `python3` on Linux if needed. The client has no third-party runtime dependencies. The suite uses synthetic inputs, a test receiver and local IPC; it retains its fixtures and makes no external connections. This demonstrates protocol and recovery checks, not a real remote agent conversation. See [recorded CI results](project-status.md#recorded-verification) for a versioned comparison.

Help is grouped into tasks, files, resources and maintenance. Use `python -I -B bridge.py --target YOUR_REGISTERED_TARGET wait --help` to inspect a command without connecting or reading a real pairing; replace the placeholder only when using a real target.

## Use an existing pairing

Your maintainer supplies the source entry point, a registered target label, supported backend, permitted task scope and any approved file locations. Keep that configuration private. Existing routes use the source entry point without `--state`.

**Choose the registered label first.** `demo` in documentation is illustrative, not a target installed by this repository. Replace `YOUR_REGISTERED_TARGET` below with the exact label from your local pairing instructions.

1. From the checkout root, run `python -I -B bridge.py --target YOUR_REGISTERED_TARGET check`. Success reports `network: false` and `binding: verified` (`local_files_verified` for native Linux routes); this validates local bindings only.
2. Choose a stable context, project and task. Query matching `tasks` before creating new work. A query error is not an empty history.
3. Follow [the complete task walkthrough](usage.md#walk-through-one-task): send a bounded instruction, wait on its original ID, inspect the task result, then continue in the same conversation if needed.
4. In another local chat, find the task using the saved original context and query its operation. Do not resubmit it to prove that it finished.
5. If files are in scope, review the reported candidate path and verify the independent transfer receipt before accepting the local result.

For the smallest real acceptance, a text-only task is enough. GPU access and file writes are not prerequisites. A `completed` agent turn proves a reply was recorded; the task state and artifacts determine whether the requested work succeeded.

If `check` returns `target_not_registered`, the chosen label is not in the local route table. Use the registered label supplied by your maintainer; no task has been submitted. A fresh clone has no paired targets, so follow the deployment prerequisites below if no pairing exists. Do not create a fake `demo` route to make the example pass.

## From unpaired machines

**This repository does not currently include a turnkey receiver installer or a self-contained production pairing bootstrap.** A source checkout alone cannot deliver the first real message. The test receiver is an isolated fixture, and the DSH receiver adapter needs an existing reviewed engine. Neither is a replacement production service.

A maintainer should choose one compatible route before configuring anything:

| Route | Required existing components |
| --- | --- |
| Windows compatibility | The pinned original client, its private registry, broker/data transport and compatible remote receiver. |
| Native Linux | Registered directory, mailbox or reverse-delegation client, with its matching remote service and native ID contract. |
| Generic v2 | Compatible receiver, authenticated message/data transports, matching pairing identity and policy, and a separately provisioned private runtime. |

The [architecture guide](architecture.md#choose-an-execution-path) explains selection. Before any real task, record both versions and confirm:

- The route selects the intended peer and enforces authentication without broad host command access.
- Caller and receiver agree on message formats, IDs, task permissions and result limits.
- State and ledgers have their own protected locations and one active writer; existing records remain with their original backend.
- File roots and quotas are explicit if transfer is enabled. Text-only acceptance can come first.
- A bounded reply, same-conversation follow-up and original-ID query work on this route. File verification is a separate check when enabled.

Missing receiver or deployment material is a setup blocker, not a reason to invent bindings or use a fixture as a live endpoint. Use the [per-route acceptance record](release.md#local-acceptance-record) to capture what was actually established. Public installation guidance can expand when a complete reference deployment has been independently verified.

## Add resource scheduling when needed

Start with offline `gpu-preflight` discovery. An authorized `--observe` call checks a separately registered observer; it still grants no execution right. [Queue commands](gpu-queue.md) plan locally. The current [`gpu-llm`](gpu-worker.md#run-a-registered-inference-job) path runs a registered Ouro-1.4B forward check, not arbitrary models or a persistent server.

Keep these distinct: local binding, remote communication, current observation and permission to execute. [Completion reconciliation](gpu-worker.md#reconcile-delivery) likewise separates execution, resource release, artifact verification and inventory.

## Read evidence consistently

| Label | Meaning | Next step |
| --- | --- | --- |
| **REPORTED** | An agent described an outcome. | Inspect checks and independent receipts where required. |
| **VERIFIED** | A named check passed for a specific object, version and time. | Read its scope: verified file bytes do not establish scientific correctness. |
| **UNKNOWN** | Available records cannot establish the outcome. | Reconcile the original ID before more execution. |
| **NOT CHECKED** | This observation was not performed. | Request it explicitly if it is necessary and authorized. |

These are reading conventions, not replacement protocol values. The homepage receipt uses synthetic values and does not introduce a dashboard. Real commands keep their existing JSON fields. A connection heartbeat, finished turn, completed task and verified artifact answer different questions.
