# Linux workers and Ouro inference

Windows operators can check Linux process isolation and model headers without allocating GPU memory, registering a job or changing a deployment. A trusted Linux host sets up the Ouro handler separately. `gpu-execute --pool` continues to accept only its existing registered tasks.

## Run a registered inference job

`gpu-llm` runs one forward pass of Ouro-1.4B. Choose a fixed reference check or predict the next token from reviewed input IDs. The worker uses one or two GPUs on one node with a 45-second budget. It provides no persistent inference service, cross-host sharding or arbitrary script execution.

**Before submitting**, confirm the job, eligible nodes and authorization. Take the preferred node, batch, review digest and operation ID from the same operator review. Run this PowerShell command at the repository root or use the absolute path to `bridge.py`.

```powershell
python -I -B bridge.py --target $preferred gpu-llm --batch $batch --review-sha256 $review --operation-id $operation
```

After a disconnect or uncertain outcome, append `--status` to the same command. Keep the preferred target and all original arguments. The client reads the local intent to find the actual execution node. Even repeating the original command with a recorded intent only queries that operation. If only a queue record exists, `--status` returns `queued` or `review_expired` and the accumulated wait offline. A missing record is an error. Status checks never launch an experiment.

| Receipt | What to do |
| --- | --- |
| `waiting_for_gpu` | No permit or dispatch. In `observed`, an empty array means no candidates. A `null` entry with `expired_targets` means the sample expired. There is no background polling. Recheck under the same ID while authorization is valid. |
| `waiting_for_capacity` | No node passed the CPU, memory and freshness checks. Inspect `admission` and `expired_targets`. No permit was issued. |
| `completed` with `acknowledged=true` | Check the actual `target`, `cards`, per-device exit codes and result digest. Decode `next_token_id` with the matching model tokenizer for prediction jobs. |
| `not_started`, `failed` or `reconcile` | Preserve the original ID, reason and evidence. Reconcile by that ID. Never resubmit with a different ID. |

### Register a job

