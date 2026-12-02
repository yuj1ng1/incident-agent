# 阶段 3 M3.3 stdio 只读 MCP 验收

实施基线为 `main` 的 `cba18ec6e351058f52c9a6b00ecbe989f38270bd`。验收对应阶段计划中的 stdio 工具发现和调用，覆盖成功、无数据、越界输入和超时。 [阶段计划](INCIDENT_AGENT_DEVELOPMENT_PLAN_2026-11-11_10-49-02.md)

## 官方 SDK 与依赖

用 `D:\conda\envs\agentlearn\python.exe`（Python 3.12.14）创建临时 venv。生产锁与测试锁联合解析成功，隔离安装官方 `mcp==2.3.0` 后 `pip check` 通过。保留了 `httpx2==2.13.0`、`fastapi==0.140.13`、`starlette==1.7.0`、`uvicorn==0.54.0`、`anyio==4.15.1`、`pydantic==2.13.5` 和 `openai==3.14.0`。Windows 依赖闭包使用平台标记安装 `pywin32==312`。干净 venv 中的 HTTPX 依赖只有 `httpx2`。 [官方 SDK 版本](https://pypi.org/project/mcp/2.3.0/) · [官方依赖说明](https://py.sdk.modelcontextprotocol.io/get-started/installation/) · [生产依赖锁](../requirements.lock.txt) · [测试依赖锁](../requirements-test.lock.txt)

向共享 Conda 环境安装整份锁时，Hugging Face 依赖升级与该环境额外安装的 Transformers 等组件冲突。根据 pip 回滚副本和缓存恢复了 `tokenizers==0.23.2`、`huggingface-hub==1.32.0`、`hf-xet==1.6.0` 和 `filelock==4.0.1`，保留 MCP 依赖。新增的 `opentelemetry-api==1.45.1` 满足已有遥测组件与 SDK 的约束。恢复和交付复核时的 Conda `pip check` 均返回 `No broken requirements found.`。完整项目锁分别在干净 venv 和镜像内验收。

## stdio 入口与护栏

MCP 客户端从仓库根目录通过 `python -m mcp_server` 启动进程。SDK 将 stdout 留给 JSON-RPC。应用日志与启动错误走 stderr。客户端通过进程环境传入可信端点和 PostgreSQL 凭据。现有 PostgreSQL Profile 增加可选的 `INCIDENT_AGENT_ORDER_DB_PORT`，默认值为 5432。 [启动入口](../mcp_server/__main__.py) · [服务配置](../services/configuration.py) · [stdio 传输规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

| 检查 | 实现与契约 |
| --- | --- |
| 工具发现 | 只注册 `query_metric_range` 和 `check_service_health`，标注 `readOnlyHint=true`、`destructiveHint=false` 和 `idempotentHint=true`。 |
| 服务范围 | 默认允许注册的 `order-service` 和 `order-db`。`INCIDENT_AGENT_MCP_ALLOWED_SERVICES` 接受逗号分隔的子集。空值关闭两项服务的访问。尝试扩大名单会使启动失败。 |
| 输入校验 | `additionalProperties=false`。指标须属于对应 MetricProfile。时间须为带明确时区的 RFC3339，区间截止于当前时间或更早，跨度最多 6 小时。步长为 15 至 300 的整数，预计点数最多 120。 |
| 超时 | 默认每次 10 秒。`INCIDENT_AGENT_MCP_TIMEOUT_SECONDS` 支持 0.001 至 10 秒。到期返回 `status=error, code=timeout`。迟到的同步探针占用执行槽直至退出，最多四个探针并行，槽满返回 `tool_busy`。 |
| 输出 | 复用 `protect` 与 `public_text` 脱敏。对完整工具结果的 UTF-8 JSON（含结构化结果与兼容文本块）施加 32,768 字节上限，超限返回 `output_too_large`。 |
| 状态 | `ok` 表示读到了观测，健康值可为 `unhealthy`。`no_data` 保留原因和空样本。`error` 返回受控错误码并设置 MCP 的 `isError`。 |

MCP 调用现有工具函数、ServiceRegistry、指标定义和时间解析。HTTP 健康探针继承共享客户端的重定向行为，部署方控制健康端点。 [MCP 实现](../mcp_server/server.py) · [区间指标工具](../tools/metrics.py) · [健康工具](../tools/health.py) · [共享 HTTP 客户端](../clients/service_client.py)

## 自动化回归

| 测试范围 | 实际结果 |
| --- | --- |
| 干净 Windows venv 的 MCP 和依赖测试 | 12 通过，89.99 秒 |
| `agentlearn` 的 MCP 复跑 | 10 通过，100.26 秒 |
| 前端/SSE 契约与服务注册 | 78 通过，另有 19 项子测试通过 |
| 区间指标 `test_metric_ranges.py` | 250 通过 |
| `test_metrics_aligned.py` 与 `test_metric_timestamps.py` | 288 通过 |
| SSE、调查 Web 接口、Web API 与只读集成 | 111 通过 |
| M3.2 曾波动的 CLI 独立进程人工消息回归 | 1 失败，102.37 秒。子进程在 15 秒内未写出 `ready`，随后退出等待 30 秒亦超时。与 M3.2 记录的启动等待现象一致，本次具体原因待验证。 |

MCP 测试用官方 `stdio_client` 和 `ClientSession` 启动真实子进程，服务端响应来自本地 HTTP 测试替身。覆盖握手和帧解析、两项工具的严格 Schema、参数拒绝先于 I/O、空样本、无健康观测、超时后同一会话恢复调用、执行槽、UTF-8 超限及合成凭据脱敏。Conda 初轮有 3 个子进程的 `initialize` 超出测试客户端的 10 秒等待，测试端调整为 30 秒，复跑 10 项通过。 [MCP 测试](../tests/test_mcp_server.py)

首次合并回归在主机重启期间中断，最后记录为 69%。移除原回归卷后重新分组运行，四组既有回归共 727 项测试与 19 项子测试通过。需要 MySQL 的回归使用独立的 MySQL 8.4.13、回环 13337 和临时内存挂载，结果以分组 JUnit 与终止输出为准。

## 隔离 Demo 与真实客户端

Compose 项目 `incident-m33-demo-cc5801ee` 仅运行 `order-db`、`postgres-exporter`、`order-service` 和 `prometheus`，使用独立网络和三个卷。回环 15433、18331、19331 分别用于 PostgreSQL、订单服务和 Prometheus。官方客户端连接 Conda 的 MCP 子进程，协商 `2025-11-25`，完成 `initialize`、`tools/list` 和 `tools/call`。两个工具的 `readOnlyHint` 为 `true`，`additionalProperties` 为 `false`。真实模型请求数为 0。

| 实测场景 | 结构化结果摘录 |
| --- | --- |
| 正常健康探针 | `order-service` 返回 `status=ok, health=ok, http_status=200`，`order-db` 返回 `status=ok, health=ok, query_ok=true`。 |
| 正常指标 | `service_scrape_up` 与 `postgres_up` 各返回两个样本，均为 `[1.0, 1.0]`。 |
| 无历史样本 | 两服务查询前一天的 45 秒窗口，均返回 `status=no_data, reason=no_samples_in_metric_range, samples=[]`。 |
| 无健康观测 | 省略子进程的 PostgreSQL 凭据后，`order-db` 返回 `status=no_data, reason=database_credentials_not_configured`。 |
| 越界或非法输入 | `inventory-service` 返回 `service_not_allowed`，未知服务返回 `unknown_service`。非法指标表达式、无时区、越界步长与额外字段均返回 `invalid_arguments`。 |
| 隔离故障 | 停止该项目的 `order-db` 后，数据库探针返回 `status=ok, health=unhealthy, failure_stage=tcp`。订单进程探针仍回 200，64 次 `/order` 均回 500。`postgres_up` 为 `[1.0, 0.0]`，`http_5xx_rate` 实测为 `1.0`，另有两个采样缺口。 |
| 恢复 | 重启原数据库容器，`query_ok=true`，`/order` 回 200，恢复窗口 `postgres_up` 样本为 `[0.0, 1.0]`。 |
| 低超时 | 将子进程超时设为 0.001 秒，数据库工具返回 `{"status":"error","code":"timeout"}`。同一会话随后返回对 `inventory-service` 的受控拒绝。 |

## Agent 镜像

`docker build --target agent -f deploy/Dockerfile` 构建成功。镜像 `incident-m33-agent-cc5801ee:local` 为 Linux amd64，镜像 ID 为 `sha256:b12f0adebbc7ac670ab1061134b1298cd7cdb4960505ee3f04cef3b6738e9403`。在 `--network none` 容器内导入 `mcp_server.server`，执行 `pip check` 得到 `No broken requirements found.`，并用官方客户端完成握手、工具发现和一项结构化健康调用。 [Dockerfile](../deploy/Dockerfile) · [镜像上下文白名单](../.dockerignore)

## 清理与受保护文件

在停止 PostgreSQL 的故障验证中，先将隔离 Demo 恢复至健康，再停掉环境。Docker 引擎在 12 月 2 日的主机重启后曾未通过 WSL 预检，确认 `docker-desktop` 发行版与 Docker Linux 引擎恢复后，完成回归容器清理。按项目标签复查，Demo 和回归容器、网络及卷均为 0，回环 13337、15433、18331、19331 均已释放。临时 venv 已删除。包含 JUnit 和脚本的临时目录因整目录删除被工具策略拒绝而保留。

比对了 `.env`、`data/`、`docs/assets/` 及原有未跟踪文件的 SHA-256、大小和修改时间。9376 个基线文件一致，`data/` 与 `docs/assets/` 的新增文件数为 0。3306 只做系统监听查询。两次 Windows 重启前后观察到监听 PID 分别为 10308、10712 和 10384。数据库回归和 Demo 查询分别连接回环 13337 和 15433。

Conda 升级期间留下的 pip 备份 `~okenizers/tokenizers.pyd` 仍在。工具自动审批拒绝删除，返回 `blocked by policy`。现役 `tokenizers 0.23.2` 与该备份分开，Conda `pip check` 通过。

## Git 与阶段 3 收口

`main` 的 HEAD 和远端 `refs/heads/main` 均为 `cba18ec6e351058f52c9a6b00ecbe989f38270bd`。暂存区为空。M3.3 以工作区交付，含 6 个已跟踪修改和 5 个新文件（含本报告）。原有 24 项未跟踪条目保留。未提交或推送本次改动。

M3.1 的 SSE/MySQL 游标和 M3.2 的 Web 人工调查在本轮相关后端回归通过。M3.2 浏览器断线续传与回复去重沿用已交付记录。M3.3 的真实 stdio、异常处理和镜像验收通过。按阶段计划，阶段 3 可以按功能验收收口，阶段 4 可以推进。Windows CLI 跨进程复测超时保留为已知回归问题。 [M3.2 验收](STAGE3_M3_2_WORKBENCH_ACCEPTANCE_2026-12-01_16-34-32.md)

