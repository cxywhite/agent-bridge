# Resource observations and check results

On Windows, `gpu-inspect` reads GPU, container and model metadata in an independently deployed and verified batch. Use the original batch and digest. The command checks the pinned container identity, deployed files and a fresh nonce. It issues no permit and reserves no device.

```powershell
python -I -B bridge.py --target east gpu-inspect --batch $batch --approve-sha256 $pin --collection models --model-name Ouro-1.4B --headers
python -I -B bridge.py --target west gpu-inspect --batch $batch --approve-sha256 $pin --collection loop_transformer_model --model-name Ouro-1.4B --headers
```

Omit model options for resources only. `--kv-relative` identifies an existing path under the maintenance implementation's fixed read-only data root for storage attribution; it does not select an arbitrary mount. Confirm that root in the operator's deployment record. Use a fixed collection and a single-component model name. Link protections still apply. Unsupported paths return a check failure. Batch directories never accept arbitrary code.

Use `gpu-preflight` for concurrent queries of the same approved read-only batch. Missing maintenance endpoints return `not_configured` without switching channels.

```powershell
python -I -B bridge.py --target east gpu-preflight --also-target west --observe --inspection-batch $batch --inspection-sha256 $pin
```

One observation supplies facts only. Candidate counts remain null. An authorized executor must recheck an entire multi-GPU group. `sample_age_upper_ms` uses the local query start, or a verified timestamp just before sending the request on a managed connection. `fresh_for_decision` becomes false at five seconds. Aggregation also counts time waiting for other nodes. `sampled_clock=node` and `valid_clock=client` identify distinct time domains. Do not compare absolute values across machines. Known disconnects, timeouts and explicit denials have bounded reason codes. Unknown failures omit raw exception text.

## Onboard a node for observation only

A maintainer may register an `inspection_only` endpoint for a paired target, binding container, private observation directory, source manifest, batch and digest. Deploy only inspection modules and dependencies. They run on demand without a daemon. Replace `YOUR_REGISTERED_TARGET` with the exact label from your local pairing instructions. Check locally first. Use `--observe` only with approval.

```powershell
python -I -B bridge.py --target YOUR_REGISTERED_TARGET gpu-preflight
python -I -B bridge.py --target YOUR_REGISTERED_TARGET gpu-preflight --observe
```

When offline results show `reason=inspection_only_endpoint` and `query=gpu-inspect`, online queries use the registered read-only batch automatically. Explicit batch and digest must match registration. Never apply one node's digest across differently provisioned targets. Model inspection still requires explicit `gpu-inspect` arguments and verified read-only mounts.

Read `gpu.state`, `gpu.reason`, `resources.admission.state` and freshness. `gpu.device_view` reports control-device visibility and a count of visible character devices numbered 0–31. Only file types are checked. Unknowns remain null. Device files alone cannot prove driver access. `driver_unavailable` alone cannot prove a broken host driver.

Even with driver access and a verified budget, `candidates` and `group_available` remain null and `can_submit` false. These endpoints reject trials, weight preparation, execution and snapshot substitution. Model compatibility, budget, group rechecks and permit reconciliation need separate execution acceptance.

| Result | Scope |
| --- | --- |
| `gpu` | Fixed `nvidia-smi` query, five seconds, 64 KiB each for stdout and stderr. Distinguish driver failure, denial, timeout and unverifiable state. Redact device identifiers and omit other users' processes. |
| `resources.memory` | Process cgroup and visible ancestor headroom. Separate finite, visibly unlimited and unknown bounds. Report visible system RAM independently. |
| `resources.cpu` | Affinity and quota separately. Logical CPU count alone is insufficient. |
| `model.checks` | Directory, configuration, index, nonempty shards and header layout. Weight content and loading are separate checks. |
| `storage` | Filesystem and redacted source ID for model, KV and results paths separately. ext4 cannot prove SSD storage. Equal sources cannot establish equal contents. |
| `progress` | Actual probe stages and counts. Bounded events may coalesce. `latest` retains the last fact. |

Limit model reads to 8 MiB overall, 1 MiB per header and 512 shards. Read configuration, index and requested headers only. Never import model code or read all weights during inventory. Return `partial` at budget exhaustion and retain completed checks. Distinguish unsupported format, access denial and missing files.

`inventory.Loader` binds preparation evidence to directory, node, container, mount and version. Before loading, reread configuration and index and compare shard attributes. Open one shard at a time. Compare descriptor and path device, inode, size and modification time before and after reading. Linux also compares change time. Windows path and handle ctime can have different meanings. Recheck metadata at startup. A mismatch releases cached data and returns `not_started` before permit consumption.

