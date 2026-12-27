# Plan a single-GPU experiment and record a permit

Use `gpu-plan` to match experiments to resources. To pin an assignment, use `gpu-permit` to exclusively record a first-generation permit on the same initiator. Default snapshot mode sends no messages, starts no experiments and reserves no GPUs. [Live pool mode](gpu-live.md) uses `--pool` to check devices and approvals online. The separately registered [CPU pilot](gpu-execution.md) can consume a permit and query results by original ID. Legacy [explicit delegation](gpu.md) accepts only v1 queues.

## Prepare a declaration

Save this example to a new private file. The Unix timestamps have expired. Supply actual sample times, approved deadlines and distinct operation IDs. Use trusted local declarations. A task cannot grant itself permissions by filling out fields.

```json
{
  "schema": "bridge-gpu-queue/2",
  "pools": {
    "east": {
      "node": "lab-one",
      "observed_at": 1710000000,
      "cpu_cores": 4,
      "memory_mib": 16384,
      "profiles": [{
        "task": "trial",
        "versions": {"code": "c1", "environment": "env1", "model": "m1", "dataset": "d1"}
      }]
    }
  },
  "jobs": [{
    "operation_id": "64861702-9cfb-4d4f-bc78-fdd10ac14b31",
    "task": "trial",
    "params": {"seed": 17},
    "repeat": 0,
    "versions": {"code": "c1", "environment": "env1", "model": "m1", "dataset": "d1"},
    "requires": {"min_free_mib": 4096, "cpu_cores": 2, "memory_mib": 8192, "runtime_seconds": 600},
    "authorization": {"targets": ["east"], "expires_at": 1710003600, "max_runtime_seconds": 900},
    "preferred": "east"
  }]
}
```

- Declare available CPU cores, RAM and verified version combinations per node. Require a full match for a combination. Use traceable pinned identifiers. The planner neither scans environments nor downloads models. Resource declarations and GPU snapshots expire independently within 90 seconds each.
- Each job requests one card. Allowed targets must be explicitly listed pairings. Use `null` for no preference. Apply hard constraints, prefer the requested node, then minimize excess free VRAM. Deduct CPU, RAM and devices in queue order for this round. Keep jobs that do not fit waiting while smaller jobs can proceed.
- Both v2 planners require a positive start window. With a 90-second runtime, 89 or 90 seconds remaining blocks placement and 91 seconds allows less than one second to start. A job with insufficient time consumes no preview capacity. `valid_until` is exclusive and takes the earliest of the device deadline, resource expiry and `expires_at - runtime_seconds`. Device evidence must be current at admission. The authorization covers the entire run. Nodes still apply independent checks.
- A future resource declaration reports `resources_future_timestamp`. At 90 seconds old it reports `resources_expired`. Check both clocks before obtaining new measurements. The planner never shifts timestamps.
- `params` accepts up to 64 integers including a nonnegative `seed`. Supply `repeat` separately. The `bridge-experiment/1` fingerprint covers task name, parameters, four versions and repeat number. Changing node, budget or operation ID leaves experiment identity intact. The review digest separately binds the complete job, target, observer, generation and earliest deadline.
- Follow [v1 snapshot validation](gpu.md#plan-from-snapshots) and input limits. Queues allow 1 MiB, 16 nodes and 1,024 jobs. Labels start with an alphanumeric character and use up to 64 letters, digits, dots, underscores or hyphens.

## Local commands

```sh
python -I -B bridge.py --target east gpu-plan --queue batch.json --snapshot lab-one.json
```

For multiple targets add `--also-target west` and its `--snapshot`. Targets must match the queue exactly. Only `planned` entries qualify. Verify the original authorization, node and `approve_sha256` before execution. Replan and review changes in timing, parameters or target. Use the selected node as `--target` for registration.

```text
python -I -B bridge.py --target east gpu-permit --queue batch.json --snapshot lab-one.json --operation-id OPERATION_UUID --approve-sha256 REVIEWED_DIGEST
python -I -B bridge.py --target east gpu-permit-status --operation-id OPERATION_UUID
```

The operator must first prepare private `gpu-intents` and its `permits-v2` subdirectory beside the registry. Use local directories without mounts or links, writable only by the current user. Linux checks ownership and modes. Windows maintainers verify ACLs. Preview requires no new directory. Registration uses only offline `check` and never calls `ask`.

| Result | Action |
| --- | --- |
| `waiting` | Review versions, freshness, authorization deadline and remaining capacity. Hold issuance. |
| `reconcile` | Inspect the original ID. For a fingerprint match with another operation, use `original_operation_id`. |
| `recorded` | Both permit records and the legacy duplicate guard agree. With `execution_intent`, use `gpu-execution-status` for the execution outcome. |
| `expired` | The permit expired. Ownership persists. Exit remains unproven. |
| Incomplete or conflicting records | Preserve everything and reconcile by ID, fingerprint and original node. Never resubmit automatically. |

## Legacy records and recovery

Use one private ledger set per domain. Unversioned legacy delegation records block automatic registration. v2 exclusively creates a guard at the old fingerprint location first, preventing legacy clients from delegating the same task and parameters. **This has a lasting effect on legacy delegation.** Use a separate test pairing for initial trials.

Next, register permits exclusively by experiment fingerprint and operation ID. After interruption a registered fingerprint blocks issuance under a new ID. Read back all three records and require agreement before reporting success.

Exclusive creation protects against duplicate issuance within a ledger. The multi-step write provides no cross-machine transaction or full power-loss recovery guarantee. Planning accounts only for the current round. The [CPU pilot](gpu-execution.md) covers single submission, admission, quotas, synthetic device locking and exit reconciliation. The [live pool](gpu-live.md) covers on-demand observation and busy checks. Validate real execution independently. Multi-generation permits and automatic cross-node reassignment remain future work for this path.

[Planner and ledger](../src/agent_bridge/scheduler/planning.py) · [Isolated tests](../tests/test_planning.py) · [Architecture](architecture.md)
