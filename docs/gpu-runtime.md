# 轻量调度器的运行接口与双采样预检

**已经登记真实设备池的 Windows 维护端可以直接用 `gpu-readiness` 做只读核验。** Python 运行接口供受信宿主显式组装。现有 CLI、队列、试点和真实设备池没有自动切换到新调度器。

## 只读发现资源查询能力

消息 `capabilities` 只说明消息通道能力。先用下面的命令分别检查两个目标在本机是否已登记可核验的 GPU 查询入口。默认不连接节点。

```powershell
python -I -B bridge.py --target east gpu-preflight --also-target west --gpu-count 2 --min-free-mib 8192
```

| 参数 | 来源与范围 |
| --- | --- |
| 无额外来源 | `local_binding`。核对本机配对和现有固定设备池端点，已登记时提示查询命令，设备数量仍为 `null` |
| `--snapshot <文件>` | `configured_observer`。只读本机 Observer v1 或 Router v1 快照，并按登记的节点名匹配。沿用快照时钟与过期时间，不读取进程详情作为输出 |
| `--observe` | `approved_maintenance_receipt`。仅限已授权的维护端，每次调用最多并发查询 4 个不同节点，各自做双采样。节点回执生成时间 `sampled_at` 使用节点时钟，`valid_until` 使用客户端时钟，单位均为 Unix 秒。每个节点从实际发起查询起算 5 秒，汇总时再次检查有效性 |

在线预检先核对全部绑定，跳过未配置或绑定重复的目标，按请求顺序汇总。有效回执中，`query_ms` 是本节点连接、采样和校验耗时，`wait_for_batch_ms` 是完成后等到整批汇总的时间。慢节点仍可能使早先的观察过期。此时保留耗时，返回 `unknown/expired`，设备数、候选数和成组可用性均为 `null`。

需要尽早看到每台机器的结果时，可在获准的在线预检中加 `--as-ready`。默认单个 JSON 回执保持不变。启用后逐行读取 JSON，先按完成顺序输出 `bridge-preflight-event/1` 摘要，最后一行仍是按请求顺序排列的 `bridge-gpu-preflight/1`。事件发出时和整批结束时分别检查时效。每条都只用于观察，不能当作启动许可。只读端点使用独立的 `approved_inspection` 单次观测，候选数始终为 null。

```powershell
python -I -B bridge.py --target east gpu-preflight --also-target west --also-target north --also-target south --observe --as-ready
```

查看 `expired_during` 判断原因。值为 `query` 表示本次查询已耗尽有效期，`batch_wait` 表示等待汇总时过期，`wall_clock` 表示客户端系统时间先于单调计时达到截止点。需要最新状态时可只对目标节点重新做只读预检。预检不会自动重查或投递实验，实际启动前仍须独立核验设备和授权。

两种显式来源互斥，均要求对应目标有本机固定端点。`role` 标明本次使用的本机读取或维护查询方式，不授予任何权限。未核实业务 Agent 的设备视图时，不能用维护端结果推断该 Agent 可见或能提交任务。未登记入口、读取失败和过期都不会自动切换来源。

- `supported` 表示已核实对应能力。默认离线时 `reason=not_sampled`。采样成功时，`inventory` 只统计该视图可见的设备，`candidates` 按每卡门槛统计，`group_available` 判断单个节点能否凑齐本次请求。
- `not_configured` 表示缺少相应登记，`forbidden` 表示收到明确访问拒绝，`unobservable` 表示当前视图或遥测无法提供有效观察，`unknown` 表示绑定、时效等信息不足。个别目标失败时保留其他目标的结果。
- 容器空视图的设备数为 `null`。有效主机快照明确列出零台设备时为 0。已观察到设备但全部忙时，设备数大于 0 且候选数为 0。预检没有执行权限，`can_submit` 始终为 `false`，不会签发许可、预留设备或初始化 CUDA。

## 看两次采样之间有没有变化

先核对本机配对、已有任务和查询授权。下例在项目根目录执行，`east` 和 `west` 代表两个单独登记的目标。每台机器都要有两张符合条件的卡才会给出本机双卡候选。两个节点各一张无法组成这类任务。

```powershell
python -I -B bridge.py --target east gpu-readiness --also-target west --gpu-count 2 --min-free-mib 8192
```

[查询入口](../src/agent_bridge/scheduler/readiness.py)先离线核对所有目标和容器绑定。随后按参数顺序经过[维护通道](../src/agent_bridge/scheduler/dispatch.py)，在每个容器内调用两次已部署的 [capacity](../src/agent_bridge/scheduler/live.py)，中间等待 0.25 秒。只使用固定清单顺序返回的卡序号和汇总量。索引顺序改变、重复设备、目标错配或异常回执都会终止本次核验。

