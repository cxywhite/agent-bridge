# 命令指南

源码入口为 `python -I -B bridge.py --target demo <动作>`。目标必须由本机配对指定。先执行 `check`。除检查和帮助外的命令可能建立连接或写入回执，仅在任务已获授权后调用。

| 作用 | 已注册 v2 配对 | Linux 通讯录 | Linux 独立邮箱 | Linux 反向委托 |
| --- | --- | --- | --- | --- |
| 本机核验 | check | check | check | check |
| 能力 | capabilities 在线握手 | capabilities 本地说明 | capabilities 本地说明 | capabilities 本地说明 |
| 查询 | status、tasks、query | status、tasks | status | peer-query |
| 提交 | ask、continue-task | ask，须有已登记的任务 | ask，显式 conversation | peer-plan 后按原编号 peer-send |
| 等待 | wait | wait | wait | peer-wait |
| 文件 | upload、transfer-status、resume-transfer、publish-result、link-artifact、download | plan-transfer、transfer-status、resume-transfer | 同通讯录 | 另走已授权的数据连接 |

## 消息

v2 可用 `ask --context sample --project demo --task summary --task-file examples/task.json`。上下文是当前聊天的稳定标识，示例值仅用于说明。继续已结束的任务用 `continue-task --from-operation <原编号> --text <增量>`。新指令使用新操作编号。结果不明时用 `query --operation-id <原编号>` 或 `wait --operation-id <原编号>`。

Linux 通讯录通过已登记的项目与任务名称选择会话。原生文本任务用 `ask --context <聊天> --project <项目> --task <任务> --text <指令> --operation-id <新UUID>`。独立邮箱另需 `--conversation <原会话UUID>`。仅创建全新任务时才分配新的会话 UUID。邮箱返回的 request_id 与用于客户端去重的 operation-id 是两个值，等待请用 `wait --operation-id <request_id>`。通讯录使用返回的 operation_id。原生客户端输出保留原样。上下文不明或任务未注册时，先核对原通讯录。

反向委托使用该后端原有的合同文件格式。先用 `peer-plan --context <聊天> --task-file <原生合同文件>`，核对新计划后，才用 `peer-send --context <聊天> --operation-id <计划编号>`。peer-query 与 peer-wait 使用同样参数。只接受本入口登记的反向计划，历史操作仍通过原工具对账。接收方的领取与执行另行授权。

### 按当前聊天找回任务

Windows 兼容入口和通用 v2 的 `tasks` 可组合使用 `--context`、`--project`、`--task`。所有给出的条件都要精确匹配，区分大小写。筛选后只返回操作编号和状态，包含匹配的续聊。无参数时保留原列表。无匹配返回 `[]`，查询失败返回非零退出码。Linux 原生通讯录不支持这些筛选参数。

```powershell
if ([string]::IsNullOrWhiteSpace($env:CODEX_THREAD_ID)) { throw '需要独立聊天标识' }
$json = python -I -B bridge.py --target demo tasks --context $env:CODEX_THREAD_ID --project demo --task report
if ($LASTEXITCODE -ne 0) { throw '历史查询失败' }
$rows = ($json -join "`n") | ConvertFrom-Json -NoEnumerate
$rows | Select-Object operation_id, status
```

顶层是数组，直接遍历 `$rows`。有多条记录时按原编号核对，避免把最后一条自动当作要继续的任务。

### 怎样判断本次等待是否结束

通用 v2 和 Windows 兼容入口的 `wait` 在原状态旁增加 `wait` 对象。退出码 0 表示本次调用成功。下面的例子表示本轮等待已到期，最后一条事件仍是 `running`。

```json
{
  "status": "running",
  "wait": {
    "timed_out": true,
    "waited_seconds": 45.002,
    "terminal": false,
    "source": "broker",
    "connected": true,
    "event_advanced": false,
    "progress": "unknown"
  }
}
```

- `source=broker` 使用助手的单调时钟。`connected` 表示返回时的连接状态，`event_advanced` 比较本次等待首尾的原操作事件序号。没有可靠依据时为 `null`。连接心跳无法证明任务有进展。
- 旧助手没有等待信息时，`source=client_elapsed` 按客户端总耗时标注，可能包含启动耗时。非终态且客户端耗尽等待预算时为 `true`，无法判定时为 `null`。原事件的 `at` 和 `seq` 保持不变。Linux 独立通讯录、邮箱和反向委托仍使用各自的原生格式。
- `terminal=true` 表示当前等待停止。`agent_completed` 只表示 Agent 回合结束，还要核对任务结果与产物。`execution_unknown` 表示执行结果不明，保留原编号对账，禁止重新投递。等待超时不会改变任务状态、取消或重发任务。

### Windows 下读取业务结果

已登记观察器的配对可以在新文本任务上加 `--checks config,shard`，在原编号的 `wait` 上加 `--observe-progress`。先判断 `wait.terminal`，再看 `task_result.state`、`check_result.incomplete` 和 `task_result.checks`。连接状态、阶段时间与结果来源见[旧配对上的逐项检查与进度](observation.md#旧配对上的逐项检查与进度)。

适用于 PowerShell 7 和带 `task_result` 的 Windows 兼容回执。先看回合状态，再读 `task_result.state` 和 `task_result.summary`，用 `task_state` 交叉核对。仅旧回执缺少结构化结果时尝试解析字符串 `answer`。纯文本、结构异常或状态冲突时保留原回复。本例离线运行，不发送请求。

```powershell
function Read-BridgeTaskReceipt($Receipt) {
    $result = $Receipt.task_result
    $candidates = @()
    $state = 'unclassified'
    $summary = $null
    if ($Receipt.status -eq 'agent_completed') {
        $legacy = $null -eq $result
        if ($legacy -and $Receipt.answer -is [string]) {
            try { $result = $Receipt.answer | ConvertFrom-Json -NoEnumerate -ErrorAction Stop }
            catch { $result = $null }
        }
        $paths = $result.artifact_candidates
        if ($legacy) { $paths = $result.artifactPaths }
        if ($result -is [pscustomobject] -and $result.state -is [string] -and
            $result.state -cin 'completed','input_required','auth_required','failed','rejected' -and
            ($null -eq $Receipt.task_state -or $Receipt.task_state -ceq $result.state) -and
            $result.summary -is [string] -and $paths -is [array] -and
            @($paths | Where-Object { $_ -isnot [string] }).Count -eq 0) {
            $state = $result.state
            $summary = $result.summary
            $candidates = $paths
        }
    }
    [pscustomobject]@{
        Turn = $Receipt.status
        State = $state
        Summary = $summary
        Candidates = $candidates
        VerifiedFiles = @()
        OriginalAnswer = $Receipt.answer
    }
}
$examples = @(
    '{"status":"agent_completed","task_state":"completed","task_result":{"state":"completed","summary":"已生成报告","artifact_candidates":["demo.txt"],"evidence":"agent_reported","verified":false}}'
    '{"status":"agent_completed","answer":"{\"state\":\"input_required\",\"summary\":\"请指定数据集\",\"artifactPaths\":[]}"}'
    '{"status":"agent_completed","answer":"纯文本回复"}'
)
$examples | ForEach-Object { Read-BridgeTaskReceipt ($_ | ConvertFrom-Json) } |
    Select-Object Turn, State, Summary, Candidates, VerifiedFiles
