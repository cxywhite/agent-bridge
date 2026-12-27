# Offline queue for multiple nodes

**Deferring an experiment holds its dependents while independent work remains eligible.** Multiple sessions on one coordinator share a local directory. `gpu-queue-*` commands operate on local files only. They never query a model, contact a node, issue permits, start computation or poll in the background. Deferrals, bindings and GPU counts constrain this planner only. They cannot revoke a permit, change another execution path or interrupt running work.

## Setup

A maintainer must prepare a private empty `gpu-queue` directory beside the local registry. The source entry point uses `.local/gpu-queue`. Use an approved local filesystem without shared mounts, links or synchronization. Linux checks ownership and private mode. On Windows, verify ACLs in advance. Commands stop if the directory is missing. They never create or switch it. Keep only queue event files there and protect declarations containing raw task parameters.

When `gpu-queue-status` without an operation ID reports `private_queue_directory_required`, check the local directory and its parent. The query reports `not_submitted`. With an original ID the historical outcome remains unknown. Verify the original ledger before taking any further action.

Use the [v2 declaration](gpu-planning.md#prepare-a-declaration) for each batch. First registration pins the target set and observer names. Supply that same set with `--target` and repeated `--also-target` on each call. The queue retains jobs and bindings. Supply current resources and snapshots again when planning. Registration checks local inputs only. Verify remote availability and pairing authority separately.

## Register and query

Use the example target `east` only in a configured private test environment. Replace placeholders with original IDs and the current job revision.

```text
python -I -B bridge.py --target east gpu-queue-add --queue first.json --defer
python -I -B bridge.py --target east gpu-queue-add --queue followup.json --after FIRST_UUID
python -I -B bridge.py --target east gpu-queue-add --queue independent.json --priority 2
python -I -B bridge.py --target east gpu-queue-status
python -I -B bridge.py --target east gpu-queue-status --operation-id FIRST_UUID
```

- `--defer` puts newly registered jobs on hold. Otherwise they enter waiting. Replaying identical jobs, priorities, initial deferral and dependencies preserves later state changes. Mixed batches add only new jobs. An ID conflict, duplicate experiment under another ID or an existing local execution record blocks the whole addition.
- `--gpu-count N` persists 1–32 cards per job, default 1. Re-registration must agree. `STRICT_PACK` requires all cards on one node, each meeting `min_free_mib`. Charge CPU and RAM once for the job. An incomplete group consumes nothing. `group_free_mib` lists each card and `free_mib` gives the minimum. Group placement here is preview-only. A v2 single-card launch or receipt cannot execute the group plan or unblock dependents.
- Repeat `--after` for predecessors from earlier batches. Reject unknown, duplicate and within-batch references. Require a local `completed` receipt verifiable in a single ledger. Compare original task, permit, node, endpoint digest, intent, receipt structure and digest. Verify artifact contents, scientific conclusions and current remote state separately.
- A job's `revision` advances only for changes to that job. Global `sequence` may be larger. Defer and resume require the original ID and current revision. Resume restores eligibility for the next manual preview without extending authorization.

```text
python -I -B bridge.py --target east gpu-queue-hold --operation-id OP_UUID --revision CURRENT_REVISION
python -I -B bridge.py --target east gpu-queue-resume --operation-id OP_UUID --revision HELD_REVISION
```

## Preview an assignment

`resources.json` contains only the schema and [v2 pool declarations](gpu-planning.md). Replace expired example times with verified current measurements and matching [observer snapshots](gpu.md#plan-from-snapshots). Never edit timestamps or omit process information to create apparent capacity.

```json
{
  "schema": "bridge-gpu-resources/1",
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
  }
}
```

```text
python -I -B bridge.py --target east gpu-queue-plan --resources resources.json --snapshot lab-one.json
```

Add `--explain` to diagnose `no_matching_capacity`. Each matching authorized target in `capacity` reports the required card count, idle candidates left in the preview, how many meet the per-card threshold (`eligible`) and the failed constraints. For example, `required=2` and `eligible=1` leaves that one card available for the next job. Unknown counts are null. Check `gpu_count`, `min_free_mib`, `cpu_cores`, `memory_mib` and any `_charged_earlier` markers for capacity already counted in this pass. At most 256 target summaries are emitted per report. `capacity_truncated` marks omitted rows. Explanations leave ordering, placement digests and bindings unchanged.

Repeat `--snapshot` across nodes or supply one router report. Read the inventory once per round. Check versions, authorized targets, time remaining, CPU, RAM and VRAM per card. Allocate each card at most once. Base priority ranges from 0 to 9 and defaults to 0. Every 600 seconds of eligible waiting adds one point up to 9. Deferred time does not count. Break ties by accumulated wait, then registration order. Smaller jobs may use spare capacity when a larger job cannot fit. This policy neither predicts release times nor guarantees start times for large jobs.

| State | Meaning and action |
| --- | --- |
| `deferred` | Stays on hold even if capacity becomes available |
| `blocked` | Budget exceeds the authorization window or dependencies remain. Inspect `reason`, `first_pending` and `pending_count`. |
| `waiting` | Awaiting manual planning or sufficient capacity. Check versions, node state and authorization. |
| `candidate` | Fits this preview. `valid_until` reflects resource expiry and the full runtime budget. No device is allocated. |
| `reconcile` | Local evidence exists or the ledger is incomplete. Use the original node and ID. Freeze reassignment and resubmission. |

`bridge-queue-report/1` omits raw parameters, process lists, GPU UUIDs and permit digests. Top-level `submitted=false` describes only the current command. For older submissions inspect the job itself. Lookup checks ID and fingerprint across `gpu-intents`, `gpu-live` and `gpu-pilot`.

A permit alone yields `local_permit`. An intent without a trusted terminal outcome remains `execution_unknown` or requires review. Terminal jobs stay in `reconcile` to avoid rescheduling. `reported_state` contains the local receipt outcome. Matches across ledgers suspend both matching and dependency release.

## Use capacity summaries

In an environment authorized to read snapshots, `gpu-queue-offer` applies the same busy-device checks to one observer. The command requires a local registry, reads no queue and does not verify a remote pairing. It prints one `bridge-gpu-offer/1` JSON object. The example assumes two reviewed outputs saved privately and both targets in the queue and resource declaration.

```text
python -I -B bridge.py --target east gpu-queue-offer --node lab-one --snapshot lab-one.json
python -I -B bridge.py --target west gpu-queue-offer --node lab-two --snapshot lab-two.json
python -I -B bridge.py --target east gpu-queue-plan --also-target west --resources resources.json --offer east.json --offer west.json
```

Allow one offer of up to 8 KiB per target. Never mix `--offer` and `--snapshot` in one round. Missing, future and expired measurements supply no capacity. The earliest snapshot or router expiry applies, capped at 90 seconds. Verify target, node, digest and duplicate devices across nodes. Busy devices retain a digest with zero capacity to prevent double counting.

For a rejected export, `gpu_offer_future_timestamp`, `gpu_offer_expired` and `gpu_offer_invalid` identify separate timing failures. A plan using an existing offer compares its start and expiry against the planning clock independently for each target.

Offers omit processes and raw UUIDs but retain linkable device digests, node names and capacity. Use only trusted private files. Checksums detect changes without establishing provenance or current availability. This command transfers no files.

## Compare expected finish times

Add `--costs costs.json` to `gpu-queue-plan` or `gpu-queue-bind`. This example uses fictional IDs and times. The job prefers east, allows both targets and has at least 60 seconds of runtime budget.

```json
{
  "schema": "bridge-gpu-costs/1",
  "observed_at": 1710000000,
  "margin_seconds": 10,
  "jobs": {
    "64861702-9cfb-4d4f-bc78-fdd10ac14b31": {
      "east": {"queue_seconds": 30, "data_seconds": 0, "environment_seconds": 0, "execution_seconds": 60, "handoff_seconds": 0},
      "west": {"queue_seconds": 0, "data_seconds": 8, "environment_seconds": 2, "execution_seconds": 60, "handoff_seconds": 5}
    }
  }
}
```

Check versions, authorization, bindings and capacity first. Add queue, data preparation, environment preparation, execution and handoff seconds. East totals 90 seconds and west 75. The expected 15-second gain exceeds the 10-second margin, so west wins. On equality retain the feasible preferred node. `estimated_seconds` gives total time. `gain_seconds` appears when the preferred node is comparable.

Require nonnegative integer durations and positive execution time within budget. Authorization must cover the full runtime budget plus the four other costs.

Unlisted jobs favor the preferred node, then the feasible group with the least total free VRAM. Listed jobs compare only authorized nodes with estimates. Check `stale_costs` for estimates at least 90 seconds old or from the future, `cost_unavailable` for missing usable estimates and `cost_exceeds_authorization` for excessive preparation time. This planner collects no historical durations and cannot infer data access rights.

## Bind and release a node

An unbound candidate has a `placement_sha256`. Review the original ID, node, card count and expiry. Repeat the same full-queue preview inputs with the selected node as `--target`. Here west won using the cost file above.

```text
python -I -B bridge.py --target west gpu-queue-bind --also-target east --resources resources.json --offer east.json --offer west.json --costs costs.json --operation-id OP_UUID --placement-sha256 REVIEWED_DIGEST
python -I -B bridge.py --target west gpu-queue-status --also-target east --operation-id OP_UUID
python -I -B bridge.py --target west gpu-queue-unbind --also-target east --operation-id OP_UUID --revision CURRENT_REVISION
```

Binding appends an event. Changes to the queue head, selected group, target resources or job estimates invalidate the digest. Preview again on `queue_placement_changed`. After a lost response query the original ID first. `bound_target` constrains later selection without locking devices, reserving capacity or granting execution. Expiry, outages, deferral and resume preserve the binding. Each preview rechecks current devices in priority order.

Unbinding requires the current bound target and job revision. Stop changes on a permit, intent, receipt or incomplete record. Reconcile the original ID. Success on another node cannot satisfy a bound job's dependency. Local release does not notify the remote queue and cannot authorize reassignment of remote work.

## Consistency and recovery

Older single-card queues remain readable. Events `add_group`, `bind` and `unbind` require the newer coordinator. Older readers stop replay at those events. Use one version per directory and retain complete history.

Each batch addition or state change appends one `bridge-queue-event/1` file with consecutive sequence and previous digest. Exclusive creation selects one writer per sequence. Flush and read back each file. After `queue_write_reconcile` or a lost reply, inspect the original ID, revision and `head_sha256`. Refresh on concurrent changes. Preserve all files and stop appending if records are missing, damaged or inconsistent. A digest chain alone cannot detect rollback of an entire directory.

Limits per directory are 1,024 experiments and 4,096 events. Each input batch is limited to 1 MiB. There is no automatic cleanup. At capacity retain the records for review. Queue and execution ledgers have no shared transaction. Previews may expire. Actual delivery always requires authorization, admission and locking. This queue does not provide cross-host sharing, automatic submission, reassignment or group launch.

[Coordinator](../src/agent_bridge/scheduler/coordinator.py) · [Placement](../src/agent_bridge/scheduler/placement.py) · [Queue tests](../tests/test_coordinator.py) · [Placement tests](../tests/test_placement.py) · [Architecture](architecture.md)
