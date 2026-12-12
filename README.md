# Incident Agent

**可恢复的 SRE 故障调查 Agent。** Prometheus 告警触发调查，Agent 在限定预算内查询指标、Loki 日志和已发布的运维手册（Runbook）。MySQL 保存调查进度与证据，支持中断恢复和人工介入。

[![Runtime regression](https://github.com/yuj1ng1/incident-agent/actions/workflows/runtime-tests.yml/badge.svg?branch=main)](https://github.com/yuj1ng1/incident-agent/actions/workflows/runtime-tests.yml)

[无密钥演示](#compose-演示) · [系统架构](#调查流程) · [历史评测](#历史评测摘要) · [评测与压测复跑](docs/STAGE4_DELIVERY_AND_REPRODUCIBILITY_2026-12-12_10-36-20.md) · [只读 MCP](#stdio-只读-mcp)

**订单服务 HTTP 5xx 演练**从真实告警开始。默认演示使用 Mock 脚本回放，查询真实的本地指标、日志与手册。2026-11-23 的[单次真实 DeepSeek 联调](docs/STAGE2_REAL_MODEL_ACCEPTANCE_2026-11-23_14-33-46.md)另有记录，共 6 轮请求、13 次工具执行和 1 条有效内联引用。真人审批未验收。

## Compose 演示

在含本次交付代码的干净目录打开 PowerShell 7。准备 Docker Linux 容器和支持 `--wait` 的 Compose。无需创建 `.env`。确认以下网段和回环端口未占用，记下随机项目名。

```powershell
$p = 'ia43-' + [guid]::NewGuid().ToString('N').Substring(0,10)
$env:COMPOSE_DISABLE_ENV_FILE = '1'
$env:INCIDENT_DEMO_MODEL_MODE = 'demo_replay'
$env:INCIDENT_DEMO_DEEPSEEK_API_KEY = ''
$env:INCIDENT_DEMO_REGRESSION = 'false'
$env:INCIDENT_DEMO_SUBNET = '172.30.193.0/24'
$env:INCIDENT_DEMO_ORDER_IP = '172.30.193.10'
$env:INCIDENT_DEMO_WEB_PORT = '24843'
$env:INCIDENT_DEMO_ORDER_PORT = '24844'
$p
docker compose -p $p up --build -d --wait --wait-timeout 240
if ($LASTEXITCODE -ne 0) { throw 'Check this Compose project before continuing' }
Invoke-RestMethod http://127.0.0.1:24843/readyz
docker compose -p $p exec -T api python -c "from knowledge.evaluator import main; main()" --split all
```

打开[调查工作台](http://127.0.0.1:24843)，确认知识库中有 16 份手册。使用 Python 3.12 执行以下可选演练。它会在**该隔离项目**内开启并恢复订单故障，校验告警、指标、日志、回答引用和订单查询，再重启该项目内的 MySQL 核对持久化记录。请保留终端至执行完成。

```powershell
python -B scripts/stage1_demo_acceptance.py --project $p --web-port 24843 --order-port 24844 --require-runbook
```

进入 Sessions，点击手册引用，查看[对应的原文行](docs/assets/stage2-tool-scope-20261122-r1/version-highlight.png)。确认 `alert_state=cleared`、`business_recovery=verified` 和 `fault_flag_restored=true`。只停止服务并保留卷可用 `docker compose -p $p down`。删除本轮演示数据用 `docker compose -p $p down -v`。中断恢复、清理和各步预期结果见[第三方复现指南](docs/STAGE4_DELIVERY_AND_REPRODUCIBILITY_2026-12-12_10-36-20.md)。

## 调查流程

```mermaid
flowchart TB
    App["订单服务与 PostgreSQL"] -->|"指标与 Exporter"| Prom["Prometheus"]
    App -->|"应用日志"| Logs["Alloy → Loki"]
    Prom -->|"告警快照"| Monitor["IncidentMonitor"]
    Monitor -->|"触发调查"| Runtime["InvestigationManager / Scheduler / Worker"]
    Runtime -->|"预算与 Checkpoint"| Agent["Agent 与模型或离线脚本"]
    Agent --> Tools["ToolManager 权限校验"]
    Tools --> RAG["Runbook RAG 与 RRF 融合"]
    Tools --> Evidence["指标、日志与健康取证"]
    Logs -.-> Evidence
    Prom -.-> Evidence
    MCP["stdio MCP 只读白名单"] -->|"仅区间指标和健康"| Evidence
    Runtime -->|"Session 与持久化事件"| DB[("平台 MySQL")]
    RAG -->|"已发布手册与切片"| DB
    Monitor -->|"告警解除后"| Recovery["独立订单查询验证"]
    Recovery -->|"业务验证记录"| DB
    DB --> API["FastAPI"]
    History["只读评测快照"] --> API
    API -->|"JSON 与 SSE"| UI["React 工作台"]
    UI -->|"授权调查与回复"| Inbox["Runtime 人工命令队列"]
    UI -->|"提案与审批权限"| Approval["Remediation 独立审批"]
    Approval -->|"执行前复核"| Audit["受控执行、验证与审计"]
    classDef primary fill:#eff6ff,stroke:#3b82f6,color:#1e3a8a
    classDef boundary fill:#fffbeb,stroke:#d97706,color:#78350f
    class Runtime,Tools,API,UI,DB primary
    class MCP,Recovery,Approval,Audit boundary
```

Runtime 管理 Session、Checkpoint、预算和证据。手册为排查线索，当前状态依赖实测。人工回复只进入调查，正式处置仍需独立审批。业务恢复以独立验证记录为准。[模块说明](#当前内容)

## 历史评测摘要

打开[只读归档](http://127.0.0.1:24843/evaluations)，也可查询 `GET /api/evaluations` 和 `GET /api/evaluations/{evaluation_id}`。三组历史快照均为 0 次真实模型请求。

| 归档 | 样本与口径 | 历史结果 |
| --- | --- | --- |
| [检索](http://127.0.0.1:24843/evaluations/stage2_retrieval_v1) | 16 份手册，30 条查询，真实隔离 MySQL 与离线向量 | 混合检索 Recall@5 为 25/25，MRR 0.940，P95 20.87 ms |
| [诊断](http://127.0.0.1:24843/evaluations/m4_1_v1) | 8 案各跑两组，Mock 决策，实际检索和持久化 | 两组根因均 5/5、保留待核实均 3/3。启用 RAG 后有效引用 6/6，未启用组 0/0 不适用 |
| [共享库负载](http://127.0.0.1:24843/evaluations/m4_2_load_v1) | 低中高两阶段共 4,868 条操作观测 | 自然死锁 3/4/11 → 0/0/0，After 1,003 条 SSE 事件无丢重，高档慢查询增至 41 |

[从空库复跑诊断和负载](docs/STAGE4_DELIVERY_AND_REPRODUCIBILITY_2026-12-12_10-36-20.md)使用独立实例。M4.1 容器入口为 `python -m evaluation`。M4.2 在带 Git 元数据的检出中运行 `python -m evaluation.load_test`。两个命令均要求专用的非 3306 回环数据库和新输出文件。

## stdio 只读 MCP

将 MCP 客户端的工作目录设为项目根目录。在演示栈启动期间，配置程序 `docker`，参数依次为 `compose`、`-p`、实际项目名、`exec`、`-T`、`api`、`python`、`-m`、`mcp_server`。客户端通过标准输入输出完成初始化、发现和调用。命令行等价入口如下。

```powershell
docker compose -p $p exec -T api python -m mcp_server
```

Windows 客户端如果过滤子进程环境，需允许 Docker CLI 读取 `ProgramFiles`，否则可能找不到 Compose 插件。本地已配置端点的独立环境可直接用 `python -m mcp_server`。默认服务为 `order-service` 和 `order-db`。可调用 `check_service_health` 或 `query_metric_range`，参数遵循客户端发现的 Schema。`no_data` 表示缺少观测。服务端不提供审批、执行和任意查询接口。[配置与客户端验收](docs/STAGE3_M3_3_MCP_ACCEPTANCE_2026-12-02_18-48-27.md)

## 分阶段验收

- 阶段 1 · [部署与迁移](docs/STAGE1_ACCEPTANCE_2026-11-15_14-50-13.md) · [部署手册](docs/STAGE1_DEPLOYMENT_GUIDE_2026-11-21_10-31-39.md) · [P95 补测](docs/STAGE1_REPAIR_AND_DEMO_ACCEPTANCE_2026-11-21_11-29-58.md)
- 阶段 2 · [知识库与检索](docs/STAGE2_KNOWLEDGE_ACCEPTANCE_2026-11-21_14-38-26.md) · [单次模型联调](docs/STAGE2_REAL_MODEL_ACCEPTANCE_2026-11-23_14-33-46.md)
- 阶段 3 · [SSE 与人工调查](docs/STAGE3_M3_2_WORKBENCH_ACCEPTANCE_2026-12-01_16-34-32.md) · [只读 MCP](docs/STAGE3_M3_3_MCP_ACCEPTANCE_2026-12-02_18-48-27.md)
- 阶段 4 · [M4.1 诊断](docs/STAGE4_M4_1_EVALUATION_BASELINE_2026-12-03_17-06-41.md) · [M4.2 负载](docs/STAGE4_M4_2_SHARED_DB_LOAD_2026-12-04_15-57-47.md) · [M4.3 总交付与复现](docs/STAGE4_DELIVERY_AND_REPRODUCIBILITY_2026-12-12_10-36-20.md)

## 运行环境与结果查询

宿主命令使用 Python 3.12 与 Pydantic 2。建议新建虚拟环境，多套 Python 并存时先用 `python -c "import sys; print(sys.executable)"` 确认解释器。以下命令在项目根目录执行。生产依赖使用 `requirements.lock.txt`，测试依赖锁包含生产依赖与 pytest。

```powershell
python -m pip install -r requirements-test.lock.txt
python -m pip check
```

锁文件不导出 Conda 中的无关包。一般生产依赖声明仍在 `requirements.txt`。
`.github/workflows/runtime-tests.yml` 定义 Linux 全量回归、Windows 专项和前端检查，测试不需要真实密钥。

CI 依赖、预算边界、Remediation 人工收口与全局模型阻塞的验证结果及操作命令，见
[CI 与 Remediation 安全恢复验证记录](docs/CI_REMEDIATION_SAFETY_VALIDATION_2026-10-10_14-14-13.md)。

Runtime 保存结果后，终端显示 `[Investigation Completed]` 和完整回答；
等待人类时显示 `[Human Input Required]`、Request ID 和问题。
通知使用 MySQL 中的工作队列标记避免每次轮询或重启重复展示。
终端故障不影响结果保存，CLI 可随时主动查询历史结果：

```powershell
python -B runtime_cli.py list-sessions
python -B runtime_cli.py show-session ses-替换为真实ID
python -B runtime_cli.py show-incident inc-替换为真实ID
python -B runtime_cli.py list-human-requests
python -B runtime_cli.py answer-human-request ses-替换为真实ID --request-id req-替换为真实ID --actor 本地操作员 --text '回答内容'
```

`show-session` 包含 `investigation_result.answer`、Session 计数、Incident 累计预算、
再调查拒绝原因、HumanRequest 和投影重试信息；`show-incident` 包含完整归档历史。自定义 `--store` 现在传 MySQL URL（默认读取 `INCIDENT_AGENT_DATABASE_URL`）；`--incidents`、`--remediations` 参数放在子命令之前。
模型认证/余额错误会全局阻塞请求；取消 Session 不代表问题已修复。
修正认证/余额后，可显式运行 `runtime_cli.py unblock-model --actor 本地操作员`；
暂停的 Session 仍需 `resume`，已取消的 Session 不会因轮询复活。人工重开使用
`runtime_cli.py reopen ses-实际ID --actor 操作员 --reason '原因已处理，重新授权有限调查' --command-id 重开001`，
并重新核对当前 firing 告警；同一命令 ID 可安全重试。修复批准与执行继续使用独立 `remediation_cli.py`。

本次问题核实、预算规则、测试结果和未验证范围见 [Runtime 质量修复验证记录](docs/RUNTIME_QUALITY_FIX_VALIDATION_2026-10-09_19-01-18.md)。

项目说明和报告统一存放在 `docs/`：[完整项目说明](docs/PROJECT_GUIDE_2026-10-07_18-16-15.md)、[代码证据报告](docs/CODE_EVIDENCE_REPORT_2026-10-07_17-04-57.md)、[回归测试报告](docs/REGRESSION_REPORT_2026-10-06_14-32-43.md)。文件名中的时间为归档前最后修改时间（Asia/Shanghai）。

专题说明：[修复流程指南](docs/REMEDIATION_GUIDE_2026-10-07_19-04-33.md)、[修复验证报告](docs/REMEDIATION_VALIDATION_2026-10-07_19-07-56.md)、[服务注册指南](docs/SERVICE_REGISTRY_GUIDE_2026-10-08_10-41-45.md)、[服务注册验证报告](docs/SERVICE_REGISTRY_VALIDATION_2026-10-08_10-43-29.md)。新增和更新说明文档时，遵循根目录 [AGENTS.md](AGENTS.md) 的存放、时间命名和链接维护规则。

## 当前内容

- `main.py`：显式 `main()` 组装和管理启动/退出；普通导入不构造客户端、不开线程、不写 Store。
- `monitor/incident_monitor.py`：轮询告警，调度调查、重新调查和恢复判断，并隔离单轮异常。
- `investigation/`：管理调查生命周期、权威预算、Checkpoint、缓存、HITL 和恢复对账。
- `agent/agent.py`：构建 Prompt、发起单轮模型请求、解析 FunctionCall 和最终回答。
- `incident_store.py`：在 MySQL 保存 Incident、活跃 fingerprint 映射和最近调查；更早 Runtime 证据按 SHA-256 归档，不再写 `data/history/`。
- `clients/`、`tools/`：查询真实 Prometheus 指标、Loki 日志和服务健康状态。
- `models/`：Alert、Evidence、Incident、InvestigationResult 和 InvestigationRecord。
- `model_client/`：单次模型请求；重试及累计预算由 Runtime 控制。
- `tests/`：隔离回归测试，覆盖生命周期、证据、预算、HITL、审批和跨进程恢复。

## 独立部署与真实模型配置

以下仅用于自行部署，需单独授权模型预算并核对目标库。无密钥 Compose 演示和离线评测可跳过本节。

依赖列在 `requirements.txt` 中，包括 OpenAI SDK、python-dotenv、Pydantic 2 和 requests。使用 Python 3.12 和固定依赖。

在项目根目录安装依赖，将 `.env.example` 复制为 `.env` 并填写 `DEEPSEEK_API_KEY`。服务地址和模型名称在 `config.py` 中配置。

Runtime 使用 MySQL 8.4 作为权威存储。先创建数据库和最小权限账号，把连接写入 `.env` 的
`INCIDENT_AGENT_DATABASE_URL`，再执行迁移（连接串中的密码不要提交到 Git）：

```powershell
$env:INCIDENT_AGENT_DATABASE_URL = 'mysql+pymysql://incident_agent:CHANGE_ME@127.0.0.1:13308/incident_agent?charset=utf8mb4'
python -m alembic upgrade head
```

默认连接 Prometheus `http://localhost:9090`、Loki `http://localhost:3100` 和 order-service `http://localhost:8001`。告警解析要求 firing alert 的 labels 包含 service、metric、severity，annotations 包含 threshold，value 能转换为数值。

```powershell
python -m pip install -r requirements.lock.txt
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
# 编辑 .env 填写密钥，启动所需服务后运行：
python main.py
```

Runtime、Incident 与 Remediation 默认使用同一 MySQL schema，首次部署执行 `alembic upgrade head`。Remediation 提案、审批、执行、验证和审计通过单行文档事务保存；生产存储不再创建 Incident/Remediation JSON。真实 `.env`、日志、编辑器配置、Python 缓存和虚拟环境均排除在版本控制之外。

Remediation 的事务、锁与迁移边界见 [Remediation MySQL 迁移](docs/REMEDIATION_MYSQL_MIGRATION_2026-11-14_10-43-33.md)。历史 SQLite、Incident JSON/归档和 Remediation JSON 的预览、显式导入、冲突处理及当前验收边界见 [历史数据导入与一致性校验](docs/LEGACY_DATA_IMPORT_2026-11-14_10-42-54.md)。导入默认只预览，必须显式 `--apply` 才写库；`remediation_cli.py --store` 和 `runtime_cli.py --remediations` 均接收 MySQL URL，默认读取 `INCIDENT_AGENT_DATABASE_URL`。

双版本完整回归、独立 MySQL 8.4 安装校验、历史副本真实导入及保留的 38 项审计警告，见 [双版本 MySQL 真实验收](docs/MYSQL_DUAL_VERSION_ACCEPTANCE_2026-11-15_12-20-55.md)。

## 回归验证

Runtime 测试使用隔离 MySQL 库：测试会按临时目录创建 `ia_test_*` schema，并在会话结束时删除。
测试账号需要在该前缀下具备建库/删库权限，不要把生产库配置为测试 URL。

```powershell
$env:INCIDENT_AGENT_TEST_DATABASE_URL = 'mysql+pymysql://incident_agent_test:CHANGE_ME@127.0.0.1:3307/incident_agent_test?charset=utf8mb4'
python -B -m pytest tests -q --disable-warnings
```

2026-10-06 的原始回归记录为 35 项测试全部通过。当前回归使用 Fixture/Mock，Incident、Runtime 和 Remediation 写入隔离 MySQL schema，日志写入临时目录；生产装配测试提供占位密钥，不需要真实密钥。历史结果见 [Runtime 稳定性验收](docs/RUNTIME_STABILITY_VALIDATION_2026-10-10_17-40-32.md)，历史副本的双版本 MySQL 演练与严格校验结果见上述导入记录。

2026-10-06 还验证了真实启动、两轮告警查询及一次使用合成告警的真实模型调查。详细验证记录及修复说明见 [回归测试报告](docs/REGRESSION_REPORT_2026-10-06_14-32-43.md)。真实服务当时没有 firing 告警，生命周期变化由可控响应覆盖。

本次修复了浮点阈值边界、未完成模型响应误记成功、非法告警快照误触发恢复、调查异常丢失已收集证据，以及 NaN/Infinity 被保存为有效指标的问题。

## 已知限制

IncidentStore 按 Incident ID 保留历史，fingerprint 指向当前活跃 Incident。MySQL 同时承担 Runtime、Incident/归档和 Remediation 权威存储；不同 Store 仍使用独立事务，通过幂等投影对账，不因共用 schema 而自动具有共同事务。

默认每 30 秒轮询，重新调查冷却为 5 分钟，http_5xx_rate 绝对增加至少 0.2 时可提前重新调查。每次尝试最多 7 轮模型、13 次工具；同一 Incident 的自动 Session 共用原有 3 次尝试、21 次模型、39 次工具及时间/恢复限制。分类 FAILED 退避后有限重试，EXHAUSTED/CANCELLED 需人工重开。

热 Incident 默认保留最近 3 次 Runtime 调查，更早记录在 MySQL 归档表，可完整查询。MySQL 需要按部署流程备份；旧 SQLite、Incident JSON/归档及 Remediation JSON 保留为历史导入源，不再承担生产写入。

生产及测试依赖分别固定于 `requirements.lock.txt`、`requirements-test.lock.txt`。

## 代码级因果证据工具

调查仍沿 Agent → Tool → Client → 只读 HTTP。新增：

- `get_running_version(service)`：从 `SERVICE_URLS[service] + /version` 获取实例自报
  SHA、UTC 进程启动时间及允许公开的 `simulate_code_regression`。未配置、404、
  unknown SHA 或异常结构明确返回 `no_data` 和 reason，不猜测版本。
- `get_commit_diff(service, commit_sha)`：只通过 `CODE_REPOSITORIES` 选择 GitHub 仓库。
  最多 15 个文件，每个 patch 6000 字符，所有 patch 合计 24000 字符；分页、缺失
  patch、大小截断均显式标记。缺失 patch 不表示没有代码变化。
- `get_source_file(service, path, ref)`：同一仓库白名单内读取指定 ref 的 UTF-8 文本，
  最多 20000 字符；拒绝绝对路径、目录穿越、目录、symlink 和二进制/不支持编码。
  >1MB 文件通过受限 raw 前缀读取，最多 80004 字节，再限制字符数并标记 truncated。
  查当前逻辑时 ref 必须使用运行完整 SHA。超大文件前缀之外内容未验证。

GitHub 使用 requests 和环境变量 `GITHUB_TOKEN`，无需新 SDK；fine-grained Token
只需目标仓库 Contents 读取权限，无需 All repositories。所有 Agent 工具只读，
不提交修复、不推送、不改变环境或重启服务。
API 依据：[commit](https://docs.github.com/en/rest/commits/commits#get-a-commit)、
[contents](https://docs.github.com/en/rest/repos/contents#get-repository-content)。

`query_logs` 保留原始 timestamp、line、labels，并从 Loki 纳秒时间戳精确生成
`timestamp_utc`，包含 UTC Z 和需要时的 9 位小数；不要使用 line 内的无时区时间
计算与 commit 的精确间隔。近期提交日期使用 committer.date，区分 author 日期。

调查顺序：日志和依赖证据支持应用层异常时，先查近期提交，再查运行版本，然后
查疑似引入逻辑的 diff；仅在缺 patch、截断、需上下文或需确认当前运行逻辑时读源码。
Prompt 区分提交存在、实例版本自报、进程启动、代码修改、源码存在和路径实际执行。
代码引入条件与运行时触发条件必须分开；13 次工具预算、7 轮和每轮剩余次数提示保留。

运行方式见[回归验证](#回归验证)。

## 多信号告警升级

- [架构、规则与扩展指南](docs/MULTI_SIGNAL_ALERTS_GUIDE_2026-10-08_18-17-52.md)
- [单元、规则及真实集成验证](docs/MULTI_SIGNAL_ALERTS_VALIDATION_2026-10-08_18-24-41.md)

## Durable Runtime 与人类介入

- [持久化调查、恢复、预算及 CLI 使用指南](docs/DURABLE_AGENT_RUNTIME_GUIDE.md)
- [Runtime 稳定性与维护性验收](docs/RUNTIME_STABILITY_VALIDATION_2026-10-10_17-40-32.md)
- [单元、跨进程及真实模型验收记录](docs/DURABLE_AGENT_RUNTIME_VALIDATION.md)

## 本地 Web 工作台

工作台提供总览、Incident/Session 列表与详情、实时调查事件，以及 Remediation 的申请、审批、受控执行、独立业务验证和补偿关联。
API 与前端独立启动；页面和 API 都不会启动第二份 Worker。

在项目根目录的第一个终端启动 API：

```powershell
python -B -m web_api
```

在第二个终端启动前端：

```powershell
Set-Location frontend
npm ci
npm run dev
```

使用 Node.js 24，访问 [本地工作台](http://127.0.0.1:5173)。默认 API 为 127.0.0.1:8010，
写操作默认关闭。配置后端 `INCIDENT_AGENT_WEB_OPERATORS` 后，持有 `investigate` 权限的操作身份可在 Incident 详情发起调查，在 Session 详情回复待答请求。发起调查沿用该 Incident 的既有预算。回复提交后进入 Runtime 队列，由 Worker 读取并作为调查线索使用。Remediation 的申请、审批和执行仍需要各自的权限，并由既有审批流程校验。默认 Compose 演示提供只读访问。后端代码或操作授权配置变化后，需要重新加载 API。

新增补偿资格、阻断语义、权限配置、逐文件变更和离线验证结果见
[安全补偿闭环与 Web 工作台交付说明](docs/COMPENSATION_WORKBENCH_2026-10-22_19-02-52.md)。当前未注册真实可执行的安全补偿动作，缺少可信目标时会持久化阻断申请。

目录、页面对应 API、替代端口、测试和安全限制见
[Web 工作台使用指南](docs/WEB_WORKBENCH_GUIDE_2026-10-11_12-17-36.md)；
[FastAPI 学习说明](docs/FASTAPI_LEARNING_2026-10-11_11-58-48.md) 已修正默认端口和 Incident 状态筛选。
