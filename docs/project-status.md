# Project status and evidence map

This page maps user-facing behavior to implementation and checks. A test's presence is not a passing result; recorded runs below identify the version and environment actually checked. Private node acceptance records remain local.

## Product boundary

Agent Bridge provides paired messaging, resumable file transfer and receipt checks for a Windows or Linux client. The optional scheduler adds local observation, planning, admission and reconciliation for approved GPU work. The focus is personal experiment scheduling and resource use on shared machines, lightweight operation and minimal routine token cost. CLI/JSON calls are an interface through which agents can already use registered pairings; they do not establish which receiver or model is installed at a particular site.

## Evidence scope

State how a claim was checked, with its version and limits.

| Scope | What it establishes |
| --- | --- |
| Source inspection | The named version contains a code path; execution has not been established by inspection alone. |
| Offline regression | A recorded run passed the specified checks with synthetic inputs or local IPC. This does not verify a remote agent or GPU. |
| Live verification | A recorded run used the named client, receiver and authorized workload. A single success does not establish repeatability or scale. |
| Design proposal | The document describes intended behavior, not enabled functionality. |

These scopes are not maturity scores. Keep implementation coverage, test outcomes and deployment state separate.

## Capability map

| User path | Concrete check or implementation | Evidence boundary |
| --- | --- | --- |
| [Continue a task and query its original ID](usage.md#messages) | [Protocol tests](../tests/test_protocol.py): `test_structured_session_and_reconciliation` checks the same conversation, a distinct follow-up ID and two sends; `test_restart_never_repeats_an_unknown_operation` checks that an uncertain journal entry is not executed on restart. | Simulated peer and synthetic journal. These checks do not establish exactly-once execution of external experiments. |
| [Transfer and verify a file](usage.md#files) | [Transfer tests](../tests/test_transfers.py): `test_pause_resume_download` resumes the original transfer, compares bytes and checks its saved receipt; invalid receipts are rejected before writing. | Synthetic bytes and an isolated receiver fixture, not a network throughput measurement. |
| [Use Windows or Linux adapters](architecture.md#messages-files-and-platform-adapters) | [Platform tests](../tests/test_platforms.py): `test_real_local_ipc` uses real local IPC; native argument and target checks use mocks. | Local named pipe or Unix socket, not remote SSH or DSH acceptance. |
| [Observe GPU candidates](gpu-runtime.md#discover-observation-capabilities) | [Readiness tests](../tests/test_readiness.py): fast results can arrive before a slow peer; expired snapshots are withheld; inspection cannot confer a group grant. | Synthetic node observations, not hardware availability or performance evidence. |
| [Plan queues and placement](gpu-queue.md) | [Coordinator tests](../tests/test_coordinator.py) check queue age and unknown results; [placement tests](../tests/test_placement.py) check whole groups, budgets and competing bindings. | Isolated ledgers and offers. No permanent global scheduler is started. |
| [Run the registered Ouro handler](gpu-worker.md#run-a-registered-inference-job) | [Handler source](../src/agent_bridge/scheduler/ouro.py) and [offline tests](../tests/test_ouro.py). | Requires a separately deployed worker, reviewed weights and authorization. Offline tests do not establish real inference success or model quality. |
| [Package and select a client version](release.md) | [Release tests](../tests/test_release.py) check content, manifests and exclusions; [rollout tests](../tests/test_rollout.py) check selection history and locking. | Isolated files and ledgers, not a live service switch. |

Automatic cross-host reassignment and a permanent global scheduler remain [design proposals](scheduler-design.md). Native vLLM/SGLang inference, KV-cache behavior and SSD performance have no verification claim here; the custom Ouro path cannot establish those results. See [verification scope](gpu-worker.md#verification-scope).

## Recorded verification

At commit [`bd219da`](https://github.com/cxywhite/agent-bridge/commit/bd219dab3a986bab758d774a276ac0b784281014), the [main CI run](https://github.com/cxywhite/agent-bridge/actions/runs/51823555179) and [feature CI run](https://github.com/cxywhite/agent-bridge/actions/runs/51823554803) passed their Windows/Ubuntu and Python 3.10/3.12 matrices. The main Ubuntu logs recorded:

| Environment | Tests run | Passed | Skipped | Suite time (s) |
| --- | ---: | ---: | ---: | ---: |
| Ubuntu, Python 3.10 | 383 | 383 | 0 | 13.524 |
| Ubuntu, Python 3.12 | 383 | 383 | 0 | 18.454 |

These are offline suite results at that commit, not an application benchmark or evidence for later changes. Five cases skipped on Windows ran on Linux: four rollout locking/selection cases and the worker's fresh-recheck/release case. Use the linked job logs for the exact platform result.

No public end-to-end live task demonstration is linked here yet. The README walkthrough explains intended use; it does not substitute for per-route acceptance records or a measured token-saving result.

## Verification path

Run the repository's existing offline entry point from the checkout root.

```sh
python -I -B tests/run.py
```

The suite uses isolated fixtures and local IPC. It does not connect to a node, use a real account, start a GPU experiment or read a private runtime. GitHub Actions runs this command on Ubuntu and Windows with Python 3.10 and 3.12.

For a release candidate, also check the following in the same checkout.

1. Review the working-tree diff and the public file allowlist.
2. Validate Markdown links, anchors, images and example formats.
3. Record the commit, manifest digest, test result and any skipped platform-specific cases.
4. Keep private routes, credentials, raw logs, site-specific paths and deployment snapshots outside the commit.
5. If a result is uncertain, query the original operation or version before making a new attempt.

## Recovery and maintenance

An agent response establishes communication. It does not prove that a worker ran, a resource was released or an artifact is correct. Preserve the original operation, request or transfer ID when a reply is late or a connection closes. Do not switch backends, change the target or resubmit with a new ID to hide an unknown result.

The repository has no specified open-source license. Confirm the owner's authorization before redistributing the project or publishing a package beyond the existing repository.

## Public and private evidence

Public pages contain reusable logic, redacted examples, synthetic fixtures and approved aggregate results. Local acceptance records may additionally contain real routes, container identities, timestamps, receipts and rollback material. Those records remain local and are not required to understand the public protocol or run the offline suite.
