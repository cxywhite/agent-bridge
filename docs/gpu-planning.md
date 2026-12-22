# 单卡实验规划和本机执行许可

先用 `gpu-plan` 检查实验与可用资源是否匹配。需要固定某次分配时，再用 `gpu-permit` 在同一台发起端排他登记第一代许可。默认快照模式下两条命令都不发消息、不启动实验、不预留显卡。[真实设备池](gpu-live.md) 的 `--pool` 会按需联网复核设备和节点批准。已单独登记的 CPU 验收任务可通过[远端执行试点](gpu-execution.md)消费许可并按原编号查询结果。旧版 [显式委托](gpu.md) 只接受 v1 队列。

## 准备声明

将下列示例保存到私有工作目录中的新文件。时间采用 Unix 秒，示例已过期。使用时填入真实的采样时间、核准的截止时间和独立操作编号。声明来自受信的本地输入，不能用任务自行填写的字段取得新权限。

```json
{
  "schema": "bridge-gpu-queue/2",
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
  },
  "jobs": [{
    "operation_id": "64861702-9cfb-4d4f-bc78-fdd10ac14b31",
    "task": "trial",
    "params": {"seed": 17},
    "repeat": 0,
    "versions": {"code": "c1", "environment": "env1", "model": "m1", "dataset": "d1"},
    "requires": {"min_free_mib": 4096, "cpu_cores": 2, "memory_mib": 8192, "runtime_seconds": 600},
    "authorization": {"targets": ["east"], "expires_at": 1710003600, "max_runtime_seconds": 900},
    "preferred": "east"
  }]
}
```

- 每个节点声明当前可供本方使用的 CPU 核数、内存和已验证的版本组合。每个组合必须完整匹配。版本用可追溯的固定标识，规划器不扫描环境或下载模型。资源声明与 GPU 快照分别检查有效期，各自最长 90 秒。
- 每个任务申请单张卡。允许的目标只能来自本次显式列出的配对。无偏好用 `null`。满足硬性要求后优先选偏好节点，再选显存够用且剩余最小的卡。按队列顺序逐项扣减本轮 CPU、内存和卡，无法安排的任务保留等待，后续小任务可以继续。
- `params` 最多 64 个整数参数，必须包含非负随机种子 `seed`。重复实验编号 `repeat` 独立给出。`bridge-experiment/1` 指纹绑定任务名、参数、四个版本和重复编号。换节点、调预算、换操作编号都不产生新实验。审核摘要另行绑定完整任务声明、目标、观察器名称、执行代次和最早截止时间。
- 沿用 [v1 快照校验](gpu.md#根据快照规划) 和输入大小限制。队列上限为 1 MiB、16 个节点、1,024 项任务。标签只用字母、数字、点、下划线和连字符，以字母或数字开头，最多 64 字符。

## 本机操作

```sh
python -I -B bridge.py --target east gpu-plan --queue batch.json --snapshot lab-one.json
```

多目标时加 `--also-target west` 和对应的 `--snapshot`。目标集合必须与队列相同。只有 `planned` 项可以登记，执行前需核对原始授权、节点与 `approve_sha256`。时间、参数或目标有变时重新规划并审核。登记命令要求选中的节点作为 `--target`。

```text
python -I -B bridge.py --target east gpu-permit --queue batch.json --snapshot lab-one.json --operation-id OPERATION_UUID --approve-sha256 REVIEWED_DIGEST
python -I -B bridge.py --target east gpu-permit-status --operation-id OPERATION_UUID
```

必须先由维护者在注册表同级准备私有 `gpu-intents` 及其独立子目录 `permits-v2`，使用无挂载、无链接、仅当前用户可写的本地目录。Linux 检查目录归属和模式，Windows 由维护者核验 ACL。仅查看计划无需新建目录。许可登记只调用离线 `check`，不会调用 `ask`。

| 输出 | 处理 |
| --- | --- |
| `waiting` | 查看版本、资源时效、授权期限和剩余容量，暂不签发 |
| `reconcile` | 查原编号。若因实验指纹匹配到另一操作，使用返回的 `original_operation_id` |
| `recorded` | 两份许可记录及旧版防重标记一致。存在 `execution_intent` 时需使用 `gpu-execution-status` 查询实际执行结果 |
| `expired` | 许可已过期，原归属仍保留。不能据此判定实验已退出 |
| 记录不全或内容冲突 | 保留全部现场，按原编号、实验指纹和原节点核对，禁止自动补发 |

## 旧记录和失败恢复

同一调度域始终用同一套私有账本。旧版委托记录缺少版本时阻止新版自动登记。新版先在旧指纹位置排他创建防重标记，使旧客户端不能委托同一任务和参数。**这会持续影响旧版委托**，首次试用请用独立测试配对。随后分别按实验指纹和操作编号排他新增许可。中断时已登记的实验指纹阻止换编号再签发。许可按记录逐项读回，只有三项都匹配才能报告已登记。

文件独占创建防止同一账本中的重复签发。写入由多个步骤组成，未承诺跨机器事务或主机断电后的完整恢复。每次规划只计算这一轮的可用资源。[固定 CPU 试点](gpu-execution.md)已接入一次投递、节点准入、运行配额、模拟设备加锁和退出对账。[真实设备池](gpu-live.md) 已接入按需查询与忙卡检查。真实设备上的计算验收、多代许可和跨节点改派仍待完成。

[规划与记账源码](../src/agent_bridge/scheduler/planning.py) · [隔离测试](../tests/test_planning.py) · [架构](architecture.md)
