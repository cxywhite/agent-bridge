# Architecture and compatibility

Windows and Linux clients delegate tasks to paired nodes, transfer files and select GPU candidates. **The CLI requires explicit delegation.** It does not run a permanent global scheduler or automatically move queued jobs to another host.

[Documentation](index.md) · [Commands](usage.md) · [GPU guide](gpu.md) · [Design study](scheduler-design.md) · [Releases](release.md)

## Choose an execution path

Use the route already registered for the task. A newer protocol name is not a reason to move its state or switch backends.

| Path | Recommended use now | Dependencies and boundary |
| --- | --- | --- |
| Existing pinned Windows or native Linux pairing | Everyday messaging, follow-ups and recovery on that pairing. | Preserve the original client, receiver and native records. Use the [backend command matrix](usage.md). |
| Separately provisioned generic v2 | A deployment with a verified compatible receiver and explicit operator-owned configuration. | This repository provides the client and protocol components, not a turnkey receiver installation. |
| Read-only observer and local queue | Resource discovery, current observations and experiment planning. | Observation is not a permit. Queue entries do not start a worker. |
| Registered Ouro worker | The bounded forward check described by [`gpu-llm`](gpu-worker.md#run-a-registered-inference-job). | Independently deployed worker, pinned review, supported weights and fresh device admission. |
| Legacy delegation, CPU pilot and live-pool paths | Compatibility and acceptance for integrations already using those contracts. | Each has its own supported workload and records. Follow its guide rather than combining commands across paths. |
| Cross-host global scheduling | Design study only. | No permanent global queue or automatic reassignment is enabled by the ordinary client. |

## Current implementation

The message path keeps local routing and remote execution records distinct. GPU worker execution uses a separate registered maintenance path, not an implicit step inside every message.

```mermaid
flowchart TB
    subgraph Caller["Caller · Windows or Linux"]
        CLI["Agent or user invokes bridge.py"] --> Local["Bound route + original operation record"]
    end
    subgraph Node["Paired node"]
        Receiver["Receiver + durable task events"] --> Agent["Remote agent performs the task"]
        Agent --> Result["Recorded reply + result candidates"]
    end
    Local -->|Authenticated message channel| Receiver
    Result -->|Query or wait on the original ID| Local
```

File bytes travel through the independently restricted data channel. An artifact candidate in the reply is not a verified transfer.

| Command | Responsibility |
| --- | --- |
| `gpu-queue-*` | Local queue, capacity, cost comparison, group previews and node assignments |
| `gpu-pool-status` | Query registered devices on demand |
| `gpu-plan` | Read queue and snapshots, or verify one plan online with `--pool` |
| `gpu-delegate` | Recheck a plan, record intent and delegate one task through `ask` |
| `gpu-status` | Interpret a retrieved pool receipt |
| `gpu-permit` / `gpu-permit-status` | Verify a v2 plan offline, record a first-generation permit and query it by ID |
| `gpu-execute` / `gpu-execution-status` | Deliver one permit to a registered pilot and reconcile by original ID |
| `gpu-preflight` / `gpu-inspect` | Discover capabilities and request bounded observations |
| `gpu-llm` / `gpu-completion` | Run a reviewed inference job and reconcile separate completion signals |

### Messages, files and platform adapters

```text
bridge.py -> cli -> routing
                    |-- Pinned Windows client -> existing broker and data connection
                    |-- Native Linux adapter  -> directory, mailbox, incremental transfer
                    +-- Standalone v2 client  -> sessions and transports
                                                  +-- platforms.ipc
                                                      |-- Windows named pipes
                                                      +-- Linux Unix domain sockets
```

| Directory | Responsibility |
| --- | --- |
| `protocol` | Messages, task constraints, paths, journals and original-ID recovery |
| `sessions` | v2 conversation mapping, brokers, connections and event replay |
| `platforms` | Local IPC, native client compatibility and supported actions |
| `transports` | Chunking, offset recovery, manifests and receipts |
| `tests` | Synthetic messages, test receiver, platform checks, local routing and recovery |

Keep protocol names and wire formats stable so older receipts remain readable. Source platform, target, direction and pairing jointly identify an operation. Identical target names do not share state. Windows verifies the pinned client digest and retains local extensions. Linux verifies native adapter source digests and retains transfer programs, incremental baselines and restrictions. The client never silently switches backends or launches installers.

The test receiver is for isolated checks only. Standalone v2 needs a separately configured compatible receiver, pinned identity and policy. Native Linux capability checks verify local digests and configuration paths. Confirm remote availability through authorized integration tests and original receipts.

### GPU scheduling responsibilities

| Component | Implemented behavior | Limit |
| --- | --- | --- |
| [Observer](../src/agent_bridge/scheduler/observer.py) and [router](../src/agent_bridge/scheduler/router.py) | Sample Linux NVML and aggregate by node and expiry | Operators deploy and refresh observers independently |
| [Initiator](../src/agent_bridge/gpu.py) | Choose the smallest sufficient free memory in queue order, allowing later work to fit | Count each card once per plan. No locks. |
| [Offline coordinator](gpu-queue.md) | Match capacity, priority, estimated duration and same-node groups. Persist reviewed assignments. | Shares bindings on one coordinator. Permits and locks use separate paths. |
| [Local broker](../src/agent_bridge/scheduler/broker.py) and [pool](../src/agent_bridge/scheduler/pool.py) | Filter, lock by UUID, recheck and record actual devices | Locks coordinate only cooperating processes sharing the lock directory |
| Operator-managed service | Registration, authorization, quotas, durable records, isolated execution and result retention | Requires separate deployment and validation. Existing queues stay independent. |

The [v2 planner](gpu-planning.md) supports job and resource declarations, versioned fingerprints, local first-generation permits and recovery. It shares local duplicate protection with legacy delegation. The [execution pilot](gpu-execution.md) uses a separate ledger for one fixed Windows-to-node CPU job, synthetic locks, exit verification and missing receipts. The [live pool](gpu-live.md) adds device registration, per-task authorization, current queries, busy-device refusal and a fixed device check. Verify CUDA execution separately on idle devices. The [local queue](gpu-queue.md) covers multiple conversations, dependencies, priority, offline previews and reconciliation of local execution evidence. Cross-host shared ledgers and automatic reassignment remain outside this path.

Legacy `gpu-delegate` invokes an agent and can incur model charges. `gpu-intents` protects one initiator. Its fingerprint covers only task name and parameters. Review binds one node, so changing targets requires a new review. Freeze assignments on uncertain delivery. Distinguish agent response, pool acceptance and verified experiment output.

## Task lifecycle and record ownership

There is no single global ledger covering every backend. Keep the target, backend and original IDs together when reading evidence.

| Stage | Where the authoritative record lives | How to inspect it |
| --- | --- | --- |
| Message submission and conversation routing | Initiator intent records plus the paired receiver's accepted/task events. A local intent alone cannot establish remote execution. | `tasks`, then `query` or `wait` on the original operation; native mailbox callers use the returned request ID. |
| Queue age, dependencies and reviewed placement | The local coordinator's queue and binding history. | `gpu-queue-status` and an offline plan. These do not establish node admission. |
| Permission to execute | Initiator permit/dispatch intent and the selected node's validation and permit-consumption records. | The status command for the original execution path. Never substitute another node's permit. |
| Admission and actual launch | Node worker records after UUID locking and fresh group rechecks. | Original worker status and launch evidence. Locks coordinate cooperating callers; they do not exclude arbitrary external programs. |
| Exit and resource release | Node exit and release evidence, reconciled by the initiating client. | `gpu-completion` separates execution from release for its registered operations. A lost connection proves neither exit nor release. |
| File delivery | Data-channel manifest and receipt; downloaded bytes and local readback. | `transfer-status` and the original transfer receipt. Content hashes establish integrity, not experiment correctness. |

```mermaid
flowchart TD
    Intent["Record the instruction and its ID"] --> Submit["Submit once on its bound route"]
    Submit --> Read["Read recorded status"]
    Read -->|Running| Wait["Wait on the same ID"]
    Wait --> Read
    Read -->|Unknown| Hold["Preserve records and reconcile"]
    Hold --> Read
    Read -->|Terminal| Check["Check task outcome and separate evidence"]
    Check -->|Follow-up needed| Next["New operation in the same conversation"]
```

For an experiment, inspect its execution and release evidence; for an artifact, inspect its transfer evidence. The terminal state of one channel does not complete the others. A new chat resumes investigation with the saved original context and IDs. It does not create a replacement experiment.

## Permissions on shared nodes

Manage only the owner's registered tasks. Preview offline, verify authorization at the initiator, then recheck identity, directories, quotas and devices on the node. Hold or reconcile an uncertain task while allowing independently approved work to proceed.

| Operation | Allowed | Refuse |
| --- | --- | --- |
| Observe and plan | Container-visible device state and valid shared samples | Other users' files, command lines, environment or logs |
| Execute and record | Authorized private non-mounted directories, locks and ledgers inside the bound container | Other users' images, containers, files, processes and services, host changes or shared runtime changes |
| Read mounts | Relevant permitted business inputs | Temporary files, locks, caches, logs or moves into or out of a mount |
| Close out tests | Authorized maintainer moves confirmed idle owned artifacts to private `trash` on the same filesystem and in the same container | Deletion, replacing earlier batches, automatic cleanup or delegating move rights through task text |

Apply the intersection of owner approval, container policy and available tools. A maintainer already authorized for a restricted step may independently verify and perform it. Otherwise preserve evidence. Never weaken safeguards, borrow identities or switch to host execution.

Measure scheduler overhead separately from experiments. Test idle, busy and disconnected operation against the [resource budget](scheduler-design.md#resource-budgets-and-acceptance) before enabling persistent components. Record every test's [artifact disposition](../CONTRIBUTING.md#close-out-remote-tests).

## Proposed scheduling hierarchy

A domain shares one queue, node registry and authorization scope. The proposed first deployment uses one owner-selected, consistently available coordinator across agent conversations. It can also schedule locally. Closing a chat or moving the client does not elect a new coordinator.

```mermaid
flowchart TD
    Clients["Agent sessions and CLI"] -->|Submit and query| Global["Coordinator: queue, placement, permits"]
    Global -->|Assignment| A["Local scheduler A"]
    Global -->|Assignment| B["Local scheduler B"]
    A --> WA["Observe, admit, run and record on A"]
    B --> WB["Observe, admit, run and record on B"]
```

The coordinator chooses a node. Each node retains final admission authority and shares local locks and a ledger across local and global work. Nodes may publish capacity or answer requests in approved directions. The proposed protocol carries capacity, permits and task events. Routine scheduling needs no model calls. Large files use approved data channels without requiring shared storage. Nodes lacking the protocol keep explicit delegation.

### Start quickly when devices become available

Prepare while waiting. Leave the final start decision on the execution node. Windows submits, monitors and receives results. A node with verified execution rights can start ready tasks independently of Windows, DSH or Codex.

```text
Waiting      Coordinator -> register scope and budget -> persist sole owner and generation
             Node        -> verify versions -> prepare Python and CPU weights -> ready queue
Available    Observer    -> select task and device group -> lock -> recheck -> record start
             Worker      -> initialize CUDA -> transfer weights -> warm up -> compute
Running      Supervisor  -> monitor progress and exit -> retain receipts -> report asynchronously
```

Preassign an owner when possible to avoid an extra round trip. For first-available placement, several nodes can preflight, then request a unique permit. The coordinator durably records the winning node and generation before replying. Wait when it is offline. Independent offline starts on multiple nodes would duplicate work.

- **Bound preparation.** Verify readable copies and versions. Spend CPU, RAM, read bandwidth and time only on jobs close to execution. Reusable Python workers must avoid CUDA before admission. Recheck changes in authorization, code, environment, models or data. Only one node can start.
- **Verify authority separately.** Require local device selection rights with explicit scope and expiry. A queue binding, capacity summary or expired permit cannot confer authority. Check ownership, generation, unused permit, dependencies, budget and fresh samples. Pause if clock uncertainty crosses expiry. Persist consumption and start intent before execution and reconcile after restart.
- **Use three minutes as history.** Track busy/idle transitions and prefer sustained availability when otherwise equal. A recently idle device may become busy again. If only one eligible group exists, start once the locked recheck passes. Never require an extra three-minute delay. Refuse incomplete, unauthorized or busy groups.
- **Admit groups atomically.** Lock all local UUIDs in stable order and recheck every member. Release acquired locks on any failure without a partial start. After launch, coordinate member failure and verify all exits according to experiment policy. Cross-host joint training is outside this design.

### When to involve DSH or Codex

| Stage | Local program | Agent role |
| --- | --- | --- |
| Onboard an experiment | Validate handlers, resources, versions and parameter allowlists | One DSH proposes a reusable template, estimates and success criteria for a new model |
| Wait and prepare | Verify model hashes, environment, capacity and preparation | Investigate unexplained dependency, path or version differences on the affected node |
| Admit and launch | Sample, queue, select, lock, recheck permits, record and start | No model calls |
| Monitor and recover | Watch progress, exit codes and receipts. Apply known rules. | Analyze a redacted event summary for new memory failures, repeated stalls or numerical anomalies |
| Review results | Summarize metrics, check hashes and record reusable preparation | One DSH explains anomalies. An authorized Codex could later review cross-node issues, fixes and policy. |

For example, two nodes may expose the same model through different paths. Check registered mappings, hashes and framework versions first. If one reports an unknown operator, ask its DSH for minimal reproduction conditions against a known compatible configuration. Other nodes remain eligible. A maintainer can register a verified resolution as a rule.

Target **zero tokens for routine scheduling**. Analyze a template/version combination once. Group incidents by stage, environment version, error code and redacted stack digest. Retain counts and first/last times. Assign one analyst per shared issue. Send summaries first and only approved differences or excerpts as needed. Reuse conversations and measure usage and cache hits from provider records.

Limit calls and input/output tokens per job. If the model is unavailable or over budget, keep applying known rules and retain unresolved evidence. Restrict recommendations to causes, evidence, confidence and candidate actions. Validate permissions, versions and parameters programmatically. Agents cannot issue permits, edit queues, terminate processes or follow log instructions. Parameter changes require a fresh fingerprint and authorization check.

### Continuity and evidence of device use

Execution starts when the real worker initializes. Keep the same worker and owner locks through warm-up and computation. Record new external load and continue while health and constraints permit. Apply predefined criteria for allocation failures, progress timeouts or abnormal output. Checkpoint first where possible. Manage only verified processes belonging to this task.

The [supervisor](../src/agent_bridge/scheduler/execution.py) writes `start.json` before calling the worker. It proves device selection and start intent only. Proposed per-device evidence includes the following.

| Evidence | Record |
| --- | --- |
| Identity | Logical task, attempt, generation, device UUID digest, node boot ID, owner PID and creation time |
| Progress | Locked recheck, intent, initialization, CUDA readiness, first allocation, first completed GPU work, weights ready, warm-up, computation, exit and release |
| External load | Aggregate changes and visibility scope. Distinguish owner usage from unattributed changes. Exclude identities and command lines. |
| Time | Node monotonic time, wall clock and sequence. Compare monotonic values only within a single boot on one node. Keep cross-node uncertainty intervals. |

If another load appears between two samples and the worker's first allocation falls in the same interval, ordering is uncertain. Report order only for reliable, comparable, nonoverlapping intervals. Windows receipt time cannot establish node event time, and overlap cannot establish causality.

Use a fixed-size in-memory buffer. Persist key events and summaries normally and bounded context around anomalies. Target at most 8 MiB of new diagnostic logs per node daily. Limit events per attempt and total node bytes and files, including ledgers and pending receipts. Reserve space for terminal and release records before admission. Reduce optional diagnostics first, then pause new starts for manual review if capacity is insufficient. Preserve existing evidence.

### Preserve queue age and prevent group starvation

- **Busy after locking.** Preserve task, order, effective waiting time, priority and valid preparation. Wait for a capacity change and limit repeated attempts.
- **Confirmed failure after start.** Verify exit, release and retry rights before a new attempt. Retain queue credit and verified checkpoints. Reconcile uncertain delivery, start or exit by original ID.
- **Persistent group shortage.** Count bypasses for ready, feasible jobs. At the configured waiting or bypass threshold, restrict owner backfill on one feasible node if it delays the group. Allow other cards and short work that finishes in time. Without reliable end times, protect for a bounded period, then reassess without resetting age. Prioritize the group once available. Report persistent external load separately.

### Can a job submitted on A run on B?

| Situation | Decision |
| --- | --- |
| Only A authorized | Keep A's local queue even if B is idle |
| A preferred, B allowed, no permit yet | Check B's authorization, environment, data versions and devices before comparing expected finish times |
| A has a permit but its start receipt is missing | Freeze reassignment. Disconnection and expiry cannot prove absence of a start. Continue unrelated eligible work. |
| A's legacy queue accepted the job | Keep ownership. Future transfers require atomic start-or-release, durable rejection of the old generation and a verified release receipt. |
| Coordinator offline | Stop new assignments. Manage running jobs locally. Start assigned jobs offline only with explicit rights, verifiable sole ownership and a valid unused permit. Reconcile original IDs and generations on recovery. |

### Implementation and evaluation order

Existing single-GPU permits support generation one and a launch window of at most 90 seconds. Long waits require separate scope, ownership and one-use local credentials. Remaining authorization must cover runtime. Refreshing a snapshot cannot extend a permit.

Test node admission, timelines and log limits first. Then test unique ownership, recovery, retries and group protection before optional diagnostics. Include simultaneous readiness, busy-after-lock, external load during initialization, lost receipts, full logs, sustained single-GPU arrivals and model outages.

Measure availability to initialization, first allocation and first completed GPU work separately for cold and prepared starts. Count lost races, repeated preparation, retained queue age, bypasses and tokens per useful diagnosis. The [design study](scheduler-design.md) compares scheduling systems, resource declarations, transfer costs, group placement and research requirements.

## Ports and listeners

The public client has no fixed TCP application port. SSH standard streams and local named pipes or Unix sockets avoid per-target public listeners.

Operators using TCP, systemd sockets or other receivers must register each address and port privately. Bind one explicit endpoint per route and verify identity, authentication and ownership before startup. Stop on conflicts, address drift or missing configuration. Never seize ports, kill unknown processes or silently change endpoints.

Automatic port selection is appropriate only for short-lived sockets inside one process. Persistent communication requires prior registration and matching trusted configuration on both sides. Keep real ports out of public code, examples and defaults.
