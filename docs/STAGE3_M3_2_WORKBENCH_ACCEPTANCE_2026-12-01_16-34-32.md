# 阶段 3 M3.2 Web 人工调查与实时工作台验收

在 `main` 的 `457d28b4742df3846ce439a30e238bddbca7d8b3` 工作区实施。开始和交付时核对的远端 `refs/heads/main` 都指向该提交。验收范围对应阶段计划中的实时工作台与人工交互。 [阶段计划](INCIDENT_AGENT_DEVELOPMENT_PLAN_2026-11-11_10-49-02.md)

## 实现与变更文件

| 模块 | 实现与文件 |
| --- | --- |
| HTTP 与授权 | `investigate` 独立校验。发起调查返回 201 和 Session ID。回复返回 202 和持久化命令回执。两个入口共用脱敏校验错误处理。SSE 声明 `Last-Event-ID` 并公开已提交的状态事件。 [auth.py](../web_api/auth.py) · [app.py](../web_api/app.py) · [schemas.py](../web_api/schemas.py) · [sse.py](../web_api/sse.py) |
| Runtime 与存储 | Web 和 Monitor 共用对现有 Incident 的入队检查，MySQL 唯一索引继续约束活跃 Session。人工发起、回复和既有 Runtime 命令共用命令 ID 命名空间。发起调查沿用已有预算。回复先持久化，由 Worker 在安全执行点应用，保存内容标记为人工补充线索。回复校验目标、归属、期限、状态和 Session 版本。复用当前 MySQL 表和 Remediation 授权链路。 [incident_store.py](../incident_store.py) · [manager.py](../investigation/manager.py) · [models.py](../investigation/models.py) · [state.py](../investigation/state.py) · [store.py](../investigation/store.py) |
| 工作台 | Incident 增加发起入口。Session 先加载详情快照，再以 `fetch` 和 `ReadableStream` 接收事件。断线由请求头续接，时间线按事件 ID 去重。状态和检查点变化触发详情更新，切换或卸载时中止连接。支持工具摘要、Runbook 原文行高亮、待答问题和中文操作反馈。 [App.tsx](../frontend/src/App.tsx) · [client.ts](../frontend/src/api/client.ts) · [types.ts](../frontend/src/api/types.ts) · [sessionEvents.ts](../frontend/src/api/sessionEvents.ts) · [useApi.ts](../frontend/src/hooks/useApi.ts) · [useSessionEvents.ts](../frontend/src/hooks/useSessionEvents.ts) · [IncidentDetailPage.tsx](../frontend/src/pages/IncidentDetailPage.tsx) · [SessionDetailPage.tsx](../frontend/src/pages/SessionDetailPage.tsx) · [InvestigationActions.tsx](../frontend/src/components/InvestigationActions.tsx) · [SessionTimeline.tsx](../frontend/src/components/SessionTimeline.tsx) · [styles.css](../frontend/src/styles.css) |
| 契约、测试与说明 | 同步两个写入契约、权限枚举和 SSE 续接头。补充权限、幂等、脱敏、状态与预算、Worker 消费、恢复连接和表单交互测试。项目沿用现有依赖与迁移。 [契约导出器](../frontend/tests/export_api_contract.py) · [JSON 契约](../frontend/tests/api-contract.json) · [SSE 契约](../frontend/tests/sse-contract.json) · [contract.test.ts](../frontend/tests/contract.test.ts) · [pages.test.tsx](../frontend/tests/pages.test.tsx) · [investigations.test.tsx](../frontend/tests/investigations.test.tsx) · [sessionEvents.test.ts](../frontend/tests/sessionEvents.test.ts) · [test_session_sse.py](../tests/test_session_sse.py) · [test_web_investigation.py](../tests/test_web_investigation.py) · [README](../README.md) |

## 后端自动化

