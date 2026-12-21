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

## 文件

v2 使用 `upload --source <已授权路径>`，已核验的结果使用 `download --transfer-id <编号> --destination <新目录>`。Linux 增量通道用 `plan-transfer --source <绝对目录> --label <名称>` 生成计划。审阅源目录和计划后，使用 `resume-transfer --transfer-id <32位十六进制原编号>` 显式启动或续传，每次只发起一次尝试。用 `transfer-status --transfer-id <编号>` 查本机状态，原生增量通道支持追加 `--remote` 核对接收端。通用 v2 与原生增量通道的传输编号不能互换。

现有配对使用部署目录的 bridge.py，不传 --state。作为独立安装包运行的 agent-bridge 只处理已预配的通用 v2 运行目录，须显式指定绝对 --state。不要用它打开旧客户端的在线状态。


## 端点配置与端口冲突

路由标签只选择本机已登记的配对，不从消息或工作目录猜测端点。公共客户端不要求固定应用端口。部署方应优先使用 SSH 标准输入输出和本机 IPC，避免为每个用户开放 TCP 监听。

采用 TCP 接收服务时，将端口放在部署方私有路由和服务配置中，并为每个用户或实例分配独立端点。启动前只读检查端口是否仍由预期服务持有。若端口已被其他程序占用，保持原状态并报告，不能自动抢占、杀死占用者或切换到未经登记的端口。换端口需要同步更新接收端、发起端、认证绑定和回退记录，再做一次完整核验。
