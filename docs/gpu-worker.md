# Linux 执行进程与 Ouro 推理

**Windows 维护端可以按需检查 Linux 子进程和模型文件头。** 两个检查入口都不会申请 GPU、登记业务任务或修改部署。Ouro 执行处理器由受信 Linux 宿主单独组装，现有 `gpu-execute --pool` 仍只接收原有登记任务。

## 一条命令执行已登记的推理

Windows 统一入口提供 `gpu-llm`。当前模型为 Ouro-1.4B，支持固定前向校验和给定输入 token 后预测下一个 token。每次只做一次前向，单卡或同节点双卡，最长 45 秒。没有常驻服务、跨机分片或任意脚本执行。

**调用方**先确认本次任务、节点范围和审批。使用维护者交付的首选节点、批次、审核摘要及原操作编号。以下 PowerShell 变量须来自同一份审核记录。在项目根目录执行，其他工作目录请将 `bridge.py` 换为统一入口绝对路径。

```powershell
python -I -B bridge.py --target $preferred gpu-llm --batch $batch --review-sha256 $review --operation-id $operation
```

连接中断或结果未知时，保留首选节点和全部参数，追加 `--status` 对账。程序读取本机意图，自动查询实际执行节点。已有意图时重复原命令也只查询。仅有入队记录时，`--status` 离线返回 `queued` 或 `review_expired` 及累计等待时间，无记录时返回错误。查询不会发起实验。

| 回执 | 处理 |
| --- | --- |
| `waiting_for_gpu` | 本次没有许可和投递。检查 `observed`，空数组表示没有候选，`null` 和 `expired_targets` 表示样本过期。无后台轮询，需要时在授权有效期内使用同一编号重新检查 |
| `waiting_for_capacity` | 没有节点通过当前 CPU、内存和证据时效检查。查看 `admission` 和 `expired_targets`，未发执行许可 |
| `completed` 且 `acknowledged=true` | 核对实际 `target`、`cards`、各卡退出码和结果摘要。预测任务还返回 `next_token_id`，需要用对应模型的分词器解释 |
| `not_started`、`failed` 或 `reconcile` | 保留原编号、原因和证据。先按原号对账，禁止改号重发 |