| 返回字段 | 如何理解 |
| --- | --- |
| `observed` 与 `devices` | 两次都满足每卡门槛的序号，以及第二次采样的汇总。两点之间的连续状态未知 |
| `observed_group` | 数量充足时列出一组候选。空组表示 `waiting_for_gpu`，有候选时仍为 `approval_required` |
| `elapsed_ms` | 维护端本次单节点查询耗时，包含连接和复核。各节点采样时间不同 |
| `remote_minus_receive_ms` | 远端生成回执的时间减本机接收时间，含通信影响。不能用它直接校时或判断跨机进程先后 |
| `runnable`、`permit_issued`、`reservation`、`submitted`、`automatic_retry` | 均为 `false`。命令退出后没有后台任务 |

默认查一张卡，每卡至少 2048 MiB。沿用[真实设备池](gpu-live.md)的忙闲、显存、设备身份和授权检查。预检不会建立 CUDA 上下文，也不会把以前的空闲结果当成启动凭据。

## 组装独立的调度域

[Domain](../src/agent_bridge/scheduler/domain.py) 由单一协调器串行驱动。受信宿主负责认证、实现处理器、发送容量通知、限制系统资源、等待进程退出和回收准备缓存。下表按组装顺序列出依赖。完整隔离示例见[节点夹具](../tests/test_runtime.py)和[双节点测试](../tests/test_domain.py)。

| 组件 | 宿主提供的输入和约束 |
| --- | --- |
| `coordinator.Queue` | 独立目录内的 v2 逻辑任务，已登记目标和节点身份。父目录含旧版执行账本时停止。不要让多个调度域处理同一实验 |
| [Registration、Authority、Gate](../src/agent_bridge/scheduler/attempts.py) | 审核后的完整任务摘要、卡数、允许尝试次数和可选固定目标。唯一协调账本、各节点消费账本分别使用独立持久私有目录，绑定不能随重启变化 |
| [Handler、ReadyCache](../src/agent_bridge/scheduler/runtime.py) | 本地可信授权检查、仅 CPU 的准备上下文和同步 Worker。缓存按声明的 CPU、主存与 TTL 控制，宿主另限带宽和实际开销 |
| `LocalNode` | 提供 `node_id`、目标对应的 Gate、处理器表、设备登记、共用锁目录、可信采样和容量检查。跨主机提供可信的 `clock_bounds`，单位秒，表示协调机时间减节点时间的上下界。未知时返回 `None`。默认零偏差仅适用于同钟进程 |
| [Evidence](../src/agent_bridge/scheduler/progress.py) | 为每个节点使用单独私有目录，明确累计字节和文件上限。Linux 受限进程适配要求配置持久证据。其他处理器未注入时进度仅在内存，仍有许可和结果账本 |
| `Domain(queue, authority, nodes, policies, inbox=...)` | 节点表按目标索引，策略表按逻辑任务编号索引。可选诊断收件箱由独立循环处理 |

```python
# 所有对象已由受信宿主创建并核验。每个 capacity 事件至多启动一组。
events = [("queued", ()), ("tick", ()), ("capacity", ("west", "east"))]
for result in service.serve(events):
    report(result)
```

`prepare` 在排队期复查授权，按预算保留准备结果。容量事件先核对依赖、队龄、已登记版本和可用性。三分钟内见过忙的设备在其他条件可行时靠后选择，只有这张卡空闲时无需固定等三分钟。节点按 UUID 顺序尝试整组锁定，随后复查整组。任何成员不满足条件就释放本方已取得的锁。锁只约束使用同一目录的本方程序。

默认每项任务只保留一份准备结果。受信宿主确认各自有独立读取预算时，可以在构造 `Domain` 时传入 `preparation_sources`，将目标映射到已核实的存储来源标识。同一来源仅保留一份，来源未知时按可能共享处理。只有明确允许多份准备才应区分来源。调用 `prepare(available)` 可优先在收到容量通知的节点准备，再考虑有效缓存和近期耗时。已准备的节点失去资格时，重新发出准备事件。

`queued` 在入队时进行准备，目标列表为空时不会调度。传入目标时还会检查一次这些目标的容量。宿主在空闲期定期发送 `tick` 回收失效项，退出时调用各节点的 `cache.close()`。使用事件驱动的检查，没有独立的回收线程。命中不会延长 TTL。相同操作只在处理器、任务摘要、文件身份、授权和预算均有效时复用。失去主存余量、挂起、过期或撤销后释放，恢复后发送新的准备事件。仅设备竞争失败时可在 TTL 内保留，同一操作的下一次尝试仍由协调器确认。

