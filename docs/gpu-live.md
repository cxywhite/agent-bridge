# 按需查询和使用真实 GPU Pool

Windows 维护端使用已核验的配对访问单个 Linux 容器中的独立执行目录。现场设备清单、端点和执行记录都留在私有区。该路径不启动后台服务，不接管旧 GPU Pool v2 的队列，也不需要模型调用。仅在已登记的节点可用。

## 查询

以下命令使用示例节点 `east`。请替换成已核实的目标。

```powershell
python -I -B bridge.py --target east gpu-pool-status
```

每次查询只向节点请求一次实时采样，不读取用户任务详情，不建立 CUDA 上下文、签发许可、占用设备锁或创建排队任务。返回卡序号、已用与空闲显存、利用率和判断原因。一次查询只表示采样时的情况。

| 状态 | 解释 |
| --- | --- |
| `waiting_for_gpu` | 没有满足条件的卡。本次调用结束，无后台等待任务 |
| `device_busy` | 活动进程可见或利用率超过阈值 |
| `memory_in_use` | 即使容器看不到其他进程，应用显存仍超过空闲阈值 |
| `approval_required` | 发现候选设备，当前请求没有对应的节点授权。无任务参数的状态查询不会授予执行权 |
| `waiting_for_capacity` | 当前任务的 CPU 或内存容量不满足要求 |
| `candidate` | 单卡或单个已批准任务可进入后续核验，设备仍未预留 |

节点检查系统采样工具摘要、设备 UUID、次编号、设备节点及总显存。解析失败、设备变更或采样不完整均停止准入。设备必须没有可见活动进程、利用率在 0 至 5% 之间、应用已用显存不超过 512 MiB，且空闲显存够用。总量、已用、驱动保留及空闲显存须相符，允许 4 MiB 显示舍入误差。已知其他用户在用的设备仍然不可分配。进程列表、显存和利用率都无法单独证明设备归属。

## 受控执行路径

使用 [v2 单卡声明](gpu-planning.md)。`--pool` 从节点直接获取实时状态，仅支持一个目标、一项已登记任务。不要传入本地快照或附加目标。CPU 验收路径继续使用 [`--pilot`](gpu-execution.md)，两者互斥。普通 `gpu-plan` 仍使用本地快照。

```text
python -I -B bridge.py --target east gpu-plan --pool --queue job.json
```

当前只登记 `gpu-transfer-check`。它在完成全部授权和准入后，才会在单独的子进程中按 UUID 选择一张卡，核对实际可见的卡并用 4096 字节确定性数据进行一次主机和设备间的往返校验。输入只接受 `seed` 整数参数，范围为 0 至 2147483647。版本为 `transfer-1`、`cuda-driver-1`、`synthetic-1`、`none`，依次对应代码、环境、数据、模型。要求 1 核 CPU、1024 MiB 内存预算、2048 MiB 空闲显存、10 秒运行时间。CPU 亲和性、CPU 时间和墙钟时间在子进程内限制。内存和显存预算用于准入，不是硬件资源隔离保证。

**启动条件**包括已明确的计算授权、设备空闲及归属确认、节点端对具体任务和版本的登记、本机审核摘要与有效执行许可。任何一项不满足均不能启动。不要自动创建批准记录、重发未知结果或在空闲后自行开跑。

- 节点维护者按单项授权排他登记 `approvals/<operation_id>.json`，只允许当前维护用户访问。字段为 `operation_id`、`target`、`task_sha256`、`release_sha256` 和 `expires_at`。两个摘要分别对应完整任务对象与节点清单对象经 `execution.checksum` 规范编码的结果。截止时间不得晚于任务授权期限。业务消息和待执行任务均无权生成授权。
- 只有计划为 `planned` 且已经核对授权时，才能按原编号和审核摘要执行 `gpu-permit --pool` 与 `gpu-execute --pool`。两步使用同一份 `--queue`、`--operation-id`、`--approve-sha256`。重新检查不得延长声明的有效期。Windows 现场入口采用私有 `gpu-live` 账本，与 CPU 试点和旧委托分别存放。
- [节点处理器](../src/agent_bridge/scheduler/live.py)在执行前重新检查授权，复用[节点监督器](../src/agent_bridge/scheduler/execution.py)和 [Pool](../src/agent_bridge/scheduler/pool.py) 的设备锁、锁后复查及回执恢复机制。子进程启动前再次复核容量、设备和驱动。锁只协调本方共用同一锁目录的任务，不能抢占其他用户或排除外部调度竞争。
- 已产生执行意图的任务只能按原编号 `gpu-execution-status --pool --operation-id OP_UUID` 对账。未收到可靠退出证据时保持未知。此前保留的 CPU 试点记录需使用原来的 `--pilot` 域。

[控制面测试](../tests/test_live.py)采用合成状态和内存模拟的驱动接口。忙卡状态验收只覆盖实时采样、设备对应关系、禁止启动和不落执行记录。实际 CUDA 读写、端到端 GPU 执行、显卡锁的现场释放以及应用模型任务须分别验收。
