# 资源观测与检查结果

Windows 统一入口提供 gpu-inspect，在已部署并核验的独立批次内读取 GPU、容器资源及模型元数据。用原批次和摘要调用，命令会核对固定容器身份、部署文件和本次随机标识。请求不签发执行许可或预留设备。

```powershell
python -I -B bridge.py --target 152 gpu-inspect --batch $batch --approve-sha256 $pin --collection models --model-name Ouro-1.4B --headers
python -I -B bridge.py --target 153 gpu-inspect --batch $batch --approve-sha256 $pin --collection loop_transformer_model --model-name Ouro-1.4B --headers
```

省略模型参数仅查资源。--kv-relative 可指定 /root/myshare 下已存在的相对路径，只读核验存储来源。目录类别固定，模型名限单层。链接路径继续遵守当前保护，无法支持时返回检查失败原因。日常不把批次目录当作自由代码入口。

gpu-preflight 可显式选择同一个只读批次，逐节点并发查询。没有已登记的维护端点时返回 not_configured，不自动尝试别的通道。

```powershell
python -I -B bridge.py --target 152 gpu-preflight --also-target 153 --observe --inspection-batch $batch --inspection-sha256 $pin
```

这类单次采样只提供资源事实，候选组数量仍为 null。实际多卡准入继续走已授权执行器的整组复查。gpu-inspect 的 sample_age_upper_ms 从客户端发起本次查询起算，fresh_for_decision 超过五秒即为 false。gpu-preflight 汇总时还会计入等待其他节点的时间。sampled_clock=node 和 valid_clock=client 明确采样与有效期所属的时钟，不能直接比较两台机器的绝对时间。连接关闭、超时和明确的保护拒绝保留受控原因码，未知错误不转发原始异常文本。

### 新节点先接入只读观测

维护端可为一个已配对目标单独登记 `inspection_only` 端点，绑定固定容器、独立观测目录、源码清单、批次与摘要。部署目录仅含检查模块及依赖，按需调用，不启动常驻进程。日常查询先离线核对目标，获得观测授权后再加 `--observe`。

```powershell
python -I -B bridge.py --target demo gpu-preflight
python -I -B bridge.py --target demo gpu-preflight --observe
```

离线结果为 `reason=inspection_only_endpoint` 和 `query=gpu-inspect` 时，在线查询自动使用该节点已登记的只读批次。显式提供的批次、摘要必须与登记一致。多个目标有不同批次时不要把某个节点的摘要套用到整组。查询模型仍用上方显式指定批次和摘要的 `gpu-inspect`，只读核验登记的挂载。

检查 `gpu.state`、`gpu.reason`、`resources.admission.state` 和时效。只读端点还返回 `gpu.device_view`，分别列出控制设备和编号 0 至 31 内可见的字符设备数量。只查文件类型，无法核实时为 null。设备文件存在不能证明驱动可通信，`driver_unavailable` 也不能单独证明宿主驱动损坏。即使驱动可用、预算已核实，`candidates` 和 `group_available` 仍为 null，`can_submit` 为 false。只读端点拒绝试验、权重准备、执行和快照替代。启用模型执行需另行验收模型兼容性、资源预算、整组复查及许可对账。

| 结果 | 应用范围 |
| --- | --- |
| gpu | 固定 nvidia-smi 查询，五秒时限、stdout 和 stderr 各 64 KiB 上限。明确返回驱动失败、权限阻止、超时或不可核验。设备标识脱敏，不输出其他用户进程信息 |
| resources.memory | 实际进程 cgroup 与可见祖先的余量。有限、可见范围无限、未知分开报告。系统可见内存另列，不能冒充容器额度 |
| resources.cpu | affinity 与 quota 分列，不把逻辑 CPU 总数当作可用核数 |
| model.checks | 目录、配置、索引、非空分片、文件头布局分别判断。权重内容与实际加载始终单列 |
| storage | 模型、KV 和结果目录分别给出文件系统、共享来源脱敏标识。ext4 不证明 SSD，来源相同不证明内容相同 |
| progress | 固定探针实际阶段与已检查数。有界事件可能合并，latest 保留最后事实 |

模型读取累计上限 8 MiB，单个权重头最多 1 MiB，分片最多 512 个。只读取配置、索引和请求的文件头，不导入模型代码或读取完整权重。预算耗尽返回 partial，已完成检查保留。未知格式、权限拒绝和文件缺失分别表达。

节点内 `inventory.Loader` 绑定准备记录、目录、节点、容器、挂载及版本。加载前复读配置和索引，核对清单中的分片属性。分片逐个打开，读前、读后检查文件描述符和原路径的设备、文件号、大小与修改时间。Linux 还检查变更时间。Windows 的路径与句柄可能返回含义不同的 ctime，因此不比较该字段。缓存进入启动流程时再次检查元数据。复核失败会释放缓存并在消费许可前返回 `not_started`。