每个节点最多保留 32 个按任务和版本区分的准备耗时估计，新测量和上次估计各占一半。仅在全部候选都有 5 分钟内的估计且节省至少 100 毫秒和 10% 时调整候选顺序。其他情况按通知顺序选择。协调器持久裁决后仅一个节点可消费许可。固定节点策略限制目标，另行明确 `offline=True` 才允许在该节点预先确认许可后离线消费。没有自动离线改派。启动窗口最长 90 秒，时钟不确定区间必须整体满足许可和剩余运行预算。

`Handler.run(prepared, devices, trace)` 从初始化开始持锁，等所有本方成员退出才返回按卡排列的退出码元组。处理器自行保证按 UUID 绑定、实际启动同步、健康检查、时间上限和子进程退出。外部负载变化只记录观察结果。当前回调同步阻塞，单个循环会等本次运行完成，无法作为多个并发远程 Worker 的守护服务。

[Linux 执行进程与 Ouro 固定前向校验](gpu-worker.md)说明如何按任务限制设备 UUID、核对 Linux 子进程回执和只读验证模型文件头。启用 `guarded` 的处理器还会收到一个启动前检查函数，父进程和子进程分别复核许可及设备范围。

## 失败恢复和多卡保护

- 无设备或准备不足时继续等待。取得许可后被拒绝，只有原节点确认未启动并释放，且注册策略还允许下一代，才保留队龄并退避 1 至 60 秒。默认仅允许一次尝试，最多 128 次。已退出的失败另需 `retry_failed=True`，宿主负责检查恢复点和副作用。
- `reconcile` 时先用 `service.reconcile(op)` 查询原节点。只有在明确要撤回尚未消费的原许可时，才用 `service.release_unstarted(op, attempt_id)`。消费和释放争用同一排他记录。记录缺损、已消费但无退出证据、失联都不能靠到期重发。关注 `service.reconcile_required` 中无法重放的任务。单项受阻时它的依赖继续等待。
- 已准备且硬件可满足的多卡任务被本方小任务越过时，计入 `Backfill`。默认沿用评审示例，三次后保护 60 秒，只限制有资源交集的后续本方任务。窗口在内存，重启后重计。尚无生产阈值或完成时间保证。
- 时间线按设备摘要保存单调时间、墙钟和事件顺序。受信处理器通过 `trace.worker` 记录本方 PID 和创建时间，通过 `trace(uuid, step)` 记录首次分配、首次实际工作等，用 `trace.observe` 提交可归属的外部变化。缺失或区间重叠时先后未知。进程异常中断可能只有起始记录，不能据此推断退出。
- 保留最近 32 个内存观察点。每次预留 64 KiB 和两个文件，默认每个证据目录按 UTC 启动日预留 8 MiB，最多 4096 个槽位，并受配置的累计上限约束。到限暂停该节点新准入，保留旧记录。这是进度证据的逻辑预算，其他账本和实际磁盘余量由宿主分别监控。

## 共享知识、诊断和会诊

[Knowledge](../src/agent_bridge/scheduler/knowledge.py) 只使用固定摘要的已安装 `knowledge.pyz shared`。受信配置提供共享范围、来源修订和环境核验回调。检索参数只有脱敏问题和提示词，5 秒超时，响应验收上限 2048 字节。没有个人库回退。读者实现必须遵守输出上限，适配器在进程返回后校验。

`search`、`read`、`check` 只提供参考。经核验的来源与完整修订映射到原条目 UUID 后，才能关联采用反馈。`propose`、`feedback` 和 `report_failure` 将脱敏候选排他写入独立有界的本地 Outbox，默认 1024 项。相同修订和数据类别下三项独立成功任务且无反例时，`suggest_rule` 仅建议评审。没有自动发布、跨节点同步或规则执行。

[Advisor](../src/agent_bridge/scheduler/advisor.py) 在独立调用 `Inbox.drain_one()` 时才处理诊断。已知情形直接走规则。未知异常按范围、版本、阶段、签名和五分钟窗口去重，先检索共享知识。默认每任务最多两次模型请求、4096 Token，每次预留 1024，服务端超额按更高值计入后续预算。回执未知按原请求核对，同一故障不会因窗口滚动自动重发。

`BridgeProvider(model, send)` 组装现有结构化消息。由宿主注入绑定该模型和权限范围的发送函数，接收稳定操作编号、契约和预算，返回结构化答复字节及可信服务端用量。只有明确允许升级且初诊建议复核时，`Consultation` 才请求 Codex。动作码只供排查。此模块没有配置线上模型、自动发送通道或知识写权限。

## 回归验证

用 `python -I -B tests/run.py` 运行合成夹具。主要用例包括[许可互斥](../tests/test_attempts.py)、[进度证据](../tests/test_progress.py)、[只读预检](../tests/test_readiness.py)、[知识修订](../tests/test_knowledge.py)、[诊断预算](../tests/test_advisor.py)和[会诊隔离](../tests/test_consultation.py)。现场查询、真实计算、生产诊断费用和常驻服务的资源开销分别验收。