宿主使用 `D:\conda\envs\agentlearn\python.exe`。Docker `mysql:8.4.13` 仅向 `127.0.0.1` 发布临时端口 13308 或 13310，每组测试使用独立数据库。涉及模型执行的用例使用 FixtureAgent。

| 文件 | 合并运行结果 |
| --- | --- |
| `tests/test_web_investigation.py` | 11 通过 |
| `tests/test_frontend_contract.py` | 11 通过 |
| `tests/test_session_sse.py` | 27 通过 |
| `tests/test_web_api.py` | 58 通过 |
| `tests/test_web_remediation.py` | 24 通过 |
| `tests/test_web_knowledge.py` | 8 通过 |
| `tests/test_runtime.py` | 77 通过，1 个既有用例单独复跑通过 |
| `tests/test_runtime_stability.py` | 30 通过 |

合并运行共 247 项，记录为 246 通过、1 失败。`test_cli_message_in_separate_process_while_model_waits` 的子进程在既定 15 秒等待窗口内未写出 `ready` 标记。随后用同一解释器和 MySQL 实例单独复跑，1 项通过。独立运行的调查接口、SSE 和前端契约组合另有 49 项通过。

新写接口实测覆盖五种权限的双向隔离、并发发起与唯一活跃 Session、同 command ID 回执与跨目标冲突、预算和非活跃 Incident 拒绝、答复先持久化及随后单次消费。不同 Request 归属、版本、终态和过期返回 409，未知目标返回 404，输入校验失败返回固定 422。

## 前端和隔离浏览器

- 在 `frontend/` 执行 `npm test`，9 个文件、117 项通过。`npm run build` 成功，Vite 提示主包约 503 kB。
- 隔离 Compose 使用独立网络和卷，MySQL 8.4.13 在回环 13309，Nginx 工作台在回环 5173。Alembic 从空库升级到 `0006_knowledge_base`，迁移进程退出码 0。验收临时覆盖将 Nginx 与 API 放在同一容器网络命名空间，API 监听 loopback，并配置临时操作凭据。仓库默认 Compose 提供只读访问，常规写入按 README 的本地工作台方式配置。模型和工具输入使用 Mock，真实模型请求数为 0。
- Playwright 使用 Edge 147.0.3912.98 验证发起调查 201，双击只发出一条请求，重放回执相同。无身份和仅有 `request` 权限时按钮禁用，真实写请求返回 403。
- 以离线模式中止正在接收的 SSE Fetch，恢复后经 Nginx 携带 `Last-Event-ID` 补齐 32 条持久化事件。比较了页面与 MySQL 的事件 ID，整页刷新后重新从详情快照衔接，时间线逐条去重。已验证工具摘要和 Runbook 原文行高亮。
- 网页回复返回 202，双击只发出一条请求。重复发送同一回复后的回执相同，MySQL 只保存一条已消费的线索，Worker 完成后页面在线更新至终态。终态页面的 60 条事件与 MySQL 逐条核对。过期与版本冲突实测返回 409，并显示对应中文反馈。
- 浏览器应用控制台错误 0、Page Error 0、HTTP 5xx 0。主动断网与 409 场景产生 4 条和 2 条预期浏览器网络资源提示。检查了桌面和 390 px 布局。在 Mock API 的构建页上另外验证 Tab 焦点、Enter 登录和键盘单次提交。

## 环境复核与交付状态

验收容器、网络和卷均已清理，5173、13308、13309、13310 的验收监听已释放。宿主 MySQL 3306 在本轮恢复工作前后均由 PID 10308 监听。比对了 `.env` 的 SHA-256，以及 `data/` 和 `docs/assets/` 的文件路径、大小和修改时间，8824 项比对一致。原有 630 个未跟踪文件均在。

Git 在 `main`，HEAD 与 `origin/main` 指向上述基线。23 个已跟踪文件有工作区改动，新增 8 个未跟踪交付文件（含本报告），暂存区为空。改动以工作区形式交付。
