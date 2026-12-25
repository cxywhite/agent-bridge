# Query and use a live GPU pool

The Windows maintenance client uses a verified pairing to reach a private execution directory in one Linux container. Device inventory, endpoints and execution records remain private. Only registered nodes support this path. It starts no background service, leaves the legacy GPU Pool v2 queue alone and uses no model calls.

## Query

Replace `east` with a verified node.

```powershell
python -I -B bridge.py --target east gpu-pool-status
```

Each query requests one live sample and returns device index, used and free VRAM, utilization and decision reason. It reads no user job details and creates no CUDA context, permit, device lock or queued job. Results describe the instant sampled.

| State | Meaning |
| --- | --- |
| `waiting_for_gpu` | No eligible device. The call ends without a background waiter. |
| `device_busy` | Visible active process or utilization above the threshold |
| `memory_in_use` | Application memory exceeds the idle threshold, even when other processes are invisible |
| `approval_required` | Candidate found, but node approval is missing. A status query without job parameters grants no execution rights. |
| `waiting_for_capacity` | Insufficient CPU or RAM for this job |
| `candidate` | Device or approved job may proceed to further checks. No reservation exists. |

The node checks the sampling tool digest, device UUID, minor number, device file and total VRAM. Parsing errors, device changes and incomplete samples block admission. Require no visible active process, 0–5% utilization, at most 512 MiB application memory and enough free VRAM. Total, used, driver-reserved and free memory must reconcile within 4 MiB of display rounding. Exclude devices known to be in use. Processes, memory and utilization each provide incomplete ownership evidence.

## Controlled execution

Use a [v2 single-GPU declaration](gpu-planning.md). `--pool` samples live capacity for one target and one registered job. Omit local snapshots and additional targets. [CPU pilot](gpu-execution.md) mode uses the mutually exclusive `--pilot` flag. Ordinary `gpu-plan` still reads local snapshots.

```text
python -I -B bridge.py --target east gpu-plan --pool --queue job.json
```

The only registered task here is `gpu-transfer-check`. After approval and admission, a separate child selects one device by UUID, verifies visibility and checks a deterministic 4,096-byte host/device round trip.

| Requirement | Value |
| --- | --- |
| Input | Integer `seed` from 0 to 2147483647 |
| Code, environment, data, model | `transfer-1`, `cuda-driver-1`, `synthetic-1`, `none` |
| Budget | One CPU core, 1,024 MiB RAM, 2,048 MiB free VRAM and 10 seconds runtime |

The child limits CPU affinity, CPU time and wall time. RAM and VRAM budgets guide admission without providing hardware isolation.

**Before starting**, require explicit compute authorization, confirmed idle status and ownership, node registration of the task and version, a local review digest and a valid permit. Never generate approvals automatically, resubmit an uncertain request or start merely because a device became idle.

1. A node maintainer exclusively registers `approvals/<operation_id>.json` for one approval with access limited to the maintenance user. Include `operation_id`, `target`, `task_sha256`, `release_sha256` and `expires_at`. Calculate both digests with `execution.checksum` over the complete job and node manifest respectively. Expiry cannot exceed task authorization. Messages and queued jobs cannot generate approvals.
2. Only for a reviewed `planned` result, run `gpu-permit --pool` and `gpu-execute --pool` with the same `--queue`, `--operation-id` and `--approve-sha256`. Rechecks cannot extend validity. Windows uses the private `gpu-live` ledger, separate from CPU pilot and legacy delegation.
3. The [node handler](../src/agent_bridge/scheduler/live.py) rechecks authorization and reuses [supervisor](../src/agent_bridge/scheduler/execution.py) and [pool](../src/agent_bridge/scheduler/pool.py) locks, post-lock checks and receipt recovery. Recheck capacity, device and driver before the child starts. Only owner jobs sharing a lock directory cooperate. External schedulers remain independent.
4. After intent, use only `gpu-execution-status --pool --operation-id OP_UUID`. Preserve unknown state until reliable exit evidence arrives. Use the original `--pilot` domain for historical CPU records.

[Control tests](../tests/test_live.py) use synthetic state and an in-memory driver interface. Busy-device acceptance covers sampling, mapping, launch refusal and absence of execution records. Verify CUDA I/O, end-to-end execution, live lock release and application models separately.
