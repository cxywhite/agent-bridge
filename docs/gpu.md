# Optional GPU scheduling

Bridge can choose a node for a single-GPU task from existing snapshots. A node agent requests queue admission through its authorized GPU Pool v2 client. Before launch the pool rechecks the device, holds its lock and binds the UUID. Windows and Linux initiators share standard-library code. This workflow adds no listener, continuous sampler, automatic polling or background redelivery.

## Choose a command

| Command | Inputs | Result |
| --- | --- | --- |
| [`gpu-queue-*`](gpu-queue.md) | Local persistent queue, v2 jobs, resources, snapshots or offers, optional estimates | Defer, resume, check dependencies, compare costs, preview same-node groups and record ownership without sending |
| `gpu-plan` | Queue and local snapshots | Offline placement suggestions, wait reasons and reconciliation items |
| [`gpu-pool-status`](gpu-live.md) | Registered live pool | Current devices and wait reasons without queuing |
| [`gpu-preflight`](gpu-runtime.md#discover-observation-capabilities) | Explicit targets, optional snapshots or approved live observations | Offline registration by default. Per-node results with unverifiable counts set to `null`. |
| [`gpu-inspect`](observation.md) | Reviewed batch and digest, optional collection, model and header check | Read-only GPU, container, storage and model evidence per check |
| [`gpu-readiness`](gpu-runtime.md) | Registered targets, same-node group size and per-card threshold | Two samples per node without issuing permits, reserving or submitting |
| [`gpu-worker-check`](gpu-worker.md) | One registered Linux container | CPU-only verification of three child exits and release of synthetic locks |
| [`gpu-ouro-header`](gpu-worker.md) | One target and fixed model collection | Read-only Ouro-1.4B safetensors header and layout checks |
| [`gpu-llm`](gpu-worker.md#run-a-registered-inference-job) | Reviewed batch, declaration digest and operation ID | Choose one registered node for a single- or dual-GPU forward pass. `--status` only reconciles. |
| [`gpu-completion`](gpu-worker.md#reconcile-delivery) | Preferred node, batch, review digest, operation ID and optional transfer ID | Execution, release, artifacts and inventory. `--observe` refreshes remote inventory. |
| [`gpu-receive`](gpu-worker.md#reconcile-delivery) | Original operation and transfer IDs, trusted manifest digest, approved destination | Explicit retrieval and verification. Skip verified files after interruptions. Preserve existing content. |
| [`gpu-trial`](gpu-worker.md#short-tests-in-an-isolated-batch) | Operator-selected batch, mode and review digest | Field checks by mode. Only separately authorized `ouro` can run a real forward pass. |
| `gpu-plan --pool` | One v2 job | Online approval, device and capacity checks without issuing a permit |
| `gpu-delegate` | Same inputs, one operation ID, review digest and conversation details | Verify locally, record and send one `ask`. May trigger computation. |
| `gpu-status` | Retrieved Pool v2 client JSON receipt | Offline verification of original request ID, existing job ID and execution status |

Use [v2 planning and permits](gpu-planning.md) for code, model, dataset and environment version matching or CPU and RAM allocation. `gpu-plan` selects a planner by queue version. `gpu-permit` and `gpu-permit-status` default to local records. [Live pool](gpu-live.md) planning and issuance with `--pool` recheck online. `gpu-delegate` accepts only the v1 queue below.

A registered Windows maintenance client can submit and query v2 permits through the [single-node pilot](gpu-execution.md). Its fixed CPU job uses no real GPU.

## Components

The [runtime guide](gpu-runtime.md) covers execution ledgers, local preparation, atomic group admission, recovery, shared knowledge and bounded diagnostics. A trusted host explicitly assembles the Python interfaces. The CLI never enables cross-node experiments automatically.

Development uses `feature/lightweight-scheduler`. Enable Bridge clients and node services separately. Checking out or running the client installs no node services.

| Module | Responsibility |
| --- | --- |
| [observer.py](../src/agent_bridge/scheduler/observer.py) | Linux read-only NVML snapshots and optional local subscriptions for the same UID |
| [router.py](../src/agent_bridge/scheduler/router.py) | Aggregate snapshots by expected node, preserve freshness and reject identity mismatch |
| [gpu.py](../src/agent_bridge/gpu.py) | Cross-platform planning, delegation and receipt checks |
| [broker.py](../src/agent_bridge/scheduler/broker.py) | Validate one scheduling pass, skip known tasks and held devices, and check completed processes first |
| [pool.py](../src/agent_bridge/scheduler/pool.py) | Parse device state, check UUID and minor number, lock each card and recheck on Linux |

### Take one sample

From the project root on an authorized Linux GPU node, replace `lab-one` with the registered observer. The command writes one JSON snapshot for `gpu-plan` to stdout and exits. A container reports only visible devices.

```sh
python3 -I -B src/agent_bridge/scheduler/observer.py once --node lab-one --scope container
```

Optional `serve`, `snapshot`, `wait` and `watch` use an abstract Unix socket on one Linux host. Both sides check UID. The observer script's `--state` selects an existing private directory distinguishing instances. History stays in memory. Restart creates a new epoch. Transfer snapshots through approved channels. The coordinator needs no NVML and never executes SSH commands derived from snapshot fields.

### Observer costs and privacy

Use `once` for occasional checks. With a running observer prefer `snapshot`, `wait` or a bounded `watch`. Share an instance across sessions and avoid polling per queued job.

| [Observer](../src/agent_bridge/scheduler/observer.py) setting | Limit |
| --- | --- |
| `serve` intervals | 30 s idle, 5 s with waiters by default. Require 5 s ≤ active ≤ idle ≤ 300 s. |
| Probe | One concurrent sample, 8 s timeout for the service child. `once` queries directly. |
| Clients | 16 same-UID clients. Wait 1–60 s. Watch defaults to 300 s, maximum 3,600 s. |
| Size and history | 2 KiB request, 2 MiB response and 256 completed process activity entries in memory |

Intervals over 90 seconds may leave gaps in usable capacity. Keep expiry checks intact. Measure [system overhead](scheduler-design.md#resource-budgets-and-acceptance) separately before deployment.

Raw snapshots may include PIDs and VRAM data. [Router](../src/agent_bridge/scheduler/router.py) aggregates valid snapshots. Keep both private even without history. Share only reviewed plan states and wait reasons when explaining placement. **Never redact processes by substituting an empty list.** The planner interprets that as no active processes. Plan in the approved environment or mark the node unavailable.

### Integrate a node pool

The repository provides device selection and scheduling components. Operators manage installation, executors, authorization, runtime and historical queues. Existing Pool v2 clients still handle real submissions and queries.

1. The service checks local registration, leases, quotas, eligibility and host capacity. Supply trusted memory budgets for approved work. Queue `min_free_mib` is an initiator hint.
2. Create a `DispatchPass` per round with registered devices, private lock directory, known IDs, fingerprints and held cards. Call `consider` once per job. Set `required_bytes=None` for unauthorized work. Wait on busy or unknown results. Cache discovery for at most five seconds and always recheck after locking.
3. With a `Reservation`, the service retains locks, records state durably and isolates execution. Confirm exit, release locks and call `released`. File locks coordinate processes sharing a directory. External jobs can still start concurrently.
4. In long queues check running jobs between candidates. Check exit before timeout. Offline tests of this change cannot demonstrate production throughput gains.

[Node tests](../tests/test_scheduler.py) feed synthetic observer output into planning and node validation. They also cover 80 waiting jobs, cache invalidation, post-lock checks and contention.

## Prepare a v1 queue

Write registered tasks and experiment parameters to private `queue.json`. The example uses fictitious nodes and tasks. Allocate a distinct canonical UUID for every new job.

```json
{
  "schema": "bridge-gpu-queue/1",
  "pools": {
    "east": {"node": "lab-one", "tasks": ["trial"]},
    "west": {"node": "lab-two", "tasks": ["trial"]}
  },
  "jobs": [
    {
      "operation_id": "64861702-9cfb-4d4f-bc78-fdd10ac14b31",
      "task": "trial",
      "params": {"seed": 1},
      "min_free_mib": 8192
    }
  ]
}
```

- `pools` keys are local pairing labels. `node` is the observer name. A trusted operator must verify the mapping. The receiver independently checks registration, parameters, lease, quota, host RAM and device eligibility.
- Allow up to 16 targets, 1,024 single-card tasks and 64 named integer parameters per job. Only explicit fields are accepted. Exclude commands, paths, environment variables and card indices. VRAM in MiB filters nodes. The fingerprint uses task name and parameters. Changing device, target or memory estimate preserves identity.
- Use trusted local files. Deploy sampling and pool services separately. Example `trial` is not automatically registered. Exclude snapshots, deployment configuration, authorization and runtime records from the repository.

## Plan from snapshots

Save UTF-8 JSON from `gpu-observer/1` snapshot output or a complete `gpu-router/1` report. Repeat `--snapshot` for individual nodes or use one aggregate. Synchronize clocks. Raw NVML probes and watch streams are unsuitable as snapshots.

```sh
python -I -B bridge.py --target east gpu-plan --also-target west --queue queue.json --snapshot lab-one.json --snapshot lab-two.json
```

Targets must match the queue exactly. Missing, expired, future or failed observations supply no capacity. Data is valid for at most 90 seconds and respects earlier snapshot and router deadlines. Recheck UUIDs, memory, utilization and processes independently of router candidate lists. Exclude active processes, query failures, enabled MIG, over 512 MiB used, unknown utilization and utilization above 5%. Containers may expose a subset of devices.

The Linux observer reads NVML memory v2 in bytes. It requires `used + free + reserved == total` and records `memory.source=nvml_v2`. The 512 MiB threshold applies to the reported application usage. An unsupported query or inconsistent accounting leaves the device unknown. Older snapshots without a source or reservation retain their full reported usage. Never estimate a driver reservation or edit an old snapshot. Pool admission still verifies identity, takes locks and checks devices again.

For rejected snapshots, check `future_timestamp` against the reader clock, `expired` against the snapshot and router deadlines, or `invalid` for missing or malformed fields. A router keeps the rejection reason alongside its stale status. A rejected sample supplies no slots even if read later through that router.

Choose the smallest sufficient free VRAM in queue order. Keep unmatched tasks waiting while smaller jobs use spare cards. Count each device once per round. Cross-node duplicate UUIDs are errors. Return placement and capacity without process lists. Plans neither reserve devices nor guarantee exclusivity across rounds.

| State | Next step |
| --- | --- |
| `planned` | Check target, request, memory threshold, expiry and `approve_sha256` |
| `waiting` | Check registration and target status, then replan from fresh samples |
| `reconcile` | A local ID or parameter match exists. Inspect the original job only. |

## Delegate one task

Confirm pairing and compute approval, then [check history and conversation](usage.md). The operator must provision private `gpu-intents` beside the registry. Linux requires exclusive current-user access. Windows operators verify ACLs. A missing directory blocks delegation. Standalone `--state` and reverse backends are unsupported.

Set `--target` to the selected node and list other candidates via `--also-target`. The review digest binds node, request and memory threshold to detect changes. Obtain user approval separately. Project and task select the agent conversation. The queue supplies the pool task. Independent Linux mailboxes also require the original `--conversation`.

```text
python -I -B bridge.py --target east gpu-delegate --also-target west --queue queue.json --snapshot lab-one.json --snapshot lab-two.json --operation-id OPERATION_UUID --approve-sha256 REVIEWED_DIGEST --context CHAT --project PROJECT --task CONVERSATION_TASK
```

Recompute the plan and stop on target or digest change. Create exclusive records by operation ID and parameter fingerprint on the initiator. Retain partial records. The message instructs the agent to use only its authorized pool client, a 32-character request ID from the UUID without hyphens and `gpu=auto`. Node policy controls execution. An agent reply establishes communication only.

Keep one initiator and ledger per batch. Independent initiators have no shared lock. History persists. On timeout, disconnect, incomplete records or unknown results, reconcile on the original node by original ID. Never change node or ID or automatically resend. Retain mailbox message IDs as well. Global exactly-once execution is not guaranteed.

## Verify execution results

Retrieve the Pool v2 `client.py status` JSON through the authorized channel. Agent prose cannot replace a node receipt.

```sh
python -I -B bridge.py --target east gpu-status --operation-id OPERATION_UUID --receipt pool-status.json
```

When a local record exists, verify the target. Otherwise `local_intent_matched=false` indicates file parsing only. Repeated configurations reuse `existing_job_id`. States `submitted`, `accepted` and `running` leave completion open. Require matching result and worker IDs, zero exit code and passing nonempty checks for `reported_completed`. Independently verify receipt provenance, artifacts and hashes.

## Offline checks

Run `python -I -B tests/run.py`. Synthetic tests cover multi-node placement, long queues, expired samples, device contention, messaging interruption, replanning and mismatched receipts. Simulated delegation starts no agents or GPUs.
