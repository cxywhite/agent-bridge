# 单节点远端执行试点

[规划和许可](gpu-planning.md)之后，使用 `gpu-execute` 显式投递一项已核准的任务。使用 `gpu-execution-status` 按原编号从节点恢复结果。该路径由 Windows 维护端按需连接 Linux 容器，使用已认证的 SSH 与固定容器摘要，不依赖模型或常驻接收服务。没有新增端口、后台队列、自动重发或自动改派。

**本页的 `--pilot` 路径只登记了固定的 CPU 验收程序。** 查询真实卡请使用[独立 GPU Pool 入口](gpu-live.md)。 试点使用模拟显卡、真实的 Linux 文件锁和有资源上限的子进程。可验证执行协议、锁冲突和恢复流程。真实 GPU 任务仍走已有受控流程，试点不预留或使用任何真实设备。

## 命令

下面使用示例目标 `east`。替换成已单独部署的目标。先核对配对、历史任务及本轮的具体授权。前四步分别查看计划、登记许可、投递一次、查询执行结果。最后一条仅核对本机许可。不要把一整段当作可反复执行的脚本。

```text
python -I -B bridge.py --target east gpu-plan --pilot --queue job.json --snapshot synthetic.json
python -I -B bridge.py --target east gpu-permit --pilot --queue job.json --snapshot synthetic.json --operation-id OP_UUID --approve-sha256 REVIEWED_DIGEST
python -I -B bridge.py --target east gpu-execute --pilot --queue job.json --operation-id OP_UUID --approve-sha256 REVIEWED_DIGEST
python -I -B bridge.py --target east gpu-execution-status --pilot --operation-id OP_UUID
python -I -B bridge.py --target east gpu-permit-status --pilot --operation-id OP_UUID
```

所有步骤使用同一个编号和同一份任务声明。仅在审阅过计划及原授权后才可使用对应的 `approve_sha256`。操作编号、版本、预算、目标、执行代次和授权截止时间均受核验。许可的启动窗口最长 90 秒，取快照、资源和授权期限的最小值。节点在加锁后再次检查启动窗口，并要求剩余授权时间足够覆盖整个预算。时钟偏差可能缩短可用窗口。已进入投递流程后，任何超时、过期或异常都只查原编号。

### 固定验收任务

按 [v2 声明格式](gpu-planning.md)准备单节点队列。仅用独立的合成快照，观察器标签与本机已登记端点一致，使用 `pilot.CARD` 模拟一张空闲卡。

| 项 | 试点取值 |
| --- | --- |
| 任务 | `bridge-cpu-proof` |
| 版本 | `code=proof-1`、`dataset=synthetic-1`、`environment=python3`、`model=none` |
| 参数 | `seed` 为 0 到 2147483647 的整数，`case` 为 0、1 或 2。重复编号使用独立的 `repeat` 字段 |
| 预算 | 模拟显存 1 MiB、1 个 CPU 核、128 MiB 地址空间、2 秒墙钟时间 |
| 固定处理器 | 0 计算确定性摘要，两端独立复算。1 以 17 退出。2 触发子进程自身的 2 秒闹钟并报告 124 |
| 锁范围 | 每个试点一个并发槽位和一个模拟设备 UUID。锁只协调共用同一私有锁目录的进程 |

## 许可与准入

1. 发起端依据原配对检查绑定。使用 `--pilot` 时，登记、执行和查询只用私有的 `gpu-pilot` 账本，原有 `gpu-intents` 和 v1 委托保持独立。试点账本包含 `permits-v2`、`executions` 及 `endpoints`。没有注册的目标会停止。
2. [投递端](../src/agent_bridge/scheduler/dispatch.py)核对许可、审核摘要、任务、端点和容器身份。网络提交前排他写入投递意图。只允许静态维护入口，任务数据仅通过标准输入发送。不得把维护 SSH 交给业务 Agent。
3. 受信入口检查目录归属、挂载、文件身份及发布清单。节点依据本地登记的任务、版本、参数范围、授权窗口和固定预算独立裁决。审核摘要用于比对，调用方身份来自受信维护通道。请求不能携带命令、脚本、环境变量或任意执行路径。
4. [节点监督器](../src/agent_bridge/scheduler/execution.py)先独占操作编号和实验指纹，再取得 CPU 与内存预算对应的槽位，借助 [Pool](../src/agent_bridge/scheduler/pool.py) 对设备先查、加锁、再查。启动前再次核对容量、期限并落盘启动记录。不同编号也不能重复执行同一实验。
5. [试点子进程](../src/agent_bridge/scheduler/pilot.py)仅运行内置函数，继承锁并设置 CPU 亲和性、地址空间、CPU 时间及闹钟上限。监督器等待该子进程退出，记录退出证据与终态回执，再释放锁。文件仍在不代表锁被持有。退出码与摘要均通过验证后，Windows 才保存终态回执。

## 异常恢复

| 状态或现象 | 处理 |
| --- | --- |
| `recorded`、`expired` | 本机许可状态。出现 `execution_intent` 后，使用执行查询确认节点结果。过期仍能查已登记的结果 |
| `in_progress` | 原编号仍持锁，稍后查询同一编号 |
| `not_started` | 节点拒绝启动。检查过期、重复实验、槽位、设备和容量原因。该编号的拒绝回执已经固定 |
| `completed` | 核对原编号、实验、节点、许可、设备、退出码和结果摘要 |
| `failed`、`timeout` | 保留退出证据和原编号，禁止自动换节点补跑 |
| 丢失回复 | 查询原编号，远端已有终态时补记本机回执。已落盘的本机回执只能校验，不能改写 |
| 只有退出证据 | 节点核验原请求、实验归属、启动及退出证据，从中返回同一结果。查询不补写远端文件 |
| `execution_unknown`、证据冲突或不全 | 冻结该任务。缺少启动或退出证明时不猜测结果，不删除锁、改许可或自动重跑 |

部署材料、端点身份、编号和回执仅留在私有区。节点只接受固定处理器，不能将此次验收推广到业务模型、真实 GPU 隔离、跨节点事务或断电恢复。将来接入真实工作负载时，需要单独登记可执行版本、设备、配额、隔离方案和结果校验器，并验证与既有任务池共用的锁和实验归属。

[离线回归](../tests/test_execution.py)覆盖错配、并发争用、过期、重复投递、异常退出和回执恢复。使用 `python -I -B tests/run.py`，不连接远端。
