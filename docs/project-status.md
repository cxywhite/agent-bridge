# Project status and evidence map

This page gives a short public view of what the current checkout can demonstrate. It keeps user-facing navigation separate from private routes, deployment records and site-specific test evidence.

## Product boundary

Agent Bridge provides paired messaging, resumable file transfer and receipt checks for a Windows or Linux client. The optional scheduler adds local observation, planning, admission and reconciliation for approved GPU work. The project is designed for personal use or a small team on shared machines, with low routine token use and explicit recovery by original ID.

## Evidence labels

Use these labels in public documentation and release reviews.

| Label | Meaning |
| --- | --- |
| `observed` | The behavior was inspected in the current source or a controlled local run. |
| `reproduced` | The behavior is covered by the project test entry point or a recorded CI job. |
| `source-backed` | A public source, protocol or version record supports the statement, while the current environment may still need a separate check. |
| `proposed` | The behavior is a design direction and is not enabled by the current client path. |

These labels describe evidence scope. They do not grant permission to access a route, start a node component or run an experiment.

## Capability map

| Area | Current state | Entry point | Boundary |
| --- | --- | --- | --- |
| Paired messages and original-ID recovery | `reproduced` | [Command guide](usage.md#messages) | Uses a registered pairing and keeps uncertain results on the original ID. |
| File transfer, manifests and resume | `reproduced` | [Transfer guide](usage.md#track-and-resume-an-upload) | Transfer receipts require separate verification from agent prose. |
| Windows and Linux local IPC | `reproduced` | [Architecture](architecture.md#messages-files-and-platform-adapters) | Receivers and private route configuration are deployed separately. |
| GPU observation and snapshot freshness | `reproduced` | [Runtime guide](gpu-runtime.md#discover-observation-capabilities) | Observation does not reserve capacity or authorize execution. |
| Offline queue and placement planning | `reproduced` | [GPU queue](gpu-queue.md) | Plans are local records. They do not provide a global cross-host queue. |
| Reviewed Ouro inference path | `source-backed` | [GPU worker](gpu-worker.md#run-a-registered-inference-job) | Requires a separately authorized worker, reviewed weights and a bounded operation. |
| Native vLLM, SGLang, KV-cache or SSD performance | `proposed` | [GPU worker verification scope](gpu-worker.md#verification-scope) | The custom Ouro handler cannot establish these framework results. |
| Automatic cross-host reassignment and global scheduling | `proposed` | [Scheduler design](scheduler-design.md) | Requires an independently reviewed coordinator, ownership ledger and node deployment. |
| Public release packaging and rollback checks | `reproduced` | [Release guide](release.md) | Builds are content-verified bundles. Runtime switching still requires an explicit maintenance decision. |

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
4. Keep private routes, credentials, logs, physical paths and deployment snapshots outside the commit.
5. If a result is uncertain, query the original operation or version before making a new attempt.

## Recovery and maintenance

An agent response establishes communication. It does not prove that a worker ran, a resource was released or an artifact is correct. Preserve the original operation, request or transfer ID when a reply is late or a connection closes. Do not switch backends, change the target or resubmit with a new ID to hide an unknown result.

The repository has no specified open-source license. Confirm the owner's authorization before redistributing the project or publishing a package beyond the existing repository.

## Public and private evidence

Public pages contain reusable logic, redacted examples, synthetic fixtures and approved aggregate results. Local acceptance records may additionally contain real routes, container identities, timestamps, receipts and rollback material. Those records remain local and are not required to understand the public protocol or run the offline suite.