**维护者**先按[独立批次验收](#独立批次的短时验收)完成各目标的 `stage` 与 `tests`。私有审核表在既有 `batch`、`pin`、`nodes`、`profile`、`until` 之外加入 `jobs`，以全新操作 UUID 为键，核验整份表的规范摘要。以下为单条声明示例。

```json
{"task":"ouro-next-token","model":"Ouro-1.4B","targets":["east","west"],"cards":1,"input_ids":[0,42,314,152]}
```

首选执行目标必须排在第一位。每项任务的 `targets` 只列有权执行该模型的节点。审核表可另设顶层 `observers`，将只读目标映射到维护端预先核验的端点与容器摘要 `attempts.checksum((cfg, cid))`。两类目标互斥，合计最多四台。只读端点不会出现在许可中，不能补齐另一台的双卡需求。

核对本机绑定后，每个执行节点独立完成批次复核和采样。决策最多等 9 秒，已有合格整组时只再等最多 150 毫秒比较接近同时返回的候选。超过 5 秒的观察不参与选卡。普通连接超时仅排除该目标。对账时检查 `decision.unavailable`、`decision.observers` 和 `decision.estimates_ms`。其中 `deadline` 和 `pending` 表示裁决时未取得结果，不能推断设备忙。只读请求可能稍后结束，不能触发第二次启动。

同一编号在投递前保留 `queued_at_ns`，重复检查时按最初入队时间计算 `waited_ms`。等待时间包含发现和核验开销。节点读取权重、重新采样、整组加锁并复核后才能执行。每节点每批次各卡数最多执行一次，保留意图、证据和结果。

### 限时等待与提前准备

在原 `gpu-llm` 命令追加 `--wait-seconds 90` 可让调用进程限时复查。默认 0，最多 180 秒。只有同一编号明确返回等待、未发许可且未提交时，才按 5、10、20、40、60 秒间隔继续复查。包含首次在内最多六次，下一轮超出预算就提前返回，已开始的核验或运行按自身时限结束。每轮重读审核表、授权有效期和本地意图。查询、异常、已有投递、执行失败和未启动回执均立即结束循环。`admission_checks` 表示本次检查次数。此选项与 `--status` 互斥，不开启后台服务。

在已审核的单条任务声明中加入 `"queue_seconds":5` 即可启用。可选范围为 1 至 15 整秒，缺省时沿用原先无卡不投递的行为。没有空闲整组时，仅可选择主存预算充足、具备足够数量合适设备的已核验节点。此时会固定一个执行节点并签发单次许可。在主存中校验权重，不申请显存。准备后在剩余时间内等卡，每隔约半秒复查，候选整组再间隔 250 毫秒复采。准备、等待与执行共用 45 秒上限。等待耗尽会留下 `not_started` 回执，本批次该次投递已经使用，不自动重发。

短测 `gpu-trial --mode prepare` 会验证同一进程内加载一次、复查复用一次、最后释放。它不向后续命令传递内存。若各候选节点都有同批次、相同权重、目录类别及框架版本的合格记录，最近 5 分钟内的实测准备耗时才可用于排序。至少快 100 毫秒且节约达到 10% 才调整首选顺序。任何一端缺资料时沿用声明顺序。

### 读取计时

若仅 CPU 的 `prepare` 遇到连接拒绝，先用原批次 `status` 对账。存在准备意图或结果时不得重发。只有原本机意图已超过 105 秒、完整清单确认仅有批次与测试记录且尚无任何准备意图时，才可在原命令上明确附加 `--confirm-unstarted-prepare <inventory 摘要>`。入口按原编号再次核对清单，加载前仍需排他新建远端意图。此选项不适用于 GPU 实验。

查看回执的 `timings`。按 4 MiB 分块原位读入，最多有一块按序计算 SHA-256，同时读取下一块。校验线程退出后才允许启动子进程。所有毫秒值都来自本节点。

| 字段 | 含义 |
| --- | --- |
| `prepare_ms`、`cpu_ms` | 处理器准备的墙钟时间与进程 CPU 时间，不含等卡和推理 |
| `driver_ms`、`inventory_ms`、`header_ms`、`allocation_ms` | 驱动校验、目录检查、文件头及身份核验、分配内存 |
| `pipeline_ms`、`read_ms`、`hash_ms` | 正文读入与校验总时间、读取时间、哈希墙钟时间。后二者可能重叠，不能相加估算总耗时 |
| `hash_wait_ms`、`hash_cpu_ms` | 主线程等校验完成的时间、校验线程实际消耗的 CPU 时间 |
| `thread_rechecks`、`thread_settle_ms` | 线程结束后的额外单线程复查次数与耗时。最多等待 40 次，每次 5 毫秒，仍有多个线程时拒绝继续 |
| `storage_read_bytes`、`body_bytes` | Linux 进程 I/O 计数增量和权重正文长度。计数不可用时为 null，不能据此直接断定存储介质 |
| `reuse_ms`、`device_wait_ms` | 分别在 CPU 短测和真实推理流程中记录复查复用、等卡及采样开销 |

新版 Ouro 执行回执的 `startup_ms` 从节点启动记录开始累计，取首张逻辑卡上的进程与设备事件。相邻时间戳之差才是阶段耗时。旧批次没有这些字段时保留原回执，未测项不能按零计算。双卡逐卡证据见 `status` 的 `proofs` 中的 `steps_ms`。

`worker_rss_kib` 是 Linux 子进程峰值驻留内存，可能包含共享的主存页。`torch_peak_bytes` 是按大小排序的逐卡 PyTorch 分配峰值，未包含全部驱动和第三方显存。首次计算耗时包含算子计算和同步，不能直接当作即时编译耗时。没有独立编译证据时，保留禁用 CUDA 磁盘缓存的设置。

| 时间区间 | 解释 |
| --- | --- |
| 启动记录至 `import_start` | 许可提交、创建子进程、进程准备及输入复查 |
| `import_start` 至 `torch_loaded` | 导入 PyTorch 和 functional |
| `torch_loaded` 至 `driver_verified` | 框架版本与初始化状态核对、初始化驱动、核对设备 UUID |
| `driver_verified` 至 `cuda_ready` | PyTorch 运行设置、设备能力、显存和分配器限额核验 |
| `cuda_ready` 至 `weights_ready` | 包含首组复制完成标记 `allocated`。权重复制后按设备同步，双卡存在互相等待 |
| `weights_ready` 至 `block_entered` | 位置编码、掩码和嵌入计算的准备与提交 |
| `block_entered` 至 `first_work` | 进入首层到首层结束并同步，含尚未完成的异步工作 |

只合并文件中连续、同一目标设备、相对偏移对齐 256 字节的 BF16 张量。每组最多 128 MiB，超过上限的单张量独立传输。各组直接从已校验的主存缓冲区复制到 GPU，再由视图还原各张量。不会额外拼接整份权重。合并减少复制调用次数，效果需结合实际布局、耗时和显存峰值验证。

`ouro-next-token` 接受 1 至 32 个已审核的整数 ID，范围为 0 至 49151，返回末位分数最大的 token。其 `result_sha256` 绑定任务与输出 token。上例的固定输入还会比对独立的完整 logits 摘要，成功时 `reference_verified=true`。其他输入无精度基准，返回 `false`。选择 `ouro-forward-check` 时省略 `input_ids`，返回固定输入的 logits 摘要。两者都拒绝额外的路径、代码和命令字段。审核摘要只用于校验内容，不会授予操作权限。

## 按原操作核对交付

在 Windows 统一入口查已登记的 `gpu-llm` 或 `gpu-trial` 操作，保留首选节点、原批次、审核摘要和操作编号。程序从本机意图找出实际执行节点。默认只读本机，加入 `--observe` 只补查该节点的批次目录，不启动、撤销或确认任务。无需重新取得执行许可。历史专用脚本若没有相应的 Bridge 账本，不能凭其输出推定已核验。

```powershell
$original = @('--batch', $batch, '--review-sha256', $review, '--operation-id', $operation)
python -I -B bridge.py --target $preferred gpu-completion @original
python -I -B bridge.py --target $preferred gpu-completion @original --observe
```

| 字段 | 如何处理 |
| --- | --- |
| `execution` | 读取原许可的确认记录。没有可验证回执时为 `unknown`，使用原操作查询或对账 |
| `resource_release` | 只有匹配原许可且明确记录 `released=true` 的回执才能证明已释放 |
| `artifacts` | 仅覆盖指定传输清单。分别报告预期、已收到、已校验、缺少和内容冲突的文件数。没有清单时数量为 `null` |
| `inventory` | 覆盖整个远端批次。当前读回成功才显示 `complete` 和总量。超时为 `unavailable`，历史核验时间从本机已保存且带 `verified_at` 的同批次状态回执读取，缺失为 `null`。命令本身不保存缓存 |
| `next_action` | 仅处理缺口。`check_original_inventory` 只补盘点，`check_original_transfer` 查原传输，`resume_original_download` 使用原接收参数续传。冲突时保留原件检查 |

例如已经校验 53 个文件，随后握手超时，摘要仍可同时显示 `execution.state=completed`、`resource_release.state=verified`、`artifacts.verified=53`、`inventory.state=unavailable`、`inventory.stage=ssh_banner` 和 `inventory.code=timeout`。对外反馈只摘录必要阶段、错误码和脱敏计数。

### 显式取回和续传

仅用于实际执行节点已有的已核验 v2 传输。先用该节点的 `transfer-status --transfer-id` 核对原传输，确认清单属于本次任务、来源可信且目的地获准。以下命令使用同一个 `$original`，首次指定白名单下的新目录，父目录须已存在。传输编号与操作的关联由调用方明确指定，文件摘要验证不能证明文件的业务归属。

```powershell
python -I -B bridge.py --target $preferred gpu-receive @original --transfer-id $transfer --manifest-sha256 $manifest --destination $destination
python -I -B bridge.py --target $preferred gpu-completion @original --transfer-id $transfer --observe
```

断线后先核对原传输，再用相同参数调用 `gpu-receive`。每个文件在内存中按块核验，校验整文件后排他写入并读回。中断文件从文件开头重取，已校验文件不重复传。内容冲突时原件保留。版本变更须另行核对新清单、新传输编号和新目录。

盘点上限为 4096 个文件、单文件 1 MiB、总计 8 MiB，超限返回 `partial/inventory_limit`。按 `use_bounded_transfer` 提示，把获准交付的文件分到独立受限清单中，每个传输编号单独查询。每份最多 1000 个文件、清单 512 KiB、单文件 16 MiB、总计 64 MiB，同时遵守配对原有限额。子集校验不能替代全目录盘点。

## 现场检查

仅在已获准的目标使用。先核对本机配对和任务历史。下例以 `east` 为示例目标。确认目录对应关系后再选 `models` 或 `loop_transformer_model`。检查不接受其他目录或任意路径。

```powershell
python -I -B bridge.py --target east gpu-worker-check
python -I -B bridge.py --target east gpu-ouro-header --collection models
```

两项检查复用[现有维护入口](../src/agent_bridge/scheduler/dispatch.py)的容器摘要、非挂载执行目录、发布清单和文件检查。程序通过固定命令在容器内一次性执行。请求中没有脚本或模型代码。响应丢失时不自动重发。

| 检查 | 验收内容 | 结果适用范围 |
| --- | --- | --- |
| [gpu-worker-check](../src/agent_bridge/scheduler/worker_check.py) | 顺序创建三个 CPU 子进程。各继承两把匿名内存文件锁。父进程关闭自己的原始描述符后，通过独立描述符确认锁仍被持有。等待对应 PID 退出并重新取得两把锁 | 三次预期退出码依次为 0、17、−14，最后一项为子进程定时器触发 SIGALRM。检查只验证 Linux 机制，不进入业务 Worker |
| [gpu-ouro-header](../src/agent_bridge/scheduler/ouro_check.py) | 在只读业务挂载中只取 8 字节前缀和最多 128 KiB 头部。核对 BF16、完整名称与形状摘要、偏移、文件长度和目标身份 | `layout_verified=true` 表示张量布局吻合。权重主体仍需在准备阶段完整核验，检查返回 `weights_verified=false` |

CPU 检查每个子进程限单核、1 CPU 秒、128 MiB 地址空间，并设置 3 秒闹钟。用例只读写匿名管道和内存锁。结果给出子进程 CPU 时间之和、单个子进程最高 RSS、三项合计耗时和执行目录所在文件系统可用空间。它们不包含常驻调度器及 SSH 的完整开销。

## 受信宿主怎样接入

参见[运行接口](gpu-runtime.md)与[双节点隔离示例](../tests/test_domain.py)。处理器面向一次固定输入的一卡或同节点双卡前向，采用单进程分层计算。没有远端自动注册或跨主机模型分片。

1. 维护者提供 `ouro.Pins`。内容为只读权重文件的绝对路径和精确大小、完整权重 SHA-256、事先复核的输出 SHA-256、驱动文件 SHA-256 和 PyTorch 精确版本。输出摘要只覆盖末位 49,152 个连续 FP32 分数的原始字节。分数应使用相同硬件和软件配置建立独立基准。每轮门控值另做有限性检查。
2. 受信配置将逻辑任务绑定到 `ouro.TASK`、`ouro.versions(pins)`、`ouro.BUDGET`、固定的 `seed=0` 和审核后的 `Registration`。默认固定前向预算为 1 核、4096 MiB 主存、45 秒、每卡至少 8192 MiB 空闲显存。主存为准入预算。子进程为每卡设置 5120 MiB 的 PyTorch 分配器上限，驱动和其他分配不在该上限内。
3. 由节点提供 `authorize(job)`、`permitted(job)` 和 `headroom(requires)`。授权检查须包括确切任务、环境、设备范围、时限与版本。设备回调每次返回允许使用的已登记 UUID 的 `frozenset`。缺少授权、完整设备组或持久证据目录时，本处理器不准备模型。其他旧处理器仍沿用各自原有约束。
4. 通过 `ouro.handler(job, policy, pins, authorize, permitted, headroom)` 构造处理器，登记至对应 `LocalNode`。节点使用独立私有证据目录、持久 Gate、受信实时采样、共用设备锁目录和可信时钟界限。只接受当前操作经核验的许可。旧试验登记不随处理器自动迁移。

## 启动和退出

- [Ouro 处理器](../src/agent_bridge/scheduler/ouro.py)在等卡期核验驱动，检查 safetensors 张量名称、形状和连续偏移，分块读入一份主存副本并计算完整摘要。文件和摘要有变化时终止准备。只使用张量数据。宿主控制缓存 TTL、同时准备的任务数、读带宽及内存余量。
- [节点调度](../src/agent_bridge/scheduler/runtime.py)选择授权范围内的设备，整组加锁并复查。本次无法取得整组时释放已取的锁。队龄和仍在有效期内的准备结果可用于下一次获准尝试。
- [Linux 进程适配](../src/agent_bridge/scheduler/linux_worker.py)要求专用、单线程、未初始化 CUDA 的隔离 Python 宿主。父进程应避免继承任何与任务无关的描述符。子进程继承本组设备锁，在导入 PyTorch 前固定可见 UUID、CPU 亲和性和闹钟。随后核对 CUDA 实际枚举的 UUID、顺序、可用显存和 BF16 支持。
- 单卡执行全部 24 层和 4 轮循环。双卡每轮各算 12 层，前后两段之间和下一轮开始时经主存传递激活，共 7 次。每卡完成首个计算块并同步后才记录首次有效计算。该设计验证分层正确性，尚无吞吐加速结论。
- 父进程只等待自己创建的 PID。退出码为零时还须核对受限回执、每卡里程碑和任务对应的结果摘要。固定输入另核对参考输出。缺失退出证据或结果不符时保留原尝试待核对。明确非零退出记为失败。设备锁释放且终态证据写入成功后才写退出回执。监督进程异常退出可能只留下起始记录。
- 运行期间保留本方设备锁。其他用户随后产生负载本身不会触发停止。该锁只对使用同一锁目录的程序有效。当前调用会同步等待该组运行结束。

## 独立批次的短时验收

[`gpu-trial`](../src/agent_bridge/scheduler/field.py) 仅供获准的 Windows 维护端使用。每次显式指定已绑定目标、`--batch` 和 `--mode`。批次格式为八位日期、连字符及 1 至 16 位小写字母或数字。程序复核容器、部署清单、非挂载目录和文件身份。每台容器使用独立的 `/root/test_agent/work/bridge-phase9-<批次>`。操作之前应核对两端任务记录、空间、授权与当前分支。

| 模式 | 作用 |
| --- | --- |
| `plan` | 离线编译固定清单中的模块和合成测试，返回文件数、字节和包摘要。不会安装依赖 |
| `probe` | 只读检查目录是否存在、解释器、驱动摘要、主存、候选序号及远端时钟区间。该次采样不能用作启动凭据 |
| `stage` | 先用 `--approve-sha256` 核对包摘要。仅对新目录写入白名单代码与清单，并读回整包。已有目录不会覆盖 |
| `tests` | 在独立目录执行一次固定的 Linux 隔离用例。单核，禁用外部进程、网络和 CUDA。模型和设备用合成夹具 |
| `knowledge` | 按私有审核表调用已安装的共享读取程序，核对来源和完整修订。仅在按目标授权安装读取时使用。随任务交付的知识输入仍走本目标原有通道 |
| `cpu` | 在真实 Linux 子进程内计算固定校验值，使用模拟设备、实际文件锁和执行账本。设备里程碑为合成事件 |
| `prepare` | 仅做登记的 Ouro 主存准备，单核、4 GiB 地址空间、45 秒，禁止 CUDA、网络和子进程。单次完整读取权重，核验内容、张量布局和启动前复查。每节点需要独立操作号和 `prepare-review.json` 的审核摘要。结果未知查原批次 `status` 中的 `prepare`，禁止重跑 |
| `ouro` | 在满足条件的唯一节点启动一次单卡或同节点双卡固定前向。按 `--cards` 选择 1 或 2，缺少整组时不发许可 |
| `status` | 按原批次和包摘要只读核对清单、文件总量、许可消费、退出码和各卡时间线。读回上限 4096 个文件和 8 MiB，超限停止核对。缺终态时标记待核验 |
| `reconcile` | 按实际执行目标、原操作编号与审核摘要查询原 Gate。核对终态后补记缺少的本机确认，不启动实验 |

除 `plan` 和 `probe` 外均需指定包摘要。维护者在本机私有 `.local/scheduler/phase9-<批次>/review.json` 中固定批次、包摘要、最晚时间、按目标登记的驱动与模型目录类别、框架版本、完整权重与参考输出摘要，以及获准的共享程序和条目修订。知识读取、投递与对账均需 `--review-sha256`，对应 `attempts.checksum` 对此对象规范编码后的摘要。摘要用于核对内容。授权来自本次明确委托与维护端身份。审核表、真实回执和现场材料只留在私有目录。

**投递与恢复。** `gpu-trial` 先用 `--target` 指定首选节点，可用一次 `--also-target` 纳入另一节点。每个逻辑任务用新 UUID 作为 `--operation-id`。两端通过同一版测试后，维护端并发核验，在已返回的合格整组间比较准备耗时，资料不足时按声明顺序选择。没有候选时返回等待状态并结束，没有后台轮询。许可落盘后只投递一次。结果未知时先查原批次，再向原执行目标按原号对账。禁止切换目标、改号重发或仅依据超时推定失败。

仅 `cpu_checks` 显式登记的独立合成验收按节点分开记账。真实任务继续共用跨节点去重。旧验收如因相同参数在签发前冲突，`--recover-unissued-cpu` 仅允许原编号、原端点、原审核范围，要求旧许可属于另一节点已完成且已释放的合成验收、本操作没有签发记录、目标批次没有执行痕迹。任何证据不完整时停止。

[节点程序](../src/agent_bridge/scheduler/trial_node.py) 使用当前请求往返时间估计协调机减节点时钟的区间，再留出 200 毫秒余量。估计依赖短时间内时钟稳定，无法校正跨机时间跳变。节点检查本地时钟变化、许可上下界和剩余预算。准备完成后在节点内双采样，复用正式池唯一并发槽位和已有设备锁，在批次内为全部 UUID 加锁并复查。CPU 准备耗时从 45 秒的子进程预算中扣除。权重读取阻塞、通信及收尾可能延长维护命令的总时间。

**时间口径。** `prepared_ms` 包括节点端准备和前置检查。进度事件从整组复查后写入的启动意图起算，含初始化、首次分配、权重就绪、首次有效计算、退出和批次锁释放。其他进程的启动先后无法由本方时间线单独证明。短时入口没有跨请求常驻权重缓存，也没有自动接管普通队列。队龄、退避和多轮调度见[运行接口](gpu-runtime.md)。

## 验证边界

Windows 运行 `python -I -B tests/run.py`，使用[子进程回执夹具](../tests/test_linux_worker.py)、[合成张量与分段计算](../tests/test_ouro.py)、[维护入口回执](../tests/test_worker_check.py)和[文件头校验](../tests/test_ouro_check.py)。这些测试不会连接节点或运行 CUDA。生产接入仍需单独验收真实 Worker、卡间数据一致性、设备与进程资源上限、断线恢复和长期运行成本。
