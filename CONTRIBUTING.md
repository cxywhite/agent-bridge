# 开发与验证

## 轻量调度器

调度相关开发使用 `feature/lightweight-scheduler` 分支。开始前用 `git branch --show-current` 确认分支。节点模块放在 [scheduler](src/agent_bridge/scheduler/)，协调端保留 [gpu.py](src/agent_bridge/gpu.py) 入口。改动时同步维护[调度说明](docs/gpu.md)、测试和逐文件发布清单。只有经单独审阅和批准后才合入 `main` 或部署服务。

## 离线验证

使用 Python 3.10 及以上版本。请运行 `python -I -B tests/run.py`。测试仅使用新建的独立合成样本和本地 IPC，保留原始样本便于复查。测试不能连接真实 SSH 或模型服务。修改协议后核对兼容性、目标错配、重复事件、原编号续传与回执校验。

发布前逐文件核对公开清单。项目未指定开源许可证，发布或再分发前需由所有者确认授权范围。