Operators first complete `stage` and `tests` on each target in an [isolated batch](#short-tests-in-an-isolated-batch). Add `jobs` to the existing `batch`, `pin`, `nodes`, `profile` and `until` fields in the private review. Key each declaration by a new operation UUID and verify the canonical digest of the entire review. One declaration might look like this.

```json
{"task":"ouro-next-token","model":"Ouro-1.4B","targets":["east","west"],"cards":1,"input_ids":[0,42,314,152]}
```

List the preferred target first. Every entry in `targets` must be authorized to run this model. A separate top-level `observers` map can bind each read-only target to the operator's verified endpoint and container digest, `attempts.checksum((cfg, cid))`. The two sets are disjoint and allow at most four nodes in total. Observers never receive execution permits or contribute devices to another node's group.

After local binding checks, each execution node independently verifies the batch and samples its devices. The decision waits up to 9 seconds. Once an eligible group appears, the coordinator allows up to 150 ms more to compare near-simultaneous replies. Samples older than 5 seconds are ineligible. An ordinary connection timeout excludes only that node. Check `decision.unavailable`, `decision.observers` and `decision.estimates_ms`. Both `deadline` and `pending` indicate missing results at decision time. Neither proves the devices were busy. Late observation replies cannot trigger another launch.

The client preserves `queued_at_ns` for the same ID before dispatch. Subsequent `waited_ms` values include all discovery and verification time since the first queue entry. The node reads the weights, resamples, locks the whole group and checks it again before executing. Each node can run at most once per batch for each card count. Keep the intent, evidence and result.

### Bounded waits and early preparation

**Wait before dispatch.** Append `--wait-seconds 90` to the original `gpu-llm` command. The default is 0 and the maximum is 180 seconds. The caller rechecks only after an explicit waiting response with no permit and no submission for that ID. Intervals are 5, 10, 20, 40 and 60 seconds, for at most six checks including the first. The caller returns early if the next interval exceeds the budget. Checks and runs already underway have their own deadlines.

Each check rereads the review, authorization expiry and local intent. A query, exception, prior submission, failed execution or `not_started` receipt ends the loop. `admission_checks` counts checks in this invocation. This option is incompatible with `--status` and starts no background service.

**Prepare while waiting on a node.** Include `"queue_seconds":5` in the reviewed job to opt in. Valid values are whole seconds from 1 to 15. Without this field the client waits for a free group before dispatching. With it, a node with sufficient host memory and enough suitable devices can qualify even while the devices are busy. The coordinator binds one node and issues a single-use permit.

The node verifies weights in host memory without allocating GPU memory. It checks for a free group roughly every half second within the remaining wait, then samples a candidate group again after 250 ms. Preparation, waiting and execution share a 45-second budget. If time runs out, `not_started` consumes this dispatch in the batch. No automatic retry follows.

**Check reuse and ranking.** `gpu-trial --mode prepare` loads once, rechecks and reuses the data once in the same process, then releases it. Subsequent commands cannot use that memory. Ranking uses measured preparation times from the last 5 minutes only when every candidate has qualifying records for the same batch, weights, directory category and framework version. Changing the preferred order requires a saving of at least 100 ms and 10%. Keep the declared order if any record is missing.

### Interpret preparation and startup timings

If a connection is refused during CPU-only `prepare`, reconcile with `status` on the original batch first. Never resubmit if a preparation intent or result exists on the node. Only when the local intent is over 105 seconds old and a complete inventory shows just the batch and test records, with no remote preparation intent, may the operator append `--confirm-unstarted-prepare <inventory-digest>` to the original command. The client checks the inventory again under the same ID. The node must exclusively create a remote intent before loading. This option cannot rerun GPU experiments.

The receipt's `timings` are local to the node. The reader fills the buffer in place in 4 MiB chunks. At most one chunk is hashed in order with SHA-256 while the next is read. The hashing thread must exit before the worker can fork.

| Fields | Interpretation |
| --- | --- |
| `prepare_ms`, `cpu_ms` | Handler preparation wall time and process CPU time. Both exclude device waiting and inference. |
| `driver_ms`, `inventory_ms`, `header_ms`, `allocation_ms` | Driver checks, directory checks, header and identity checks, then host memory allocation. |
| `pipeline_ms`, `read_ms`, `hash_ms` | Total body read and verification time, read time and hashing wall time. Reads and hashing overlap. Do not add them to estimate elapsed time. |
| `hash_wait_ms`, `hash_cpu_ms` | Main thread time waiting for verification and CPU time consumed by the hashing thread. |
| `thread_rechecks`, `thread_settle_ms` | Additional single-thread checks after the thread exits and the time spent on them. After up to 40 waits of 5 ms each, extra threads still present prevent launch. |
| `storage_read_bytes`, `body_bytes` | Linux process I/O counter delta and weight payload length. A missing counter is `null`. These values cannot identify the storage medium. |
| `reuse_ms`, `device_wait_ms` | Revalidation and reuse in the CPU trial, and device waiting and sampling in inference, respectively. |

Newer Ouro receipts report `startup_ms` as cumulative time from the node's start record, using process and device events from the first logical GPU. **Subtract adjacent timestamps to measure each stage.** Keep older receipts intact and mark absent timings as unmeasured. For two GPUs, inspect each device's `steps_ms` in the `proofs` returned by `status`.

| Interval | What it covers |
| --- | --- |
| Start record to `import_start` | Commit the permit, fork the worker, prepare the process and recheck inputs. |
| `import_start` to `torch_loaded` | Import PyTorch and its functional API. |
| `torch_loaded` to `driver_verified` | Verify the framework version and initialization state, initialize the driver and check device UUIDs. |
| `driver_verified` to `cuda_ready` | Configure PyTorch and check device capabilities, free memory and allocator limits. |
| `cuda_ready` to `weights_ready` | Copy weights. `allocated` marks completion of the first group copy. Per-device synchronization can include waiting for the other GPU. |
| `weights_ready` to `block_entered` | Prepare and submit positional encoding, mask and embedding work. |
| `block_entered` to `first_work` | Complete the first layer and synchronize, including any outstanding asynchronous work. |

`worker_rss_kib` measures peak Linux worker RSS, which can include shared host pages. `torch_peak_bytes` lists the per-device PyTorch allocation peaks sorted by size. Driver and third-party memory can fall outside that accounting. First computation includes kernel execution and synchronization. It cannot isolate JIT compilation. Keep the CUDA disk cache disabled in the absence of separate compilation evidence.

The copier groups contiguous BF16 tensors for the same device with relative offsets aligned to 256 bytes. Each group is at most 128 MiB. Larger individual tensors travel separately. The worker copies each group directly from the verified host buffer and reconstructs the tensors as views, avoiding a second full copy on the host. Check the actual layout, elapsed time and peak GPU memory to measure the benefit of fewer copy calls.

### Interpret the prediction

`ouro-next-token` accepts 1 to 32 reviewed integer IDs from 0 through 49151. It selects the highest-scoring token at the final position. `result_sha256` binds the task and the output token. For the fixed example input, the worker also checks an independent digest of the complete final logits and returns `reference_verified=true` on success. Other inputs lack an accuracy reference and return `false`.

For `ouro-forward-check`, omit `input_ids` to get the logits digest for the fixed input. Both jobs reject extra paths, code and command fields. The review digest verifies content. Authorization is separate.

## Reconcile delivery

Use the Windows entry point with a registered `gpu-llm` or `gpu-trial` operation. Keep the preferred node, original batch, review digest and operation ID. The local intent identifies the actual execution node. By default `gpu-completion` reads local state. Add `--observe` to inspect only that node's batch directory. The command cannot launch, revoke or acknowledge a job and needs no new execution permit. Output from a legacy standalone script without a corresponding Bridge ledger is insufficient for verification.

```powershell
$original = @('--batch', $batch, '--review-sha256', $review, '--operation-id', $operation)
python -I -B bridge.py --target $preferred gpu-completion @original
python -I -B bridge.py --target $preferred gpu-completion @original --observe
```

| Field | How to interpret it |
| --- | --- |
| `execution` | Checks acknowledgement of the original permit. If there is no verifiable receipt, expect `unknown` and query or reconcile the original operation. |
| `resource_release` | Requires a receipt matching the original permit with an explicit `released=true`. |
| `artifacts` | Covers only the selected transfer manifest. Counts expected, received, verified, missing and conflicting files separately. Counts are `null` without a manifest. |
| `inventory` | Covers the entire remote batch. Only a successful current read returns `complete` and totals. A timeout yields `unavailable`. A prior verification time comes from a locally saved status receipt for the same batch with `verified_at`, or `null` if absent. This command does not cache results. |
| `next_action` | Address only the gap. `check_original_inventory` repeats the inventory, `check_original_transfer` queries the transfer, and `resume_original_download` resumes with the original arguments. Preserve conflicting originals for inspection. |

For example, if the SSH handshake times out after 53 files have been verified, the summary can still show `execution.state=completed`, `resource_release.state=verified` and `artifacts.verified=53` alongside `inventory.state=unavailable`, `inventory.stage=ssh_banner` and `inventory.code=timeout`. Share only necessary stages, error codes and redacted counts.

### Retrieve and resume a transfer

Use only a verified v2 transfer that already exists on the execution node. Check `transfer-status --transfer-id` on that node first. Verify that the manifest belongs to this job, that the source is trusted and that the destination is authorized. Reuse `$original` from above. For the first download choose a new directory under an allowlisted path with an existing parent. The caller explicitly associates the transfer with the operation. File digests alone cannot establish that relationship.

```powershell
python -I -B bridge.py --target $preferred gpu-receive @original --transfer-id $transfer --manifest-sha256 $manifest --destination $destination
python -I -B bridge.py --target $preferred gpu-completion @original --transfer-id $transfer --observe
```

After a disconnect, check the original transfer before calling `gpu-receive` with identical arguments. The receiver verifies chunks in memory, checks the full file, writes it exclusively and reads it back. An interrupted file restarts at byte zero. Verified files are skipped and conflicts preserve the original. For a new version, review a new manifest, transfer ID and directory.

A batch inventory allows 4,096 files, 1 MiB per file and 8 MiB total. Exceeding a limit yields `partial/inventory_limit`. Follow `use_bounded_transfer` by splitting approved files into separate manifests and checking each transfer ID. Each transfer allows at most 1,000 files, a 512 KiB manifest, 16 MiB per file and 64 MiB total, subject to the original pairing limits. Verifying a subset leaves the full inventory outstanding.

## Inspect a node

Check the local pairing and task history before contacting an authorized target. Here `east` is a placeholder. Verify the directory mapping before choosing `models` or `loop_transformer_model`. Other directories and arbitrary paths are rejected.

```powershell
python -I -B bridge.py --target east gpu-worker-check
python -I -B bridge.py --target east gpu-ouro-header --collection models
```

Both checks reuse the [maintenance entry point](../src/agent_bridge/scheduler/dispatch.py) to verify the container digest, non-mounted execution directory, release manifest and files. A fixed command runs once inside the container. Requests carry no scripts or model code. A missing reply never triggers automatic resubmission.

| Check | Procedure | Scope of evidence |
| --- | --- | --- |
| [gpu-worker-check](../src/agent_bridge/scheduler/worker_check.py) | Start three CPU children in sequence. Each inherits two anonymous memory file locks. After closing its original descriptors, the parent checks the locks through separate descriptors, waits for that PID to exit and reacquires both locks. | Expected exit codes are 0, 17 and −14. The last child receives SIGALRM from its timer. This verifies Linux process behavior only. No business worker runs. |
| [gpu-ouro-header](../src/agent_bridge/scheduler/ouro_check.py) | Read the 8-byte prefix and up to 128 KiB of header from the read-only data mount. Check BF16, the full digest of names and shapes, offsets, file size and target identity. | `layout_verified=true` confirms the tensor layout. Preparation still has to verify the payload. The check returns `weights_verified=false`. |

Each CPU child gets one core, 1 CPU second, a 128 MiB address space and a 3-second alarm. Tests use only anonymous pipes and in-memory locks. Results report total child CPU time, the highest individual child RSS, elapsed time for all three cases and free space on the execution filesystem. They exclude the full cost of SSH and a resident scheduler.

## Integrate a trusted host

See the [runtime interface](gpu-runtime.md) and the [two-node isolated example](../tests/test_domain.py). The handler runs a single-process, layer-partitioned forward pass on one or two GPUs on the same node. There is no automatic remote registration.

1. Supply `ouro.Pins` with the absolute read-only weight path, exact size, full weight SHA-256, independently reviewed output SHA-256, driver file SHA-256 and exact PyTorch version. The output digest covers only the raw bytes of the 49,152 contiguous FP32 scores at the last position. Establish the reference on matching hardware and software. Each loop's gate values also undergo a finiteness check.
2. Bind the logical job to `ouro.TASK`, `ouro.versions(pins)`, `ouro.BUDGET`, `seed=0` and a reviewed `Registration`. The default fixed-forward budget allows one core, 4,096 MiB of host memory and 45 seconds, and requires at least 8,192 MiB of free memory on each GPU. Host memory is an admission budget. The child limits the PyTorch allocator to 5,120 MiB per device. Driver and other allocations can fall outside that cap.
3. Provide `authorize(job)`, `permitted(job)` and `headroom(requires)`. Check the exact task, environment, device scope, deadline and versions. The device callback must return a `frozenset` of permitted registered UUIDs each time. This handler requires authorization, a complete device set and a persistent evidence directory before preparing the model. Older handlers retain their own checks.
4. Register `ouro.handler(job, policy, pins, authorize, permitted, headroom)` on the appropriate `LocalNode`. Give each node a private evidence directory, persistent Gate, trusted live sampling, a shared device lock directory and reliable clock bounds. Accept only a verified permit for the current operation. Earlier trial registrations do not migrate automatically.

## Startup and exit

1. While waiting for devices, the [Ouro handler](../src/agent_bridge/scheduler/ouro.py) checks the driver and safetensors names, shapes and contiguous offsets. It reads one host copy in chunks and computes the full digest. A file change or digest mismatch stops preparation. The handler uses only tensor data. The host controls cache TTL, concurrent preparations, read bandwidth and memory headroom.
2. The [node runtime](../src/agent_bridge/scheduler/runtime.py) selects authorized devices, locks the whole group and rechecks it. If it cannot obtain all locks, it releases those acquired. The next authorized attempt can reuse queue age and still-valid preparation.
3. The [Linux process adapter](../src/agent_bridge/scheduler/linux_worker.py) requires an isolated, dedicated, single-threaded Python host with CUDA uninitialized. Avoid unrelated inherited descriptors. The child inherits the device locks and pins the visible UUIDs, CPU affinity and alarm before importing PyTorch. It verifies actual CUDA device UUIDs and order, available memory and BF16 support.
4. One GPU runs all 24 layers for 4 loops. Two GPUs each run 12 layers per loop. Activations pass through host memory between halves and into each subsequent loop, for 7 transfers. Each device records first useful work only after completing and synchronizing its first block. This checks partition correctness. A throughput benefit requires separate measurements.
5. The parent waits only for its own child PID. A zero exit also requires a bounded receipt, per-device milestones and the correct result digest for the task. Fixed inputs require a reference match. Keep the original attempt pending reconciliation if exit evidence is missing or results disagree. A confirmed nonzero exit counts as failure. The exit receipt follows device lock release and successful terminal evidence writes. A supervisor crash can leave only a start record.

The caller waits synchronously for the group to finish. Locks remain held throughout execution and coordinate only programs that share the lock directory. Later activity by another user alone does not stop the job.

## Short tests in an isolated batch

Only authorized Windows maintainers should use [gpu-trial](../src/agent_bridge/scheduler/field.py). Specify a bound target, `--batch` and `--mode` each time. A batch name contains an eight-digit date, a hyphen and 1 to 16 lowercase letters or digits. Each container has a separate private test directory assigned to that batch. The directory layout and local review location are fixed by the maintenance implementation; the CLI does not accept arbitrary replacement paths. Resolve them from the operator's private deployment record. Check both ends' task records, space, authorization and current branch first. The client verifies the container, deployment manifest, non-mounted directory and file identities.

| Mode | Purpose |
| --- | --- |
| `plan` | Compile the fixed module list and synthetic tests offline. Return file count, bytes and package digest without installing dependencies. |
| `probe` | Inspect directory existence, interpreter, driver digest, host memory, candidate indices and remote clock interval read-only. This sample cannot authorize a launch. |
| `stage` | Check the package digest with `--approve-sha256`. Write only allowlisted code and a manifest into a new directory and read back the whole package. Existing directories remain untouched. |
| `tests` | Run the fixed isolated Linux suite once on one core. External processes, network and CUDA are disabled. Models and devices are synthetic. |
| `knowledge` | Call the installed shared reader according to the private review and verify source and full revision. Use only where installation and reads were approved for that target. Task-specific knowledge inputs still use the target's existing channel. |
| `cpu` | Compute a fixed checksum in a real Linux child using simulated devices, real file locks and the execution ledger. Device milestones are synthetic. |
| `prepare` | Prepare the registered Ouro weights in host memory only. Use one core, a 4 GiB address space and 45 seconds without CUDA, networking or subprocesses. Read the full weights once and verify content, tensor layout and pre-launch rechecks. Each node requires a separate operation ID and `prepare-review.json` digest. For an unknown result inspect `prepare` in the original batch's `status`. Never rerun it blindly. |
| `ouro` | Run one fixed forward pass on one eligible node with `--cards` set to 1 or 2. A missing group prevents permit issuance. |
| `status` | Use the original batch and package digest to check the manifest, file totals, permit consumption, exit code and per-device timelines read-only. Stop at the 4,096-file or 8 MiB limit. Missing terminal evidence requires reconciliation. |
| `reconcile` | Query the original Gate on the actual execution target with the original operation ID and review digest. Record a missing local acknowledgement only after verifying the terminal result. No experiment starts. |

All modes except `plan` and `probe` need the package digest. Operators pin the batch, package digest, deadline, per-target driver and model directory category, framework version, full weight and reference output digests, and permitted shared programs and entry revisions in the private review record assigned to the batch. Knowledge reads, dispatch and reconciliation require `--review-sha256`, the digest of the canonical object from `attempts.checksum`. Authorization comes from the explicit request and operator identity. Keep reviews, real receipts and site evidence private.

### Dispatch and recovery

Specify the preferred `--target` and optionally one `--also-target`. Use a new UUID as `--operation-id` for each new logical task. After both nodes pass tests on the same version, the operator client checks them concurrently. It compares preparation estimates for eligible groups that have replied and falls back to declared order when data is incomplete. No candidate yields a waiting state and ends the command. There is no background polling.

After persisting a permit, dispatch only once. On uncertainty inspect the original batch first, then reconcile the original ID on the execution node. Never change targets, resubmit with a new ID or infer failure from a timeout alone.

Only independent synthetic checks explicitly registered in `cpu_checks` have per-node accounting. Real jobs still share cross-node deduplication. For an older synthetic check blocked before issuance by identical parameters, `--recover-unissued-cpu` requires the original ID, endpoint and review scope. The old permit must belong to a completed and released synthetic check on another node. This operation must have no issuance record and the target batch must have no execution evidence. Stop if any evidence is incomplete.

### Clocks and evidence

The [node program](../src/agent_bridge/scheduler/trial_node.py) bounds the coordinator clock minus the node clock using the current request round trip and adds a 200 ms margin. This assumes short-term clock stability and cannot correct clock jumps between hosts. The node checks local clock changes, both permit bounds and remaining time.

After preparation the node takes two samples, uses the regular pool's single concurrency slot and existing device locks, then locks and rechecks every UUID within the batch. CPU preparation reduces the 45-second child budget. Blocking reads, communication and closeout can extend the overall maintenance command.

`prepared_ms` includes node preparation and preliminary checks. The progress timeline starts at the launch intent recorded after the group recheck and covers initialization, first allocation, weights ready, first useful computation, exit and batch lock release. This timeline alone cannot establish when an external process started. The short trial keeps no weight cache across requests and never takes over the regular queue. See the [runtime guide](gpu-runtime.md) for queue age, backoff and repeated scheduling.

## Verification scope

Run `python -I -B tests/run.py` on Windows. The suite exercises [child receipts](../tests/test_linux_worker.py), [synthetic tensors and partitioned computation](../tests/test_ouro.py), [maintenance receipts](../tests/test_worker_check.py) and [header checks](../tests/test_ouro_check.py) without connecting to nodes or running CUDA.

Production acceptance still requires real workers, cross-device consistency, process and device resource limits, disconnect recovery and long-term overhead measurements. The custom Ouro handler cannot establish native vLLM or SGLang behavior, KV cache placement or SSD performance.
