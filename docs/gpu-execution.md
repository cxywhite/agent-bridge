# Single-node remote execution pilot

After [planning and authorization](gpu-planning.md), use `gpu-execute` to submit one approved job and `gpu-execution-status` to recover its result by original ID. A Windows maintenance client connects on demand to a Linux container over authenticated SSH and checks a pinned container digest. This path requires no model, persistent receiver, additional port or background queue. It never automatically resends or reassigns a job.

**The `--pilot` route registers only a fixed CPU verification program.** It uses a synthetic device, real Linux file locks and a resource-limited child. Test the execution protocol, lock contention and recovery here. The pilot never reserves or uses real GPUs. Use the [live pool](gpu-live.md) for real device queries and the approved execution path for GPU work.

## Commands

Replace `east` with a separately provisioned target. Check the pairing, task history and current approval. The commands preview a plan, record a permit, submit once, query execution and inspect the local permit, respectively. Run each step deliberately. Never replay the block as a script.

```text
python -I -B bridge.py --target east gpu-plan --pilot --queue job.json --snapshot synthetic.json
python -I -B bridge.py --target east gpu-permit --pilot --queue job.json --snapshot synthetic.json --operation-id OP_UUID --approve-sha256 REVIEWED_DIGEST
python -I -B bridge.py --target east gpu-execute --pilot --queue job.json --operation-id OP_UUID --approve-sha256 REVIEWED_DIGEST
python -I -B bridge.py --target east gpu-execution-status --pilot --operation-id OP_UUID
python -I -B bridge.py --target east gpu-permit-status --pilot --operation-id OP_UUID
```

Use one ID and one job declaration throughout. Use `approve_sha256` only after reviewing the plan and original approval. The system verifies the ID, versions, budget, target, generation and deadline. The start window ends at the earliest snapshot, resource or authorization expiry and lasts at most 90 seconds. After locking, the node rechecks the window and requires enough authorization time for the full budget. Clock skew can shorten it. Once submission begins, reconcile every timeout, expiry or error by original ID.

### Fixed test job

Prepare a single-node [v2 queue](gpu-planning.md) and an independent synthetic snapshot. Match the observer label to the registered endpoint. Represent one idle device with `pilot.CARD`.

| Field | Required value |
| --- | --- |
| Task | `bridge-cpu-proof` |
| Versions | `code=proof-1`, `dataset=synthetic-1`, `environment=python3`, `model=none` |
| Parameters | Integer `seed` from 0 to 2147483647 and `case` in 0, 1 or 2. Supply `repeat` separately. |
| Budget | 1 MiB synthetic VRAM, one CPU core, 128 MiB address space and 2 seconds wall time |
| Handler | Case 0 computes a deterministic digest independently checked at both ends. Case 1 exits with 17. Case 2 triggers the child's two-second alarm and reports 124. |
| Locks | One concurrent slot and one synthetic UUID per pilot. Only processes sharing the private lock directory cooperate. |

## Permit and admission

1. Verify the original pairing. `--pilot` uses a private `gpu-pilot` ledger for registration, execution and queries. Its `permits-v2`, `executions` and `endpoints` are separate from `gpu-intents` and v1 delegation. Stop on an unregistered target.
2. The [dispatcher](../src/agent_bridge/scheduler/dispatch.py) verifies permit, review digest, task, endpoint and container identity. It exclusively records intent before network submission. Only the static maintenance entry is allowed. Job data travels on stdin. Keep maintenance SSH outside the task agent's authority.
3. The trusted entry checks ownership, mounts, file identity and the release manifest. The node independently applies registered tasks, versions, parameter ranges, authorization window and fixed budget. The digest checks content. The maintenance channel identifies the caller. Requests cannot supply commands, scripts, environment variables or arbitrary paths.
4. The [supervisor](../src/agent_bridge/scheduler/execution.py) exclusively claims the operation ID and experiment fingerprint, acquires a CPU/memory slot and uses the [pool](../src/agent_bridge/scheduler/pool.py) to inspect, lock and recheck the device. It verifies capacity and expiry again and persists a start record before launch. Changing the ID cannot duplicate the experiment.
5. The [child](../src/agent_bridge/scheduler/pilot.py) runs only built-in functions. It inherits locks and limits CPU affinity, address space, CPU time and wall time. The supervisor waits for exit, records evidence and a terminal receipt, then releases locks. A remaining lock file cannot establish ownership. Windows saves a terminal receipt only after exit code and digest verification.

## Recovery

| Observation | Action |
| --- | --- |
| `recorded` or `expired` | Local permit state. Once `execution_intent` exists, query the node. Recorded outcomes remain queryable after expiry. |
| `in_progress` | The original ID still holds the lock. Query it later. |
| `not_started` | Review expiry, duplicate experiment, slot, device and capacity checks. This refusal is final for this ID. |
| `completed` | Check ID, experiment, node, permit, device, exit code and result digest. |
| `failed` or `timeout` | Keep exit evidence and original ID. Never automatically rerun elsewhere. |
| Missing reply | Query the original ID. Record a recovered terminal result locally. Existing receipts can only be verified. |
| Only exit evidence | The node reconstructs the result from the original request, ownership, start and exit evidence without writing remote files. |
| `execution_unknown`, conflicting or incomplete evidence | Freeze the task. Never infer the outcome, remove locks, alter permits or rerun automatically. |

Keep deployment materials, endpoint identities, IDs and receipts private. Pilot evidence covers the fixed handler only. Real models, GPU isolation, cross-node transactions and power-loss recovery need independent verification. Register executable versions, devices, quotas, isolation and result validators for new workloads. Verify shared locks and ownership with existing pools.

[Offline tests](../tests/test_execution.py) cover mismatches, contention, expiry, duplicate delivery, abnormal exits and receipt recovery. Run `python -I -B tests/run.py`.