`gpu-inspect` 的 `model.loader` 只验证打开与复核，读取量计入上述预算。登记的 Ouro 处理器会在正常准备时边读入主存边计算完整摘要，原有张量布局检查继续有效。单独验证该步骤用 [CPU 主存准备模式](gpu-worker.md#独立批次的短时验收)。新增模型仍需登记自己的格式校验、版本和执行器。

### 独立的 CPU 算子验证

[cpu_check](../src/agent_bridge/scheduler/cpu_check.py) 供已获准的隔离短测使用。它不注册执行端点，也不在日常 `gpu-inspect` 中导入 PyTorch。维护端先核对容器、挂载、资源、框架版本和 Qwen3.5-9B 的配置、索引、所有文件头，再用绑定的 Loader 读取四行 BF16 嵌入，共 32 KiB。复查文件身份后可以复用进程内数据。

测试用 PyTorch 在 CPU 上执行嵌入查找和无权重 RMS 归一化，独立标量计算核对 16,384 个结果。通过仅代表这些行可读取、这些 CPU 算子在指定版本下符合参考结果。整份权重、完整架构、GPU 推理及 vLLM 兼容性需要单独验证。动态库占用的虚拟地址空间与实际驻留内存分别记录，不能根据映射大小推算主存余量。

### 容器内存准入

读 `resources.admission`。维护入口在同一条已认证的连接内核对容器完整身份、实际内存控制器、可见祖先和 Docker 限额。容器内的 `unlimited_visible` 只描述当前视图。维护端必须核对宿主视图下的完整层级，容器内再结合 CPU 配额、亲和性、最新系统余量和可见 cgroup 复查。任务正文和 Agent 报告不能提供预算。

当前短任务最多按单核、4 GiB 准入。取 8 GiB、系统可用内存一半、各层硬限制和节流线剩余额度中的最小值，要求至少覆盖任务申报值的两倍。任一有限约束使宿主证据最多有效 5 秒，完整层级无限时最多 60 秒。实际选节点仍按 5 秒采样窗口判断，过期、身份不符或数据不足时停止该次准入。预算只用于决定能否尝试，无法保证后续物理容量。`cpu_trial` 和 `ouro` 只表示该类任务的主存及 CPU 检查，不能据此推断 GPU 空闲、任务获批或资源已经预留。

### 旧配对上的逐项检查与进度

已登记观察器的 Windows 配对可在新文本委托或续接时显式使用 `--checks`。标识以逗号分隔，最多 32 项。保持原来的会话、身份、外层请求、用量统计和产物通道。每个操作在本机私有目录仅新建一份标识与配对摘要记录。使用现有编号查询无需重新指定检查项。

```powershell
# 提交前先查询本聊天的任务历史。仅在已获准的新委托上分配新编号。
python -I -B $bridge --target $node tasks --context $env:CODEX_THREAD_ID --project $project --task $task
python -I -B $bridge --target $node ask --project $project --task $task --operation-id $op --checks config,shard --text $objective
python -I -B $bridge --target $node wait --operation-id $op --timeout 3 --observe-progress
python -I -B $bridge --target $node wait --operation-id $op --timeout 3 --observe-progress --after-seq $previousSeq
```

* 先看 `status`、`task_result.state`，再读 `check_result.state`、`check_result.incomplete` 和 `task_result.checks`。兼容模式用 `outcome_1_summary` 标明来源，保留原摘要，另给出 `check_summary`。缺项、重复或格式不合约会得到 `unclassified`。检查内容仍是 Agent 自报，未独立验证，时间未知时返回 null。
* `--observe-progress` 在这次等待返回后单次读取原操作的接收标记。短等待可看到 `process_started`、`session_opened`、`process_finished`、`reply_recorded` 及节点时间。连接状态来自本机 broker，`event_advanced` 只与调用者提供的原操作上次序号比较。没有心跳或逐项计数的证据时留空。读取失败保留原终态和原因码。额外查询耗时不计入原等待时限。
* 这条兼容通道没有改变原接收器的能力声明。`--task-file` 要求的原生版本仍按实际协商处理。没有启用回调的旧服务不会主动推送进度。

### 接入异常

固定维护入口把容器身份校验与执行放进同一条 SSH 连接。明确的 `ssh_maxstartups` 表示握手前并发限制。只读请求在两秒内遇到明确的握手关闭、跳板转发失败或并发拒绝且没有收到结果时，退避一次再查。并发拒绝的退避为 1.1 至 1.8 秒。身份错误不重试。写入和启动不重发，结果未知时按原编号对账。不会保存 SSH 调试原文。

### 原生协议与版本切换

结构化业务结果保持 windows-worker-envelope/2 外层，通过 response_formats 协商 structured-outcome/2。支持者才能请求原生 checks。旧接收器及未声明能力的节点继续 /1。Agent 提供的检查均标为 agent_reported、verified=false，校验程序按具体实验需求和新鲜度决定是否就绪。不得修改已投递操作的格式或换号补发。

[配对接收器候选](../src/agent_bridge/protocol/paired_receiver.py)由已有引擎和受信标记读取器构造。旧格式继续走原处理器。新格式沿用原运行器、输入校验、用量回执和事件类型，用查询返回阶段信息，避免旧版将进度写进任务状态。独立测试使用隔离账本，不接管活动服务。实际切换须满足[逐路线切换条件](release.md#按方向逐条切换)，并且 Windows 适配器也能发出新契约。

协议实现已支持独立进度事件和带回调的执行器，心跳与业务进度分别显示。每操作最多 64 条进度，每秒最多一条，在事件序号分配前合并。达到上限后保留终态。旧 DSH 接收服务若未启用回调，wait 仍可能显示 progress=unknown。源代码支持、独立批次测试通过和常驻服务已切换需要分别核验。

所有命令只在本轮对应授权范围内使用。原编号对账和 gpu-completion 保持现有语义。部署与回归记录留本机私有验收区，避免将实时设备信息和模型目录纳入公开报告。
