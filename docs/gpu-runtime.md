# Scheduler runtime and two-sample readiness checks

A Windows maintenance client with registered pools can use `gpu-readiness` directly. A trusted host must explicitly assemble the Python runtime. Existing clients, queues, pilots and live pools remain independent until integrated.

## Discover observation capabilities

Messaging `capabilities` describes the message channel. Check GPU observation separately. This command checks local registration for two targets without connecting.

```powershell
python -I -B bridge.py --target east gpu-preflight --also-target west --gpu-count 2 --min-free-mib 8192
```

| Source option | Evidence and scope |
| --- | --- |
| Default | `local_binding` checks the local pairing and pinned pool endpoint. Registered routes suggest a query command. Device counts remain `null`. |
| `--snapshot <file>` | `configured_observer` reads local Observer v1 or Router v1 data, matches registered node names and respects original clocks and expiry. Outputs omit process details. |
| `--observe` | `approved_maintenance_receipt` allows up to four concurrent node queries by authorized operators. Execution endpoints sample twice. Node `sampled_at` and client `valid_until` use Unix seconds on their respective clocks. Recheck the five-second lifetime at aggregation. |

Live discovery validates all bindings first, skips unconfigured or duplicate bindings and aggregates in request order. `query_ms` includes connection, sampling and verification. `wait_for_batch_ms` measures time from completion to aggregation. Earlier observations can expire while waiting. Return `unknown/expired` with timing intact and device, candidate and group counts null. A [managed connection](usage.md#windows-maintenance-connections) can exclude proven pre-send delays from sample age. Otherwise age starts at query initiation.

To see each result early, add `--as-ready` to an approved online check. The default single JSON receipt becomes JSON lines. Each `bridge-preflight-event/1` summary appears in completion order. The final `bridge-gpu-preflight/1` remains in request order. Check freshness at emission and again at completion. Inspection-only endpoints take a single `approved_inspection` observation and always leave candidate counts null.

The event includes `source` and `remaining_ms` at emission, rounded down using the shorter remaining lifetime on the client wall and monotonic clocks. Zero can include a fraction of a millisecond. Discard expired counts and use the final receipt for batch freshness. The `transport` object contains measured `gate_ms`, `handshake_ms`, `request_ms` and `attempts` when available. Missing measurements are null. Query duration includes connection work and cannot determine the age of a sample. No event grants execution rights.

```powershell
python -I -B bridge.py --target east gpu-preflight --also-target west --also-target north --also-target south --observe --as-ready
```

Use `expired_during` to distinguish `query`, `batch_wait` and `wall_clock`, where the client wall clock reached expiry before its monotonic clock. Refresh only the needed node if authorized. The command never automatically repeats a completed sample or submits an experiment. Recheck devices and authorization independently before launch.

Snapshot and live sources are mutually exclusive and require a local pinned endpoint. `role` identifies the reader or maintenance observer without granting rights. Do not infer an agent's device view or submission rights from maintenance results. There is no source fallback for missing registration, read errors or expiry.

- `supported` confirms capability. Offline checks return `reason=not_sampled`. After sampling, `inventory` counts visible devices, `candidates` counts cards meeting the threshold and `group_available` checks whether the node alone can satisfy the request.
- `not_configured` indicates missing registration, `forbidden` explicit refusal, `unobservable` insufficient visibility or telemetry and `unknown` uncertain binding or freshness. Preserve other nodes' successful results.
- An empty container view gives `null`. A valid host snapshot explicitly reporting zero devices gives 0. When all visible cards are busy, inventory is positive and candidates are 0. `can_submit` stays false. Preflight initializes no CUDA, reserves nothing and issues no permits.

## Compare two samples

Check local bindings, task history and query approval first. Run from the repository root. Replace east and west with registered targets. Each node needs two qualifying cards to produce a group. One card on each node cannot satisfy this request.

```powershell
python -I -B bridge.py --target east gpu-readiness --also-target west --gpu-count 2 --min-free-mib 8192
```

The [reader](../src/agent_bridge/scheduler/readiness.py) checks every target and container binding offline. In argument order, the [maintenance channel](../src/agent_bridge/scheduler/dispatch.py) calls the deployed [capacity handler](../src/agent_bridge/scheduler/live.py) twice per container, 0.25 seconds apart. It uses indices in manifest order and aggregate metrics. Changed order, duplicates, mismatched targets or malformed receipts stop verification.

| Field | Interpretation |
| --- | --- |
| `observed` and `devices` | Indices meeting the threshold in both samples and the second summary. The interval between samples remains unobserved. |
| `observed_group` | One group if enough candidates exist. Empty gives `waiting_for_gpu`. A group still requires `approval_required`. |
| `elapsed_ms` | Per-node query time including connection and checks. Nodes sample at different times. |
| `remote_minus_receive_ms` | Remote receipt time minus local arrival, including transit effects. Unsuitable for clock calibration or cross-host ordering. |
| `runnable`, `permit_issued`, `reservation`, `submitted`, `automatic_retry` | All false. No background work remains. |

Default request is one GPU with at least 2,048 MiB free. [Live pool](gpu-live.md) checks apply. A previous idle observation carries no launch authority.

## Assemble a scheduling domain

One coordinator drives [Domain](../src/agent_bridge/scheduler/domain.py) serially. A trusted host authenticates participants, supplies handlers and capacity events, enforces resource limits, waits for exit and reclaims preparation caches. See the [node fixture](../tests/test_runtime.py) and [two-node tests](../tests/test_domain.py).

| Component | Host responsibilities |
| --- | --- |
| `coordinator.Queue` | Keep v2 logical jobs and registered target/node identities in an independent directory. Stop if the parent holds legacy execution ledgers. Give each experiment one domain. |
| [Registration, Authority, Gate](../src/agent_bridge/scheduler/attempts.py) | Supply reviewed job digest, card count, allowed attempts and optional fixed target. Keep one durable coordinator ledger and separate private consumption ledgers per node. Preserve bindings across restarts. |
| [Handler, ReadyCache](../src/agent_bridge/scheduler/runtime.py) | Implement trusted local authorization, CPU-only preparation and a synchronous worker. Bound declared CPU, RAM and TTL. Enforce bandwidth and actual costs externally. |
| `LocalNode` | Supply `node_id`, target gate, handlers, device registry, shared lock directory, trusted sampling and capacity checks. Across hosts, provide `clock_bounds` in seconds for coordinator time minus node time. Return `None` if unknown. Zero skew is valid only on the same clock. |
| [Evidence](../src/agent_bridge/scheduler/progress.py) | Use separate private node directories with total byte and file limits. The guarded Linux adapter needs persistence. Other handlers without evidence keep progress in memory while retaining permit and result ledgers. |
| `Domain(queue, authority, nodes, policies, inbox=...)` | Index nodes by target and policies by logical job ID. Drain optional diagnostics separately. |

```python
# The trusted host verifies all inputs. Each capacity event can start at most one group.
events = [("queued", ()), ("tick", ()), ("capacity", ("west", "east"))]
for result in service.serve(events):
    report(result)
```

### Preparation and admission

`prepare` rechecks approval while waiting and retains results within budget. A capacity event checks dependencies, queue age, registered versions and availability. Prefer stable devices when a card was busy within three minutes. When it is the only option there is no mandatory three-minute wait. Acquire all UUID locks in order, recheck the whole group and release acquired locks if any member fails. Only cooperating owner processes sharing the directory are coordinated.

Default to one prepared copy per job. With approval for multiple copies and independent read budgets, pass `preparation_sources` to map targets to verified storage IDs. Keep one copy per source. Treat unknown sources as potentially shared. `prepare(available)` favors notified nodes, then valid caches and recent timings. Issue another preparation event if a prepared node becomes ineligible.

`queued` prepares on admission to the queue. With an empty target list it skips dispatch. Otherwise it also checks those targets once. The host supplies idle `tick` events for expiry and calls each node's `cache.close()` at shutdown. No independent cleanup thread runs. Hits never extend TTL. Require matching handler, job digest, file identity, authorization and budget. Release on RAM pressure, suspension, expiry or revocation. Prepare again on resume. Lost device contention alone may preserve the cache within TTL. The coordinator still confirms the next attempt.

Keep up to 32 preparation estimates per node by task and version. Weight new and previous estimates equally. Reorder only when every candidate has an estimate from the last five minutes and savings reach both 100 ms and 10%. Otherwise use notification order.

After durable assignment only one node may consume the permit. Fixed-node policy restricts the target. Explicit `offline=True` permits offline use only after preconfirmation on that node. Offline reassignment is disabled. A start window lasts at most 90 seconds. The entire clock uncertainty interval must fit the permit and remaining runtime.

`Handler.run(prepared, devices, trace)` holds locks from initialization through all owner exits and returns a tuple of per-card exit codes. The handler enforces UUID binding, synchronized start, health checks, timeouts and child termination. Record external load changes as observations. Because calls block synchronously, a single loop cannot supervise concurrent remote workers as a daemon.

See [Linux workers and Ouro](gpu-worker.md) for device scope, child receipts and model headers. A `guarded` handler also receives a pre-launch check. Parent and child independently verify permit and device scope.

## Recovery and group protection

- Wait on missing devices or preparation. After refusal under a permit, require confirmed non-start and release from the original node plus authorization for a new generation. Preserve queue age and back off 1–60 seconds. Default to one attempt, maximum 128. Retrying confirmed failed exits also requires `retry_failed=True` and host review of checkpoints and side effects.
- Call `service.reconcile(op)` first. Only to withdraw an explicitly unconsumed permit, use `service.release_unstarted(op, attempt_id)`. Consumption and release compete for one exclusive record. Expiry cannot justify resubmission after missing records, consumption without exit proof or disconnection. Review `service.reconcile_required`. Dependents wait for blocked jobs.
- `Backfill` counts smaller owner jobs bypassing a prepared, feasible group. The illustrative default protects it for 60 seconds after three bypasses, restricting only overlapping later work. This in-memory window resets on restart. Production thresholds and guaranteed finish times remain unverified.
- Per-device timelines use digests, monotonic time, wall time and sequence. Use `trace.worker` for owner PID and creation time, `trace(uuid, step)` for first allocation or work, and `trace.observe` for attributable external changes. Missing or overlapping intervals leave order unknown. A start record alone cannot establish exit.
- Retain 32 recent observations in memory. Reserve 64 KiB and two files per attempt. Defaults allow 8 MiB per evidence directory per UTC start day and up to 4,096 slots subject to cumulative limits. Pause new admission at capacity and preserve records. Monitor other ledgers and actual disk space separately.

## Shared knowledge and diagnostics

[Knowledge](../src/agent_bridge/scheduler/knowledge.py) uses only an installed, digest-pinned `knowledge.pyz shared`. Trusted configuration verifies scope, source revision and environment. Send redacted questions and hints only. Timeout is five seconds and response acceptance is limited to 2,048 bytes. The reader must limit output before the adapter checks it on return. There is no personal-library fallback.

`search`, `read` and `check` provide references only. Associate adoption feedback only after mapping a verified source and full revision to the original entry UUID. `propose`, `feedback` and `report_failure` exclusively append redacted candidates to a separate bounded local outbox, default 1,024 items. Three independent successes for the same revision and data class without counterexamples allow `suggest_rule` to recommend review only. No automatic publishing, synchronization or rule execution follows.

[Advisor](../src/agent_bridge/scheduler/advisor.py) runs separately via `Inbox.drain_one()`. Apply deterministic rules to known cases. Deduplicate unknown cases by scope, version, phase, signature and five-minute window. Search shared knowledge first. Defaults allow two model calls and 4,096 tokens per job, reserving 1,024 per call and charging greater provider-reported usage against later budgets. Reconcile unknown replies by original request. A new window alone never resends an incident.

`BridgeProvider(model, send)` builds structured messages. The host injects a sender bound to the model and scope, taking a stable ID, contract and budget and returning structured bytes and trusted provider usage. `Consultation` calls Codex only with explicit escalation approval and an initial recommendation for review. Action codes guide diagnosis. The module provides no configured online model, automatic sender or knowledge write access.

## Regression checks

Run `python -I -B tests/run.py` for [permit exclusion](../tests/test_attempts.py), [progress evidence](../tests/test_progress.py), [readiness](../tests/test_readiness.py), [knowledge revisions](../tests/test_knowledge.py), [diagnostic budgets](../tests/test_advisor.py) and [consultation isolation](../tests/test_consultation.py). Validate live queries, real computation, provider costs and persistent overhead separately.
