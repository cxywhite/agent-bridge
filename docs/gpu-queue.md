# 多节点离线等待队列

**暂缓一个实验时，依赖它的任务等待，独立任务继续参与规划。** 同一协调机上的多个会话共用一个本地目录。`gpu-queue-*` 命令只处理本机文件，不调用模型、连接节点、签发许可、启动计算或后台轮询。暂缓、节点绑定和卡数只约束本页的规划器，不能撤销已发许可，也不会改变独立执行入口或中止正在运行的任务。

## 准备

由维护者在本机注册表同级准备独立的私有空目录 `gpu-queue`。源码入口对应项目中的 `.local/gpu-queue`。目录必须在授权的本地文件系统上，排除共享挂载、链接和同步盘。Linux 检查当前用户与私有模式，Windows 需由维护者事先核验 ACL。命令不会创建或切换目录，缺失时停止。目录内只允许本队列的事件文件。原始声明含任务参数，只保留在获准的私有范围内。

按 [v2 格式](gpu-planning.md#准备声明)提供每批任务。首次登记固定整套目标及观察器名称。后续每次调用用 `--target` 和可重复的 `--also-target` 明确同一组目标。队列保留任务声明和目标绑定，规划时重新提供资源声明与 GPU 快照。首次登记只校验本地输入，不验证远端在线状态或配对权限。

## 登记和查询

下例假设一个示例目标 `east`。在已配置的私有测试环境按需选用，将占位符换成原编号与该任务的当前修订号。

```text
python -I -B bridge.py --target east gpu-queue-add --queue first.json --defer
python -I -B bridge.py --target east gpu-queue-add --queue followup.json --after FIRST_UUID
python -I -B bridge.py --target east gpu-queue-add --queue independent.json --priority 2
python -I -B bridge.py --target east gpu-queue-status
python -I -B bridge.py --target east gpu-queue-status --operation-id FIRST_UUID
```

- `--defer` 登记时直接暂缓该批新任务。未指定时进入等待。重复读取同一批、同样的优先级、初始暂缓设置与依赖不会重置之后的状态。混合批次只新增其中的新任务。操作编号冲突、不同编号重复实验或已有本机执行记录会阻止整个批次新增。
- `--gpu-count N` 为该批每个任务指定 1 至 32 张卡，默认 1。卡数随登记持久化，重复登记须一致。多卡采用 `STRICT_PACK`，所有卡须在同一节点且每张都达到 `min_free_mib`，CPU 和内存按整个任务计一次。凑不齐时不消耗部分容量。候选的 `group_free_mib` 列出每张卡的空闲显存，`free_mib` 为组内最小值。多卡只供预览，不能用 v2 单卡入口执行这类计划或用单卡回执放行其后续任务。
- `--after` 可重复，所有前置编号都须已在较早批次登记。批内引用、重复引用和引用未知编号会被拒绝。只有唯一账本内可核对的本机 `completed` 回执才能满足这一项依赖。规划器比对原任务、许可、节点、端点摘要、投递意图及回执结构与摘要。实际产物的内容、科学结论和远端当前状态仍需另行验证。
- 每个任务的 `revision` 只随它自己的变更更新，队列整体的 `sequence` 可以更大。暂缓和恢复仅接受原编号及当前修订号。恢复只让任务重新参与下一次手动预览，不延长授权期限。

```text
python -I -B bridge.py --target east gpu-queue-hold --operation-id OP_UUID --revision CURRENT_REVISION
python -I -B bridge.py --target east gpu-queue-resume --operation-id OP_UUID --revision HELD_REVISION
```

## 预览一次分配

`resources.json` 只包含格式版本和 [v2 节点资源声明](gpu-planning.md)。下例时间已过期，使用时需要重新取得经过核对的真实资源时间和对应的[观察器快照](gpu.md#根据快照规划)。不得通过改时间或移除进程资料伪造空闲。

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

多节点可重复提供 `--snapshot`，也可使用单份路由器汇总。每次读取一次设备清单，按版本、授权目标、剩余时间、CPU、内存和单卡显存逐项匹配。每张卡在本轮只分配一次。优先级默认 0，范围 0 至 9。每累计等待 600 秒加 1，最高 9，暂缓时间不计入。得分相同时先看累计等待时长，再按登记顺序。大任务当前无法安排时，后续小任务仍可使用本轮剩余资源。该策略不预测设备释放时间，无法保证大任务的启动时间。

| 状态 | 含义和处理 |
| --- | --- |
| `deferred` | 已暂缓，资源变空闲也不会恢复 |
| `blocked` | 运行预算无法落入授权窗口，或存在未满足的前置条件。查看 `reason`、`first_pending`、`pending_count` |
| `waiting` | 等待手动规划或尚无合适容量。查看版本、节点状态与授权范围 |
| `candidate` | 此次预览可匹配，`valid_until` 考虑了资源期限和整个运行预算。未分配实际设备 |
| `reconcile` | 已有本机证据或账本不完整。沿用原节点与原编号，禁止重新提交或自动改派 |

返回 `bridge-queue-report/1`，省略原始参数、进程列表、GPU UUID 和许可摘要。顶层 `submitted=false` 只描述当前命令。查询历史投递时应查看任务本身的记录。查询会按任务编号和指纹检查现有的 `gpu-intents`、`gpu-live` 和 `gpu-pilot`。仅有许可时标记 `local_permit`，有意图而没有可信终态时保留 `execution_unknown` 或提示核对记录。已有终态仍保持 `reconcile`，`reported_state` 给出本机回执中的结果，避免把已完成的实验再次排入计划。多套账本同时命中时暂停该任务的匹配与依赖放行。

## 用容量摘要代替原始快照

在获准读取快照的环境中，`gpu-queue-offer` 对一个指定观察器执行与原始快照规划相同的忙卡检查。命令要求本机注册表存在，不读取队列，不验证远端配对。标准输出为一份 `bridge-gpu-offer/1` JSON。下例假定已将两份输出经审核保存到私有文件，且队列与资源声明都包含两个目标。

```text
python -I -B bridge.py --target east gpu-queue-offer --node lab-one --snapshot lab-one.json
python -I -B bridge.py --target west gpu-queue-offer --node lab-two --snapshot lab-two.json
python -I -B bridge.py --target east gpu-queue-plan --also-target west --resources resources.json --offer east.json --offer west.json
```

每个目标最多一份摘要，每份最多 8 KiB。同一轮不能混用 `--offer` 和 `--snapshot`。缺失、未来或过期的观测不提供容量。摘要继承快照和路由器的最早截止时间，最长 90 秒。规划器核对目标、节点、内容摘要及跨节点的重复设备。忙卡保留设备摘要，容量记为零，防止另一节点把同一张卡重复计入。

摘要省略进程列表和原始 GPU UUID，仍含可跨次关联的设备摘要、节点名称和容量。只接受来源已核实的私有文件。校验和用于发现内容变化，无法证明来源或设备仍然空闲。命令不传输文件。

## 比较预计完成时间

给 `gpu-queue-plan` 或 `gpu-queue-bind` 追加可选的 `--costs costs.json`。下例采用虚构的编号与时间，假设任务优先选择 east，已授权两个目标且运行预算至少 60 秒。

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

先检查版本、授权、节点绑定和容量，再将排队、数据准备、环境准备、执行和交接的秒数相加。示例中 east 共 90 秒，west 共 75 秒。预计节省 15 秒，超过 10 秒余量，因而建议 west。收益恰好等于余量时保留可行的首选节点。报告用 `estimated_seconds` 标明总耗时，首选节点可比较时另给出 `gain_seconds`。时长均为非负整数，执行估时须为正且不超过运行预算。检查授权窗口时仍按完整运行预算加其余四项耗时计算。

未列入成本文件的任务按原策略优先选择首选节点，再比较满足要求的整组空闲显存总量，取较小者。已列入的任务只比较提供估时的授权节点。估时超过或达到 90 秒、时间在未来、缺少可用节点估时或准备时间过长时，分别查看 `stale_costs`、`cost_unavailable` 或 `cost_exceeds_authorization`。调度器不采集历史耗时，不推断数据访问权。

## 记录和解除节点归属

未绑定候选带有 `placement_sha256`。核对原编号、选中节点、卡数和有效期后，以选中节点为 `--target`，沿用本轮参数重新核对整队计划。下例沿用上面的成本文件并假定选中 west。

```text
python -I -B bridge.py --target west gpu-queue-bind --also-target east --resources resources.json --offer east.json --offer west.json --costs costs.json --operation-id OP_UUID --placement-sha256 REVIEWED_DIGEST
python -I -B bridge.py --target west gpu-queue-status --also-target east --operation-id OP_UUID
python -I -B bridge.py --target west gpu-queue-unbind --also-target east --operation-id OP_UUID --revision CURRENT_REVISION
```

绑定会追加一个事件。队列头、选中设备组、目标资源声明或本任务估时变化时，旧摘要失效。出现 `queue_placement_changed` 时重新预览，回复丢失时先按原编号查询。`bound_target` 仅限制后续候选节点，不锁卡、不保留容量，也不赋予执行权。快照过期、节点离线、暂缓和恢复均保留绑定。后续预览仍按优先级检查当时的可用设备。

解除绑定需要当前绑定目标和任务修订号。发现许可、投递意图、回执或不完整记录时停止变更，按原编号对账。已绑定任务在其他节点的成功回执不能满足依赖。解除本地归属不会通知远端释放任务。已有远端任务不得据此改派。

## 一致性与恢复

旧的单卡队列可直接读取。新事件 `add_group`、`bind`、`unbind` 需要新版协调器。旧版遇到这些事件会停止回放，同一目录的会话应使用一致版本并保留完整历史。

每个新增批次或状态变更只写一个 `bridge-queue-event/1` 文件。序号连续，记录前一条的摘要，排他创建后冲刷并读回。并发写入同一序号时只有一个写入者能创建文件。遇到 `queue_write_reconcile` 或丢失回复，先按原编号查状态，检查修订号和 `head_sha256`。读到并发变更时重新查看队列。事件缺失、损坏或内容冲突时保留全部文件，停止追加，依据原始记录核对。摘要链不能独自证明整个目录未被回退。

每个目录最多 1,024 个实验与 4,096 条事件，每批输入最多 1 MiB。目录只追加，无自动清理。任务已到上限时保留原记录，等待审阅。队列和各执行账本之间没有共同事务，预览可能随后过期。任何实际投递仍需通过原有授权、准入和加锁流程。跨主机共享队列、自动投递、改派和多卡成组启动尚未接通。

[协调端源码](../src/agent_bridge/scheduler/coordinator.py) · [容量与选点](../src/agent_bridge/scheduler/placement.py) · [队列测试](../tests/test_coordinator.py) · [多节点规划测试](../tests/test_placement.py) · [架构说明](architecture.md)