`model.loader` in `gpu-inspect` verifies opening and rechecking within the same budget. The registered Ouro handler computes a full digest while reading into RAM during normal preparation and retains layout checks. Test that step separately in [CPU preparation mode](gpu-worker.md#short-tests-in-an-isolated-batch). Each new model needs its own format validation, version and executor.

## Independent CPU operator check

[cpu_check](../src/agent_bridge/scheduler/cpu_check.py) supports authorized isolated short tests. It registers no execution endpoint and keeps PyTorch out of ordinary inspection. First verify container, mount, capacity, framework version, Qwen3.5-9B configuration, index and all headers. A bound loader reads four BF16 embedding rows totaling 32 KiB. Recheck file identity before reusing in-process data.

PyTorch performs CPU embedding lookup and unweighted RMS normalization. A separate scalar implementation checks all 16,384 values. Success establishes readability and operator agreement for those rows and that version only. Verify full weights, architecture, GPU inference and vLLM compatibility independently. Distinguish virtual library mappings from resident memory when estimating headroom.

## Container memory admission

Read `resources.admission`. The maintenance path verifies full container identity, active memory controller, ancestors and Docker limit on one authenticated connection. Container `unlimited_visible` describes the visible hierarchy only. Verify the full host hierarchy, then recheck CPU quota, affinity, current system headroom and visible cgroups inside the container. Task text and agent reports cannot set budgets.

Current short tasks request at most one core and 4 GiB. Take the minimum of 8 GiB, half of available system RAM, and remaining hard-limit and throttling headroom at every level. Require at least twice the declared memory. Host evidence lasts at most five seconds with any finite constraint or 60 seconds with a fully unlimited hierarchy. Node selection still uses a five-second window. Stop on expiry, mismatched identity or insufficient evidence. Budgets establish eligibility only. `cpu_trial` and `ouro` indicate RAM and CPU checks without implying GPU availability, task approval or reservation.

## Checks and progress on legacy pairings

Windows pairings with registered observers can request `--checks` on a new text task or follow-up. Supply up to 32 comma-separated identifiers. Preserve the original conversation, identity, envelope, accounting and artifact channel. Each operation gets a single private local record of IDs and pairing digest. Queries reuse the original ID without repeating check names.

```powershell
# Check this chat's history first. Allocate a new ID only for an authorized new instruction.
python -I -B $bridge --target $node tasks --context $env:CODEX_THREAD_ID --project $project --task $task
python -I -B $bridge --target $node ask --project $project --task $task --operation-id $op --checks config,shard --text $objective
python -I -B $bridge --target $node wait --operation-id $op --timeout 3 --observe-progress
python -I -B $bridge --target $node wait --operation-id $op --timeout 3 --observe-progress --after-seq $previousSeq
```

- Read `status` and `task_result.state` first. Then check `check_result.state`, `check_result.incomplete` and `task_result.checks`. Compatibility mode marks `outcome_1_summary`, preserves the original summary and adds `check_summary`. Missing, repeated or malformed items yield `unclassified`. Agent reports remain unverified. Missing timestamps stay null.
- `--observe-progress` reads receiver markers once after the wait returns. Short waits can reveal `process_started`, `session_opened`, `process_finished` and `reply_recorded` with node times. Local broker state describes connectivity. For marker comparisons, `event_advanced` uses the caller's previous sequence for that operation. Missing heartbeat or item-count evidence stays empty. Failure preserves terminal state and a reason code. The extra query falls outside the wait timeout.
- The compatibility path leaves receiver capabilities unchanged. Native `--task-file` requests still require version negotiation. Legacy services without callbacks cannot push live progress.

## Connection failures

The fixed maintenance entry checks identity and executes within one SSH connection. `ssh_maxstartups` indicates pre-authentication concurrency limiting. On the original channel, an explicit early handshake closure, forwarding failure or concurrency rejection within two seconds without a response permits one read-only reconnect. For MaxStartups the original delay is 1.1–1.8 seconds. [Managed connections](usage.md#windows-maintenance-connections) coordinate handshakes and apply adaptive backoff before sending. Never retry identity failures or replay writes and launches. Reconcile unknown outcomes by original ID. Raw SSH debug output is discarded.

## Native protocol and rollout

Keep the `windows-worker-envelope/2` envelope and negotiate `structured-outcome/2` through `response_formats`. Request native checks only when advertised. Older or undeclared receivers stay on /1. Agent-provided checks carry `agent_reported` and `verified=false`. A validator determines readiness from workload requirements and freshness. Keep the format and ID of submitted operations.

The [paired receiver candidate](../src/agent_bridge/protocol/paired_receiver.py) combines the existing engine with a trusted marker reader. Legacy requests retain their handler. New requests reuse the runner, input checks, usage receipts and event types. Progress is queried separately to protect older state readers. Isolated tests use separate ledgers. Live rollout requires [per-direction checks](release.md#switch-one-direction-at-a-time) and a Windows adapter able to send the new contract.

The protocol supports separate progress events and callbacks. Distinguish heartbeat from business progress. Limit each operation to 64 progress events and at most one per second. Coalesce before assigning event sequences. Preserve the terminal event even at capacity. Legacy DSH receivers without callbacks can still yield `progress=unknown`. Check source support, isolated acceptance and live activation separately.

Use only currently authorized commands. Original-ID reconciliation and `gpu-completion` retain their semantics. Keep deployment and regression evidence private. Omit live device data and model directories from public reports.
