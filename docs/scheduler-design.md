# Lightweight scheduling for shared research machines

[Architecture](architecture.md) · [Current GPU commands](gpu.md) · [Contributing](../CONTRIBUTING.md)

> **Scope of this study.** This document preserves the research and proposals from `feature/lightweight-scheduler` at [`03dbdea`](https://github.com/cxywhite/agent-bridge/tree/03dbdeae042e5c771ac6cffff5cd754c9ccf6a91). Node names, capacities, models, durations and savings are illustrative. The YAML sketches proposed interfaces. The [GPU guide](gpu.md) describes the JSON that the CLI accepts. At the time of the study, a global queue, automatic reassignment, predictive scheduling and multi-GPU group launches were proposals. See the [current implementation](architecture.md#current-implementation) and [bounded inference jobs](gpu-worker.md#run-a-registered-inference-job) for subsequent work.

**HTCondor offers the closest architectural fit.** Its approach to running batches on spare capacity across shared machines matches this project's needs. Slurm, Dask, Kubernetes and Ray offer complementary techniques for queueing, moving work, separating policies and matching groups of GPUs.

## 1. Operating conditions

Agent Bridge aims to help an individual or a small team schedule research jobs on heterogeneous shared machines with little administrative overhead.

| Concern | Requirement |
| --- | --- |
| Ownership | Manage only the owner's tasks on multi-user servers. |
| Deployment | Work with ordinary user privileges and no host administrator dependency. |
| Platforms | Support different Docker containers, Linux nodes and Windows clients. |
| Changing capacity | Expect other users to start or finish GPU jobs at any time. |
| Workloads | Run experiments, inference, parameter searches and benchmarks. |
| Data | Account for local disks, shared NAS and node-specific datasets. |
| Submission | Let a user submit through an agent on any participating node. |
| Unattended work | Allow approved jobs to outlive an agent session. |
| Token use | Spend no model tokens on routine scheduling. |
| Footprint | Reuse existing environments and communication channels. |
| Reproducibility | Trace environment, data versions and measurement conditions. |

### Design assumptions for shared nodes

One offline plan should explain why a job is waiting, whether it has been sent and which ID to check next. Sessions watching the same node should share observations. If one node is busy, disconnected or lacks write access, pause only the dependent operations that cannot safely continue.

[Permissions on shared nodes](architecture.md#permissions-on-shared-nodes) apply during installation, testing and ordinary use. Free memory alone confers no right to use a device. Elevated container privileges grant no control over the host, mounts or other users' resources. Jobs cannot demand dependency installation, image changes, broader directory permissions or termination of external processes to satisfy scheduling requirements. Account for new storage after every development cycle, identify temporary outputs eligible for archiving and preserve recovery evidence.

## 2. Lessons from existing schedulers

The fit ratings express design judgment for this setting. They do not rank product performance.

| System | Relevant mechanism | Fit | Application |
| --- | --- | --- | --- |
| HTCondor | Resource advertisements, mutual matching, opportunistic computing | ★★★★★ | Overall architecture |
| Slurm | Job queues, backfill, priority | ★★★★★ | Queue policies |
| Dask | Work stealing with communication costs | ★★★★★ | Cross-node handoff |
| Kubernetes | Scheduling framework, plugins and filters | ★★★★☆ | Software structure |
| Ray | Placement groups and resource bundles | ★★★★☆ | Multi-GPU jobs |

### HTCondor and two-sided matching

[HTCondor's ClassAds](https://htcondor.readthedocs.io/en/latest/overview/htcondors-power.html) let machines advertise what they can provide and jobs declare requirements and preferences. A match must satisfy both sides.

#### Example node advertisement

```yaml
node:
  id: node-a

resources:
  gpu:
    model: A800
    total: 8
    available: 3
    memory_gib: 80

  cpu:
    available_cores: 32

  memory:
    available_gib: 256

environments:
  - pytorch-2.6
  - vllm-0.8

datasets:
  - dataset-v1

models:
  - model-v1

capabilities:
  - inference
  - benchmark
  - training
```

#### Example job declaration

```yaml
task:
  id: experiment-001

requirements:
  gpu_count: 2
  gpu_memory_gib: 60
  environment: vllm-0.8
  dataset: dataset-v1

preferences:
  preferred_nodes:
    - node-a
  prefer_local_data: true

scheduling:
  priority: normal
  allow_redistribution: true
```

**Filter on hard requirements first. Rank the remaining nodes by preference.** A node may also restrict the task types it accepts or reject a request above its local budget.

| Attribute | Constraint | Reason |
| --- | --- | --- |
| GPU count | Required | The full group must be available. |
| GPU memory | Required | Each device must have enough memory. |
| Software environment | Required | The requested environment must be present. |
| Data permissions | Required | The job needs authorized access. |
| GPU model | Configurable | A controlled comparison may require the exact model. |
| Prefer node A | Preference | Other authorized nodes remain eligible. |
| Local data | Preference | Reduce transfers. |
| Short expected completion time | Preference | Finish more work sooner. |

### Slurm and backfill

[Slurm backfill](https://slurm.schedmd.com/sched_config.html) can help when the head of the queue needs more GPUs than are currently available. Consider eight GPUs with three idle and the following queue.

| Job | GPUs | Expected runtime | Priority |
| --- | ---: | ---: | --- |
| T1 | 4 | 120 min | High |
| T2 | 1 | 10 min | Normal |
| T3 | 1 | 15 min | Normal |
| T4 | 1 | 20 min | Normal |

With strict FIFO, T1 blocks the queue while waiting for a fourth GPU.

```text
GPU 0   Idle     GPU 4   Busy
GPU 1   Idle     GPU 5   Busy
GPU 2   Idle     GPU 6   Busy
GPU 3   Busy     GPU 7   Busy

T1 needs four GPUs at once.
```

If GPU 3 is expected to become free in 30 minutes, T2, T3 and T4 could run first. Each column before T1 covers five minutes.

```text
Minute   0     5     10    15    20    25    30
GPU 0    | T2  | T2  |     |     |     |     | T1 ...
GPU 1    | T3  | T3  | T3  |     |     |     | T1 ...
GPU 2    | T4  | T4  | T4  | T4  |     |     | T1 ...
GPU 3    | Busy| Busy| Busy| Busy| Busy| Busy| T1 ...
```

The three shorter jobs use **45 GPU-minutes** that would otherwise be idle.

#### Adaptation to shared machines

Unlike a cluster administrator, an ordinary user cannot predict when other users will release GPUs or keep them free. Two policies address different levels of uncertainty.

| Policy | When to use it |
| --- | --- |
| Conservative backfill | Use known end times for the owner's jobs to avoid delaying higher-priority work. |
| Opportunistic backfill | Admit suitable short jobs when external release times are uncertain. |

Give waiting time increasing weight so large groups cannot be bypassed indefinitely by our own jobs. A reservation affects only the scheduler's own decisions. Never launch placeholder CUDA processes to hold devices. An early external release can make opportunistic backfill delay T1. Record that delay separately during evaluation.

### Dask and the cost of moving work

[Dask work stealing](https://distributed.dask.org/en/stable/work-stealing.html) accounts for compute time, communication and backlog on the original worker. Two examples show why an idle node can still be the slower choice.

| Cost in minutes | Case 1, A | Case 1, B | Case 2, A | Case 2, B |
| --- | ---: | ---: | ---: | ---: |
| Queue | 30 | 0 | 5 | 0 |
| Prepare data | 0 | 1 | 0 | 30 |
| Prepare environment | 0 | 1 | 0 | 5 |
| Execute | 10 | 10 | 10 | 8 |
| **Total** | **40** | **12** | **15** | **43** |

In case 1, moving to B saves an estimated 28 minutes before handoff costs. In case 2, waiting on A finishes 28 minutes earlier.

#### Estimated benefit

For sequential stages, estimate completion time on node $i$ as

$$
T_i =
T_{\text{queue},i}
+ T_{\text{data},i}
+ T_{\text{env},i}
+ T_{\text{execution},i}
$$

The expected gain from transferring a task from A to B is

$$
\mathrm{Gain}_{A\rightarrow B}
=
T_A-T_B-T_{\text{handoff}}
$$

Transfer only when the gain exceeds a safety margin and the task state and authorizations allow it. The margin absorbs prediction errors and discourages repeated moves. If data preparation and queueing overlap, count the overlap only once.

#### Confirm that work has not started

```mermaid
sequenceDiagram
    participant C as Coordinator
    participant A as Node A
    participant B as Node B
    C->>A: Request release of T1
    A->>A: Check durable ownership and start state
    alt Unstarted and safe to release
        A->>A: Record release and invalidate old generation
        A-->>C: Confirm release
        C->>B: Assign T1 under a new generation
    else Running, completed or uncertain
        A-->>C: Refuse release or require reconciliation
    end
```

A durable release record and execution generation check prevent duplicate runs after restart. Start and release on A must contend for the same persistent state record. Once a start is authorized, keep the original ownership and reconcile until there is proof that the old permit can no longer be used.

### Kubernetes and staged scheduling policies

The [Kubernetes Scheduling Framework](https://kubernetes.io/docs/concepts/scheduling-eviction/scheduling-framework/) separates scheduling into stages. This adaptation for Agent Bridge gives each stage an independent policy.

```mermaid
flowchart TD
    Job["Submit a job"] --> Validate["Validate parameters"]
    Validate --> PreFilter["PreFilter · Parse requirements"]
    PreFilter --> Filter["Filter · Keep eligible nodes"]
    Filter --> Score["Score · Rank eligible nodes"]
    Score --> Select["Select · Choose a node"]
    Select --> Reserve["Reserve · Prepare local resources"]
    Reserve --> Permit["Permit · Check execution conditions"]
    Permit --> Bind["Bind · Persist a single owner"]
    Bind --> Execute["Issue the permit and execute"]
```

The Permit stage evaluates conditions. The coordinator can send an executable permit only after Bind records unique ownership.

#### Filter policies

```text
GPUCountFilter
GPUMemoryFilter
GPUArchitectureFilter
EnvironmentFilter
DatasetFilter
AuthorizationFilter
NodeHealthFilter
```

#### Scoring policies

```text
LeastWaitingTime
BestFitMemory
DataLocality
ModelLocality
LoadBalance
PreferredNode
EstimatedCompletionTime
```

A researcher could change a scoring policy while keeping job protocols, observation, communication, execution safeguards and persistence stable.

```text
Scheduling policies
|-- FIFO
|-- BestFit
|-- LoadBalance
|-- DataLocality
|-- Predictive
+-- Reviewed research policy
```

Use reviewed built-in local modules. Never load arbitrary plugin code from task messages. Score only candidates that pass all mandatory checks.

### Ray and groups of GPUs

[Ray placement groups](https://docs.ray.io/en/latest/ray-core/scheduling/placement-group.html) combine resource requests into a single placement decision. For example, future Presage experiments might need one GPU for a predictor, two for tensor-parallel inference, one for prefill, three for decoding, or several hosts working together.

The following proposal places one prefill and three decode GPUs on the same node.

```yaml
placement_group:
  strategy: STRICT_PACK

  bundles:
    - role: prefill
      gpu_count: 1
      memory_gib: 60

    - role: decode
      gpu_count: 3
      memory_gib: 60
```

| Policy | Placement | Use |
| --- | --- | --- |
| `PACK` | Prefer as few nodes as possible | Reduce inter-node communication |
| `STRICT_PACK` | Require one node | Single-machine multi-GPU and tensor parallelism |
| `SPREAD` | Prefer different nodes | Independent parallel experiments |
| `STRICT_SPREAD` | Put every bundle on a distinct node | Distributed experiments |

Gang scheduling admits the four-GPU job only after all four devices qualify together. This scheduler can coordinate admission within its own domain. Atomic reservations across all users would require a common host resource manager.

## 3. Proposed architecture

The global coordinator and its structured scheduling protocol are design targets. The four node labels illustrate a topology.

```mermaid
flowchart TD
    Clients["Codex, DSH, other agents and the CLI"]
    subgraph Global["Global coordinator"]
        Queue["Priority and aging"] --> Policy["Filters and scoring"]
        Ads["Resource advertisements"] --> Policy
        Policy --> Backfill["Backfill"]
        Policy --> Balance["Cost-aware handoff"]
        Policy --> Groups["Group placement"]
        Backfill --> Ledger["Persistent job and execution ledger"]
        Balance --> Ledger
        Groups --> Ledger
    end
    Clients --> Queue
    Ledger <--> Wire["Agent Bridge scheduling messages"]
    Wire <--> East["Node A"]
    Wire <--> West["Node B"]
    Wire <--> North["Node C"]
    Wire <--> South["Node D"]
```

Each node runs its own local components.

| Component | Responsibility |
| --- | --- |
| Observer | Sample GPU state. |
| Registry | Record local environments and data. |
| Admission | Check local eligibility and authorization. |
| GPU Pool | Select devices, lock the group and recheck it. |
| Executor | Run an isolated job. |
| Journal | Persist the local task history. |
| Reporter | Report state changes. |

A user's agent sessions share one coordinator per scheduling domain. The first version should select that coordinator statically. It may share a machine with a local scheduler. Exchange only structured capacity, permit and task events on the scheduling channel. Large files use the authorized data channel. Nodes need no full mesh of connections.

### Resource budgets and acceptance

**These are proposed initial targets. They require per-node measurements and enforcement checks.** Count the incremental costs of the observer, local scheduler, short probes and extra communication. Report the coordinator's aggregation cost separately. Track experiments, model calls and business file transfers separately so that concurrent workloads do not inflate the scheduler's measured overhead.

| Metric | Idle target | Target with queued jobs | Response if exceeded |
| --- | --- | --- | --- |
| CPU | At most 1% of one core averaged over 10 minutes | At most 5% of one core averaged over 10 minutes | Coalesce duplicate requests, sample less often and check retries. |
| Memory | Peak combined scheduler and probe RSS at most 128 MiB | Same cap, with bounded connections and history | Pause new subscriptions and reduce optional history. Retain the execution ledger. |
| GPU | No computation or resident GPU memory for scheduling | Query status only and recheck before allocation | Pause rollout if the scheduler itself loads a model or occupies a device. |
| Scheduling messages | Query on demand without subscriptions. If staying connected, at most 1 KiB/min combined in both directions | At most 60 KiB/min combined in both directions | Combine capacity updates and defer low-priority refreshes. Retain permits and reconciliation events. |
| Disk | No periodic full snapshots on disk | At most 8 MiB of new diagnostic logs per node per day. Account separately for ledgers, test outputs and files pending review. | Reduce duplicate diagnostics. Pause new dispatches and preserve evidence if execution records cannot be written reliably. |

Four nodes reporting 1 KiB per minute each produce `4 × 1,440 × 1 KiB = 5.625 MiB` per day of application payload, counted once per link. Account separately for SSH framing, keepalives, reconnects and bulk transfers. Different transfer backends apply their own concurrency and rate controls. Direct Windows transfers lack a single interface-wide limit. Process file I/O cannot establish network traffic.

#### Avoid duplicate work

- **Share samples.** Use a fresh snapshot for one-off queries. Let sessions on one node share the observer and let queue scans share a short-lived candidate cache. Always check again after locking. See [observer costs and privacy](gpu.md#observer-costs-and-privacy).
- **Send changes on demand.** Include only necessary fields such as node ID, version, sample time, remaining lifetime and available capacity. Combine unchanged notifications. Only a successful fresh sample can renew validity. Heartbeats, forwarding and reconnection cannot refresh old data.
- **Bound retries.** Keep at most one refresh in flight per node. On failure, back off for 1, 2, 4 seconds and so on up to 60 seconds with jitter. On reconnection, retrieve current state and reconcile outstanding IDs first. Capacity notifications can be combined. Reconcile permits, release receipts and uncertain operations individually.
- **Budget large files separately.** Check the versions and digests of readable copies first. If transfer is necessary, estimate incremental bytes, aggregate throughput across routes, staging space and current load. Resume with the original ID. Preserve the only copy even under space pressure.

#### Measure before rollout

1. On the same node and version under comparable background load, record windows of at least 10 minutes each with scheduling disabled, idle and serving several sessions waiting for that node. Use isolated samples for long queues, slow clients, expired snapshots and disconnects. Never interrupt real links or occupy devices to simulate faults.
2. Divide CPU seconds consumed by the owner's process tree, including exited probes, by elapsed seconds to obtain single-core utilization. Track the peak sum of simultaneous RSS, probe counts and durations, peak connections, bidirectional message bytes per minute and reconnects. Shared pages may count more than once in RSS. Measure network bytes on the owner's connections. Mark them unmeasured if they cannot be isolated.
3. Compare probe counts for one and multiple sessions. Check whether more subscribers multiply the sampling rate. Disconnections must never cause retry storms, duplicate submissions or use of stale capacity. Use synthetic directories to verify rejection of mounts, links, other users' paths and destination conflicts.
4. Record free space before and after, file counts, bytes and archive destinations. Verify daily growth with a full day's counts. Label short-window extrapolations as estimates. For missing evidence or exceeded targets, report the node, metric and cause, adjust and retest before expanding.

## 4. Research workloads

### Reproducible comparisons

A comparison of Presage, round robin and another baseline can lose validity if the methods run on different GPU models. Express comparable jobs as an experiment group.

```yaml
experiment_group:
  id: baseline-comparison-001

  constraints:
    same_gpu_model: true
    same_node: true
    same_environment: true
    same_dataset: true
    same_hardware_topology: true

  measurement:
    exclusive_gpu: required
    record_background_load: true
```

Record which jobs can run in parallel, which require identical hardware or a fixed node, which measurements need isolation from other project jobs and which jobs may use multiple nodes.

Isolate only the resources needed for measurement. Other GPUs can run independent jobs. When a shared GPU cannot guarantee exclusivity, record the actual conditions. If exclusivity is mandatory, postpone measurement until it is enforceable. A momentary idle sample cannot establish exclusivity for an entire experiment.

### Model and data locality

Each node advertises the resources it already has. An example inventory follows.

| Resource | Node A | Node B | Node C |
| --- | --- | --- | --- |
| Model-1 | Cached locally | Readable on NAS | Missing |
| Model-2 | Readable on NAS | Cached locally | Missing |
| Dataset-1 | Ready | Ready | Ready |
| Environment-1 | Ready | Ready | Unconfigured |

Check versions, digests and access before choosing a node. Reuse ready copies to avoid repeated transfers of large models and datasets. NAS is an optional data source.

### Predicting idle intervals

With authorization, the GPU Observer can accumulate aggregate statistics on free GPUs by node and time of day, idle interval length, transitions from idle to busy, historical runtimes by job type, queue waits and actual execution times.

> This GPU is idle now. How likely is it to stay available for a two-hour experiment?

Start with moving averages and historical quantiles. Consider machine learning only if prediction quality warrants it. Store resource aggregates only. Exclude other users' commands, task contents and personal information. Mark observation gaps as unknown.

### Unattended experiment management

A future request might be phrased this way.

> Run these 100 experiment groups tonight. Prefer A and B, keep baselines within each group on matching hardware, use available GPUs automatically and summarize the results tomorrow morning.

The agent translates intent into declarations and groups. The scheduler manages and tracks authorized work.

```mermaid
flowchart TD
    Agent["Agent prepares the experiment plan"] --> Validate["Validate jobs and requirements"]
    Validate --> Queue["Submit to the global queue"]
    Queue --> Match["Wait for matching resources"]
    Match --> Local["Check admission and run locally"]
    Local --> Collect["Collect status and results"]
    Collect --> Report["Agent summarizes the experiment"]
```

Use deterministic code for routine placement. Reserve model calls for policy choices, unfamiliar failures and summaries. The existing `gpu-delegate` still sends an agent message through `ask` and may incur model charges.

## 5. Two limitations found in the original implementation

These observations refer to the code reviewed at `03dbdea`. For the later design, see [versioned planning and permits](gpu-planning.md) and [runtime admission](gpu-runtime.md).

### Task identity lacked version information

The [original fingerprint](https://github.com/cxywhite/agent-bridge/blob/03dbdeae042e5c771ac6cffff5cd754c9ccf6a91/src/agent_bridge/gpu.py#L53-L54) depended on the task name and parameters.

```text
fingerprint = hash(task, params)
```

The proposed experiment identity includes additional fields.

```text
Experiment fingerprint
|-- Task type
|-- Experiment parameters
|-- Code version
|-- Model version
|-- Dataset version
|-- Environment version
|-- Random seed
+-- Replicate number
```

Moving a job to a different execution node should preserve its identity. Changing code, model or dataset version should identify a new experiment.

Version the fingerprint rules and retain original operation IDs and history during upgrades. Never guess missing fields for old fingerprints. Reconcile uncertain legacy tasks by their original IDs.

### Review was bound to a specific node

The [original review digest](https://github.com/cxywhite/agent-bridge/blob/03dbdeae042e5c771ac6cffff5cd754c9ccf6a91/src/agent_bridge/gpu.py#L197-L200) included the target. Reassigning a job from A to B invalidated its digest. A digest checks reviewed content. User authorization and local node policy govern execution.

Two levels of authorization allow the user to specify a range of eligible nodes.

- **Job authorization** defines the approved work, eligible nodes, resource budget and validity period.
- **Execution permit** binds the actual node and execution generation. Associate the actual GPU UUIDs after device selection.

For example, a user might permit either of two nodes, up to two GPUs and at most 120 minutes of runtime.

```yaml
authorization:
  allowed_nodes: [A, B]
  max_gpu_count: 2
  max_runtime_minutes: 120
  allow_redistribution: true
```

Within explicit approval, the scheduler can select a node without asking again. Each node still checks its own authorization. Check the runtime limit and authorization expiry independently. A legacy single-node digest never expands to cover a scheduling domain.

## 6. Recommended implementation choices

| Component | Recommendation | Basis |
| --- | --- | --- |
| Language | Python 3.10+ | Agent Bridge |
| Persistence | Local SQLite | Lightweight transactions |
| Resource declarations | Structured JSON | HTCondor |
| Matching | Bipartite matching and best fit | Resource matching |
| Priority | Priority with aging | Slurm |
| Queue utilization | Backfill | Slurm |
| Reassignment | Cost-aware work stealing | Dask |
| Scheduling framework | Staged policies | Kubernetes |
| Multiple GPUs | Placement groups | Ray |
| GPU observation | NVML | Existing Observer |
| Device management | UUIDs, file locks and rechecks | Existing GPU Pool |
| Communication | Structured Agent Bridge protocol | Existing communication channels |
| Prediction | Historical statistics, optional machine learning later | Project-specific extension |

Keep the first implementation small. It can borrow these mechanisms without adding Redis, Kafka, etcd, a Kubernetes cluster or the Ray runtime as dependencies.

**Prioritize a common job description, resource advertisements, experiment identity and durable execution permits.** Together they let the scheduler answer what may run, where it fits, whether it has already run and who has the right to start it.

This study reviewed technical references and source code. Consult the [architecture guide](architecture.md) and tests for the relevant release to determine which proposals have been implemented.
