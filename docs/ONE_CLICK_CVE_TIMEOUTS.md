# 一键 CVE 审计运行时限

一键 CVE 默认不设置单项目和整批审计的总运行时长上限：

```dotenv
ONE_CLICK_CVE_AGENT_TIMEOUT_SECONDS=0
ONE_CLICK_CVE_WORKER_JOB_TIMEOUT_SECONDS=0
```

`0` 表示不限时，正整数表示秒数。单项目设置写入新建任务；已有任务保存的正数时限不自动改写。继续审计一键 CVE 任务时使用当前单项目设置。普通任务及其继续审计仍使用原来的时限。

Worker 必须使用项目入口，确保运行队列锁续期：

```bash
/app/.venv/bin/python -m app.worker.agent_worker
/app/.venv/bin/python -m app.worker.one_click_cve_worker
```

三个 Compose 文件均已使用这些入口。不要改回直接运行 `arq app.worker.…WorkerSettings`，该入口不会启用项目的队列锁续期实现。

无限时单项目使用独立的队列函数，普通任务继续使用 `AGENT_WORKER_JOB_TIMEOUT_SECONDS`。Worker 每 30 秒续期一次 120 秒的 Redis 执行锁，完成时校验锁归属；失去锁后取消本地执行，避免重复领取和误删其他 Worker 的锁。进程退出或网络故障并不等于任务一定能自动完整恢复，仍需结合任务状态和检查点判断。

取消总运行时限不会移除手动取消、模型单次请求超时、工具执行超时或仓库下载超时，也不会自动重跑此前失败或取消的任务。模型或工具错误仍可能使任务失败。

GitHub API 返回 `403` 且 `X-RateLimit-Remaining: 0` 时属于接口额度耗尽。切换 VPN 后即使 Git 克隆成功，项目搜索和元数据接口也可能继续受限。可等待额度恢复，或通过项目已有的 `GITHUB_TOKEN` 配置提供有权使用的凭据。不要把模型 API Key 当作 GitHub Token。