```

三条回合都已回复，业务状态依次为 `completed`、`input_required`、`unclassified`。真实使用时将成功调用 `wait` 返回的 JSON 解析后传入函数。保留原回执供本地核对，避免输出敏感正文。`evidence=agent_reported` 和 `verified=false` 表示产物仅由 Agent 报告，`VerifiedFiles` 只从另行核验的传输回执填充。此函数不下载文件、不重发任务。

### 怎样读错误回执

统一 CLI 保留 `error`，补充 `code`、`stage`、`submission_state` 和 `next_action`。例如本机配对文件访问受限时，可见 `permission_denied`、`local_binding`、`not_submitted` 和 `check_local_access`。旧客户端只报告 `PermissionError` 时，阶段为 `unknown`。本机 `check` 通过只能确认绑定。

| 阶段 | 核对范围 |
| --- | --- |
| `local_binding`、`local_input` | 本机绑定与输入文件 |
| `adapter_start`、`broker_ipc` | 兼容程序启动、本地助手与 IPC |
| `transport`、`remote_policy` | 传输结果、远端已明确的策略拒绝 |
| `unknown` | 信息不足，避免猜测具体权限或自动更换通道 |

`submission_state` 描述本次命令的投递情况。只读命令为 `not_submitted`，不影响原任务的执行状态。提交结果为 `unknown` 或 `submitted` 时先按原编号核对。只有已有记录或客户端回执明确带有有效编号时才附上对应编号。适配器错误采用受限字段，无法识别的错误文字不透传。诊断不触发重发、提权或另开远端会话。

消息能力与 GPU 观察入口分别核对。可先用 [gpu-preflight](gpu-runtime.md#只读发现资源查询能力) 离线检查登记。

## 文件

v2 使用 `upload --source <已授权路径>`，已核验的结果使用 `download --transfer-id <编号> --destination <新目录>`。Linux 增量通道用 `plan-transfer --source <绝对目录> --label <名称>` 生成计划。审阅源目录和计划后，使用 `resume-transfer --transfer-id <32位十六进制原编号>` 显式启动或续传，每次只发起一次尝试。用 `transfer-status --transfer-id <编号>` 查本机状态，原生增量通道支持追加 `--remote` 核对接收端。通用 v2 与原生增量通道的传输编号不能互换。

现有配对使用部署目录的 bridge.py，不传 --state。作为独立安装包运行的 agent-bridge 只处理已预配的通用 v2 运行目录，须显式指定绝对 --state。不要用它打开旧客户端的在线状态。


## 端点配置与端口冲突

路由标签只选择本机已登记的配对，不从消息或工作目录猜测端点。公共客户端不要求固定应用端口。部署方应优先使用 SSH 标准输入输出和本机 IPC，避免为每个用户开放 TCP 监听。

采用 TCP 接收服务时，将端口放在部署方私有路由和服务配置中，并为每个用户或实例分配独立端点。启动前只读检查端口是否仍由预期服务持有。若端口已被其他程序占用，保持原状态并报告，不能自动抢占、杀死占用者或切换到未经登记的端口。换端口需要同步更新接收端、发起端、认证绑定和回退记录，再做一次完整核验。
