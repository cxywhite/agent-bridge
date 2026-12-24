# 可选的 GPU 任务调度

Bridge 根据已有快照给单卡任务选节点。节点 Agent 通过当地已授权的 GPU Pool v2 客户端申请入队，Pool 在启动前复查设备、持锁并绑定 UUID。Windows 和 Linux 发起端使用相同的标准库代码。没有新增监听端口、常驻采样、自动轮询或后台重发。

| 命令 | 输入 | 效果 |
| --- | --- | --- |
| [`gpu-queue-*`](gpu-queue.md) | 本机持久队列、v2 任务、资源声明、快照或容量摘要、可选耗时估计 | 暂缓、恢复、核对依赖、比较节点成本、预览同节点多卡组合、记录节点归属，不发送 |
| `gpu-plan` | 任务队列和一个或多个本地快照 | 离线返回分配建议、等待原因和待核对项 |
| `gpu-pool-status` | 已登记的真实设备池 | 按需查询，返回当前各卡状态和等待原因，不入队 |
| [`gpu-preflight`](gpu-runtime.md#只读发现资源查询能力) | 明确的目标，可选本地快照或获准的在线双采样 | 默认离线查登记。各节点单列结果，无法核实的数量为 `null` |
| [`gpu-inspect`](observation.md) | 已审核的独立批次和摘要，可选模型目录类别、名称及文件头检查 | 固定只读 GPU、容器、模型和存储检查，逐项返回证据范围 |
| [`gpu-readiness`](gpu-runtime.md) | 一个或多个已登记目标、同节点卡数和每卡显存门槛 | 每节点双采样，只读复核候选组，无许可、无设备预留和投递 |
| [`gpu-worker-check`](gpu-worker.md) | 一个已登记的 Linux 容器 | 仅在 CPU 上核对三个子进程退出和匿名模拟锁的释放 |
| [`gpu-ouro-header`](gpu-worker.md) | 一个已登记目标和固定模型目录类别 | 只读检查 Ouro-1.4B 的 safetensors 文件头和张量布局 |
| [`gpu-llm`](gpu-worker.md#一条命令执行已登记的推理) | 已审核的批次、声明摘要和操作编号 | 在登记目标间选一台做单卡或同节点双卡前向。加 `--status` 仅查原操作 |
| [`gpu-completion`](gpu-worker.md#按原操作核对交付) | 首选节点、批次、审核摘要、操作编号，可选原传输编号 | 只读汇总执行、释放、产物与盘点。仅加 `--observe` 时刷新远端盘点 |
| [`gpu-receive`](gpu-worker.md#按原操作核对交付) | 同一操作及原传输编号、可信清单摘要、获准的本机目标 | 显式取回并核验文件，断线后跳过已验证文件，不覆盖已有内容 |
| [`gpu-trial`](gpu-worker.md#独立批次的短时验收) | 维护端显式指定批次、模式和对应审核摘要 | 按模式进行现场核验。仅 `ouro` 模式可启动真实前向，需单独授权 |
| `gpu-plan --pool` | 一个任务的 v2 队列 | 联网复核节点授权、真实设备和容量，不签发许可 |
| `gpu-delegate` | 同一批输入、一个操作编号、审核摘要和会话信息 | 先核验本地配对并记账，再用已有 `ask` 发出一条消息，可能触发实际计算 |
| `gpu-status` | 已取回的 Pool v2 客户端 JSON 回执 | 离线核对原请求编号、已有任务编号和执行状态 |

需要匹配代码、模型、数据集和环境版本，或分配 CPU 和内存时，使用 [v2 实验规划和本机执行许可](gpu-planning.md)。`gpu-plan` 根据队列版本选择规划器。默认模式下 `gpu-permit` 和 `gpu-permit-status` 仅处理本机许可。使用 [真实设备池](gpu-live.md) 的 `--pool` 计划与签发会按需联网复查。`gpu-delegate` 仅接收下文的 v1 队列。

已登记的 Windows 维护端可通过[单节点远端执行试点](gpu-execution.md)显式投递和查询 v2 许可。试点只运行固定的 CPU 验收任务，不会占用真实显卡。

## 开发入口

[轻量调度器的运行接口与双采样预检](gpu-runtime.md)说明如何接入独立执行账本、本地准备、多卡整组准入、异常恢复、共享知识和受限诊断。Python 接口由受信宿主显式组装，现有 CLI 不会自动启用跨节点实验。

轻量调度器的开发分支是 `feature/lightweight-scheduler`。Bridge 客户端与节点服务分别启用。仅检出源码或运行 Bridge 不会在节点上安装服务。

| 模块 | 功能与边界 |
| --- | --- |
| [observer.py](../src/agent_bridge/scheduler/observer.py) | Linux 上用 NVML 只读采样，提供单次快照和可选的同用户本机订阅 |
| [router.py](../src/agent_bridge/scheduler/router.py) | 按预期节点名汇总已取得的快照，保留采样时效，拒绝身份错配 |
| [gpu.py](../src/agent_bridge/gpu.py) | Windows 和 Linux 共用的队列规划、单项委托及回执核对 |
| [broker.py](../src/agent_bridge/scheduler/broker.py) | 节点侧一轮调度，校验请求、跳过已知任务和本池持有的卡、优先识别已经退出的任务 |
| [pool.py](../src/agent_bridge/scheduler/pool.py) | Linux 上解析设备状态、按 UUID 与设备次编号核对身份、取得每卡文件锁并重新查询 |

### 获取单次观察结果

在已授权的 Linux GPU 节点、项目根目录中使用以下形式。将 `lab-one` 换成实际登记的观察器名称。命令向标准输出写入一份可供 `gpu-plan` 使用的 JSON，随后退出。容器视图只代表容器能看到的设备。

```sh
python3 -I -B src/agent_bridge/scheduler/observer.py once --node lab-one --scope container
```

可选的 `serve`、`snapshot`、`wait`、`watch` 使用同一台 Linux 机器上的抽象 Unix 套接字，双方检查 UID。`--state` 在观察器脚本中表示已存在的用户私有目录，用于区分实例。观察历史仅存内存，重启产生新 epoch。节点之间仍使用获授权的现有通道传递快照。协调端无需加载 NVML，不会根据快照字段执行 SSH 命令。

### 观察器开销与快照隐私

偶尔查一次用 `once`。已有观察器时优先读 `snapshot`，等变化用 `wait` 或限时 `watch`。不要为每个会话另启服务，或对每条排队任务反复调用 `once`。下面是当前[观察器源码](../src/agent_bridge/scheduler/observer.py)的行为。

| 项目 | 当前取值 |
| --- | --- |
| `serve` 采样 | 空闲默认 30 秒，有 `wait` 请求时默认 5 秒。配置须满足 5 秒 ≤ 活跃间隔 ≤ 空闲间隔 ≤ 300 秒 |
| 探针 | 同时最多一次采样，服务内的探针子进程超时 8 秒。单次 `once` 直接查询 |
| 连接和等待 | 最多 16 个同 UID 客户端，单次等待 1 至 60 秒，`watch` 默认 300 秒，最长 3,600 秒 |
| 响应和历史 | 请求最多 2 KiB，单份响应最多 2 MiB，内存保留最近 256 条已结束的进程活动记录 |

采样间隔超过 90 秒时，下一次采样前可能出现没有可用容量的时段。不要通过放宽快照有效期消除等待。上述限制不能保证整机 CPU、内存或网络开销，部署前仍需[分项测量](scheduler-design.md#共享节点的资源预算与验收)。

原始快照可能含 GPU 进程 PID 和显存信息，[Router](../src/agent_bridge/scheduler/router.py) 会把有效快照放入汇总。即使没有请求历史，也要将两者保存在获准的私有范围内。只需解释选卡时，提供经过复核的计划状态和等待原因即可。**不要把进程列表改成空数组来脱敏。** 规划器会将空数组视为没有活动进程。不能传递原始快照时，留在获准环境内规划或把该节点标为不可用。

### 节点池的接入范围

本分支提供可复用的选卡和调度代码。具体节点的服务安装器、任务执行器、授权策略、运行环境与历史队列由部署方独立管理。原有 Pool v2 客户端继续处理真实的提交和状态请求。这里的模块不接管运行中的服务。

1. 节点服务先校验本地任务登记、租约、配额、运行资格及主机余量。对通过检查的任务提供可信显存预算。队列的 `min_free_mib` 只供发起端参考。
2. 每轮创建一个 `DispatchPass`，传入登记的设备、私有锁目录、已知任务编号和指纹、已持有的卡。每个任务调用一次 `consider`。未获准的任务传入 `required_bytes=None`。忙碌或查询不明时继续等待。候选发现缓存最多使用 5 秒，锁定后始终重新查询。
3. 获得 `Reservation` 后由节点服务保管锁、持久记账、隔离执行。确认任务退出后释放锁，再调用 `released` 刷新本轮状态。文件锁只协调共用该锁目录的调度进程。外部任务仍可能同时启动。
4. 长队列中应在候选之间检查已运行任务。先检查进程是否已退出，再判断超时。该逻辑源自长队列修复候选，离线测试不能证明生产吞吐已改善。

[节点测试](../tests/test_scheduler.py) 将合成的观察器输出送入 Bridge 规划器和节点请求校验器，另测 80 项等待队列、缓存失效、锁后复查和锁竞争。运行方式见文末。

## 准备队列

将各节点已登记的任务类型和独立实验参数写入本地私有的 `queue.json`。下例使用虚构的节点与任务。替换示例编号，为每个新任务分配独立的标准 UUID。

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

- `pools` 的键是本机配对标签，`node` 是观察器上报的名称。由可信维护者核对两者指向同一节点。队列里的任务声明只用于规划，接收端仍需独立检查任务登记、参数、租约、配额、主机内存和设备资格。
- 每份队列最多 16 个目标、1024 个单卡任务。参数为最多 64 个命名整数。仅接受显式字段，不接收命令、路径、环境变量或卡号。显存需求以 MiB 给出，只用于筛选节点。任务指纹由任务名及参数生成，换卡、改目标或改显存估计不产生新任务。
- 只处理来自可信渠道的本地文件。采样服务和节点池需另行部署，Bridge 不安装或激活它们。Pool 有固定的任务清单，示例中的 trial 不会自动注册。不要把快照、部署配置、授权或运行记录放入源代码仓库。

## 根据快照规划

从已有观察器取得 `gpu-observer/1` 的 snapshot 输出，或取路由器 `gpu-router/1` 的一次完整输出。保存为 UTF-8 JSON。前者可按节点重复传入 `--snapshot`，后者只需传一次。请使用时钟同步的节点。原始 NVML probe 和 watch 事件流不能直接用作快照。

```sh
python -I -B bridge.py --target east gpu-plan --also-target west --queue queue.json --snapshot lab-one.json --snapshot lab-two.json
```

命令中的目标集合必须与队列完全相符。缺失、过期、时间在未来或查询失败的节点不提供容量。观察数据最长有效 90 秒，同时遵守快照剩余时间和路由器到期时间。忽略路由器预先计算的候选列表，重新核对 UUID、显存、利用率和进程信息。活跃进程、查询错误、已启用 MIG、显存占用超过 512 MiB、利用率未知或超过 5% 的设备均不参与。容器视图可能只包含部分设备。

每轮按队列顺序选择剩余显存最小且满足要求的候选。暂时无法安排的任务保留等待，后续较小任务仍可使用空闲卡。每张卡在一轮中只计一次。跨节点重复 UUID 会报错。只输出节点和可用显存，不转发进程列表。计划不会预留设备，多轮计划之间也没有排他保证。

| 计划状态 | 下一步 |
| --- | --- |
| `planned` | 核对目标、请求、显存门槛、有效期与 `approve_sha256` |
| `waiting` | 检查任务登记和目标状态，获得新快照后重新规划 |
| `reconcile` | 已有同编号或同参数的本地记录，只核对原任务 |

## 委托单项任务

仅在已授权的配对和计算任务上使用。先按[命令指南](usage.md)核对任务记录和会话。部署方须在本机注册表同级预先提供仅当前用户可写的私有 `gpu-intents` 目录，Linux 要求当前用户独占，Windows 由维护者核验 ACL。目录缺失时禁止委托。独立的 `--state` 和反向委托后端不支持此操作。

下列为调用格式。实际发送目标必须是计划选中的 `--target`，其他候选用 `--also-target`。摘要绑定节点、请求及显存门槛，用于发现计划变化，不能代替用户授权。项目和任务参数选择的是 Agent 会话，Pool 任务类型来自队列。Linux 独立邮箱还需原 `--conversation`。

```text
python -I -B bridge.py --target east gpu-delegate --also-target west --queue queue.json --snapshot lab-one.json --snapshot lab-two.json --operation-id OPERATION_UUID --approve-sha256 REVIEWED_DIGEST --context CHAT --project PROJECT --task CONVERSATION_TASK
```

命令重新计算计划。选中目标或摘要变化时停止。通过检查后，在同一发起端按操作编号和参数指纹分别排他新增记录，保留部分写入的记录。消息要求节点 Agent 仅通过已授权的 Pool 客户端处理，使用原 UUID 去掉连字符作为 32 位请求编号和 `gpu=auto`。最终执行由节点的保护机制约束。Agent 消息成功只说明通道有回复。

同一批任务使用同一发起端和账本。独立发起端之间没有共享锁。记录持续有效，计划不会自动清空历史。超时、断线、部分记账和结果未知均须在原节点用原编号对账，不得换节点、换编号或自动补发。邮箱后端还需保留返回的消息编号。系统无法据此保证全局只执行一次。

## 核对执行结果

通过原授权渠道取回 Pool v2 `client.py status` 的 JSON 内容后再读取。不要将 Agent 回复文本当作节点回执。

```sh
python -I -B bridge.py --target east gpu-status --operation-id OPERATION_UUID --receipt pool-status.json
```

有本地操作记录时还会核对目标。没有记录时 `local_intent_matched=false`，仅解析文件。重复配置沿用 `existing_job_id`。`submitted`、`accepted` 和 `running` 均未确认完成。仅当结果和 worker 的编号一致、退出码为零且所有非空检查均通过，才报告 `reported_completed`。原始回执来源、实验产物及其哈希仍需独立验证。

## 离线验证

运行 `python -I -B tests/run.py`。合成样本覆盖多节点分配、长队列、快照过期、设备冲突、消息中断、重新规划和回执错配。测试模拟委托，不启动真实 Agent 或 GPU。
