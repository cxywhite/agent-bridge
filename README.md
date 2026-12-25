# Agent Bridge

从 Windows 或 Linux 向已配对的工作节点委托任务、跟踪回执和传输文件。选择目标时使用本机登记的标签。程序保留原客户端的身份、邮箱、运行记录和传输编号。

[命令指南](docs/usage.md) · [架构与兼容性](docs/architecture.md) · [安全边界](SECURITY.md) · [开发说明](CONTRIBUTING.md) · [提交 Issue](CONTRIBUTING.md#提交-issue)

## 快速检查

在项目根目录运行。需要 Python 3.10 或更高版本，运行时只依赖标准库。下列命令不连接远程机器。

```sh
python -I -B bridge.py --help
python -I -B tests/run.py
```

Linux 上可以将 `python` 换为 `python3`。测试保留每次新建的样本，Windows 使用独立命名管道，Linux 使用本机抽象 Unix 域套接字。

## 使用已有配对

部署方为源码入口提供私有的 `.local/registry.json`。将示例目标 `demo` 换成本机已登记的目标。离线检查只核对本机文件和绑定。未配置时会明确报错。

```sh
python -I -B bridge.py --target demo check
```

查看 [命令指南](docs/usage.md) 了解能力差异。Windows 兼容模式复用已有客户端。Linux 原生模式调用固定版本的通讯录、邮箱、反向委托或增量传输客户端。两端也提供独立的通用 v2 客户端实现。公共代码不包含配对、部署配置、认证材料、历史消息、收件目录或远端服务安装器。

## 可选的 GPU 任务调度

**个人使用 · 轻量部署 · 尽量节省 Token**。调度器帮助个人在共享节点上安排自己的实验，提高空闲资源利用率。优先复用现有环境和连接，日常采样、排队、选卡和回执核对由程序完成。已知问题按规则处理，遇到新问题先查共享知识，仍需判断时再请 Agent 分析必要的证据。

**核心职责是让真实实验尽早开始、连续运行，并在竞争失败时保留排队时间和可复用的准备结果。** 用从资源可用到首次计算的时间、从提交到有效结果的时间和重复准备成本衡量改进。模型加载优先采用成熟框架。新节点先接入[只读观测](docs/observation.md)，通信、资源观测和模型执行分别验收。单次采样不授予执行权。

Windows Agent 可先[按当前聊天找回任务](docs/usage.md#按当前聊天找回任务)，再用 [gpu-preflight](docs/gpu-runtime.md#只读发现资源查询能力) 查看各节点的查询能力。已审核并准备好批次的推理任务使用 [gpu-llm](docs/gpu-worker.md#一条命令执行已登记的推理)。收到回执后按[业务状态](docs/usage.md#windows-下读取业务结果)判断普通消息结果，推理结果按原操作编号对账。

轻量调度器在 `feature/lightweight-scheduler` 分支开发。节点侧的 [GPU Observer 和 GPU Pool](src/agent_bridge/scheduler/) 与发起端共用一个仓库。普通消息与文件命令不会启动节点组件。

用 `gpu-plan` 根据本地观察器快照为单卡任务选择节点。核对计划后，可用 `gpu-delegate` 经已有消息通道委托单项任务，随后用 `gpu-status` 解读节点池回执。发起端无需 GPU，也不新增网络监听。采样、锁定设备和实际执行由独立部署的节点服务负责。参见 [GPU 调度指南](docs/gpu.md)。

## 发生中断

保留原生回执。消息先按原操作或消息编号查询，传输先按原传输编号查状态。提交结果未知时不自动重复投递，不在另一条路线上重试。收到 Agent 的成功回复后，仍需核对文件接收回执与内容校验。

## 版本发布

按[多节点发布与回退](docs/release.md)从确定的 Git 提交制作客户端包，逐节点核验。接收端、私有配对与运行记录独立维护。
