<div align="center">

# Incident Agent

**面向微服务运维场景的可恢复 SRE 故障调查与受控处置工作台**

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-REST%20%2B%20SSE-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Durable Runtime](https://img.shields.io/badge/Durable%20Runtime-Checkpoint%20%2B%20HITL-1C3C3C)](#核心特性)
[![MCP](https://img.shields.io/badge/MCP-stdio%20Read--Only-4B5563)](https://modelcontextprotocol.io/)
[![React](https://img.shields.io/badge/React-19%20%2B%20TypeScript-61DAFB?logo=react&logoColor=0B1220)](https://react.dev/)
[![Docker Compose](https://img.shields.io/badge/Docker%20Compose-11%20Services-2496ED?logo=docker&logoColor=white)](https://docs.docker.com/compose/)
[![Runtime regression](https://github.com/yuj1ng1/incident-agent/actions/workflows/runtime-tests.yml/badge.svg?branch=main)](https://github.com/yuj1ng1/incident-agent/actions/workflows/runtime-tests.yml)

[核心特性](#核心特性) · [系统架构](#系统架构) · [评测与压测成果](#核心量化成果) · [快速启动](#快速启动) · [项目文档](#文档导航)

</div>

---

## 项目简介

Incident Agent 是一套**可私有化部署、可中断恢复、证据约束与审批隔离**的 SRE 故障调查与受控处置工作台，打通「**Prometheus 多信号告警感知 + Loki/指标/版本/源码受控取证 + MySQL 混合 Runbook RAG + 双向人工介入（HITL）+ 独立 Remediation 审批执行与业务恢复验证**」运维闭环。

- **值班工程师（SRE）视角**：Prometheus `firing` 告警在确定性预算内自动触发持久化调查，可在 React 工作台通过 SSE 实时追踪取证时间线、补充人工线索或回复 Agent 待答请求，点击回答中的内联引用即可直达高亮的已发布 Runbook 原文行（如 [原文行高亮示例](docs/assets/stage2-tool-scope-20261122-r1/version-highlight.png)）。
- **平台运维与评审视角**：故障调查与正式处置严格分界，修复提案的申请、审批、受控执行、独立业务验证与补偿均受后端独立分权与状态机保护；支持无密钥一键 Compose 演练、只读 stdio MCP 接入，并在「评测摘要」页核验检索、诊断对照与共享 MySQL 并发压测三组版本化基线。

---

## 核心特性

| 能力模块 | 核心工程实现 |
| :--- | :--- |
| **可恢复调查运行时（Durable Runtime）** | 基于 MySQL 8.4 权威持久化与显式状态机（`CREATED` → `QUEUED` → `RUNNING` → `WAITING_RETRY` / `WAITING_HUMAN` / `PAUSED` → 终态），通过租约与 Fencing Token 防止双领取；支持 Checkpoint 断点续跑、服务重启回读对账、全局模型认证/余额故障阻塞与确定性预算护栏（单次尝试上限 7 轮模型 / 13 次工具，同 Incident 累计上限 3 次尝试 / 21 轮模型 / 39 次工具 / 8 次恢复）。 |
| **多源受控取证与服务能力注册表** | 统一 `ServiceRegistry` 声明服务的健康、Prometheus 指标 Profile、Loki 日志、运行版本（`/version`）、源码仓库白名单与业务恢复探针；`ToolManager` 按会话作用域动态裁减可见工具与能力视图（11 项本地只读工具 + 3 项受限 GitHub 源码只读工具），严格区分 `ok`、`no_data` 与 `tool_error`，禁止模型构造任意路径或高危执行。 |
| **版本化 Runbook 知识库与混合 RAG** | 复用平台 MySQL 存储文档、不可变版本与 Markdown 标题/行号切片，支持 `(document_id, content_sha256)` 幂等发布与失败回滚保护；在单服务已发布版本内结合 InnoDB `FULLTEXT ngram` + 精确错误码/标识匹配 + Python 精确余弦（默认离线 256 维 `offline-ngram-v1`，可插拔 OpenAI 兼容 Embedding）+ RRF 融合，零召回废弃草稿 SOP，并在 `search_runbooks` 显式标记 `authoritative_for_current_state=False`。 |
| **双向 HITL、实时 SSE 与独立审批边界** | Web 工作台与 CLI 共用幂等 `command_id` 命名空间，人工发起调查与回复先持久化再由 Worker 在安全执行点消费，作为调查线索而非监控事实；`GET /api/sessions/{id}/events` 经 Nginx 无缓冲反代推送已提交事件并支持 `Last-Event-ID` 断线续传；正式修复统一由独立 `RemediationStore` 与五维本地分权（`request` / `approve` / `execute` / `investigate` / `knowledge_write`）把关，业务恢复以独立无副作用探针（`order_read_query`）为准。 |
| **只读 stdio MCP 与可复现评测体系** | 基于官方 `mcp==2.3.0` Python SDK 提供独立 `python -m mcp_server` stdio 服务，仅暴露 `query_metric_range` 与 `check_service_health` 两项只读白名单工具（严格 Schema、服务白名单、10 秒超时、4 并发槽与 32 KiB 脱敏输出上限）；内置检索评测器、M4.1 离线诊断对照运行器与 M4.2 共享 MySQL 低/中/高三档并发压测框架，并在 `/evaluations` 展示三份带 SHA-256 校验的只读历史快照。 |

---

## 系统架构

### 总体架构

```mermaid
flowchart LR
    Order["订单服务与 PostgreSQL"] -->|"指标与 Exporter"| Prom["Prometheus"]
    Order -->|"应用日志"| Alloy["Alloy → Loki"]
    Prom -->|"告警快照"| Monitor["IncidentMonitor"]
    Monitor -->|"入队与冷却控制"| Runtime["InvestigationManager / Worker"]
    Runtime -->|"预算与 Checkpoint"| Agent["Agent 与模型 / 离线回放"]
    Agent --> Tools["ToolManager 会话作用域校验"]
    Tools --> Evidence["指标 / 日志 / 健康 / 版本 / 源码取证"]
    Tools --> RAG["Runbook 混合 RAG（ngram + 向量 + RRF）"]
    Prom -.-> Evidence
    Alloy -.-> Evidence
    MCP["stdio 只读 MCP（2 项白名单工具）"] -->|"区间指标与健康"| Evidence
    Runtime -->|"16 张 InnoDB 权威表"| DB[("MySQL 8.4")]
    RAG -->|"已发布文档与切片"| DB
    Monitor -->|"告警解除后"| Recovery["RecoveryWorker 独立业务验证"]
    Recovery -->|"业务恢复记录"| DB
    DB --> API["FastAPI 网关（REST & SSE）"]
    Snapshots["3 份只读评测快照"] --> API
    API -->|"Nginx 无缓冲反代"| UI["React 19 调查工作台"]
    UI -->|"人工调查与回复（command_id 幂等）"| Runtime
    UI -->|"提案 / 审批 / 执行（独立分权）"| Rem["Remediation 独立审批与审计"]
    Rem --> DB
```

### 告警调查、人工介入与独立处置时序

```mermaid
sequenceDiagram
    participant Obs as Prometheus / Loki
    participant Mon as IncidentMonitor & Worker
    participant Agent as Agent & ToolManager
    participant DB as MySQL 8.4
    participant API as FastAPI & React 工作台
    actor Ops as 值班工程师 / 审批人

    Obs->>Mon: 轮询捕获 HighHttp5xxRate (firing)
    Mon->>DB: 创建/关联 Incident 并入队 Session (QUEUED)
    Mon->>DB: 通过租约 + Fencing Token 领取 Session (RUNNING)
    Mon->>Agent: 注入会话工具作用域与剩余预算
    Agent->>Obs: 调用指标、Loki 日志、健康与 /version 取证
    Agent->>DB: 调用 search_runbooks 检索已发布 Runbook 切片
    Mon->>DB: 持久化 Checkpoint 与已提交事件
    DB-->>API: GET /api/sessions/{id}/events (SSE + Last-Event-ID)
    API-->>Ops: 实时渲染取证时间线与 Runbook 原文行定位
    opt Agent 需要补充线索（HITL）
        Mon->>DB: 创建 HumanRequest 并挂起为 WAITING_HUMAN
        Ops->>API: 提交幂等回复（command_id）
        API->>DB: 落盘人类线索（不授予修复权限）
        Mon->>DB: 安全执行点消费线索并从 Checkpoint 续跑
    end
    Mon->>DB: 输出带精确 Runbook 引用的结论并归档 (COMPLETED)
    Note over API,Ops: 调查建议与正式处置严格隔离，恢复操作走独立审批链路
    Ops->>API: 凭独立权限审批并执行 RemediationProposal
    Obs->>Mon: 检测到告警解除 (alert_state=cleared)
    Mon->>DB: RecoveryWorker 独立执行 order_read_query 验证业务恢复并落库
```

---

## 核心量化成果

> [!NOTE]
> 以下三组归档快照（检索、M4.1 诊断、M4.2 负载）均可在工作台 `/evaluations` 或 `GET /api/evaluations` 只读查看，且均为 `real_model_requests=0`（确定性离线向量或回放决策）；2026-11-23 单次真实 DeepSeek RAG 联调单独列示在折叠区，不外推为批量真实模型准确率。

### 1. Runbook 混合检索基线（16 份手册 · 80 切块 · 30 条标注查询）

基于 [`knowledge/corpus/`](knowledge/corpus/) 的 16 份脱敏运维手册（13 份已发布共 67 个切片 + 3 份废弃草稿共 13 个切片）与 [`knowledge/eval/queries.json`](knowledge/eval/queries.json)（30 条查询，含 25 条正例与 5 条 `no_match`），在隔离 MySQL 8.4.13 与默认离线 256 维 `offline-ngram-v1`、`top_k=5` 下实测（归档 [`evaluation/baselines/stage2_retrieval_v1.json`](evaluation/baselines/stage2_retrieval_v1.json)）：

| 检索方式（`all` 30 条） | Recall@5 | MRR | 无匹配准确率 | 废弃/禁用命中 | P95 (ms) | 平均候选切片数 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `mysql_ngram`（InnoDB 全文 + 精确标识） | 25/25 (100%) | 0.940 | 5/5 | 0/30 | 8.63 | 12.07 |
| `vector_cosine`（离线 256 维余弦） | 18/25 (72%) | 0.650 | 5/5 | 0/30 | 16.64 | 10.40 |
| **`hybrid_rrf`（默认混合 RRF 融合）** | **25/25 (100%)** | **0.940** | **5/5** | **0/30** | **20.87** | **22.47** |
| `offline_bm25`（离线词法对照） | 25/25 (100%) | 0.940 | 5/5 | 0/30 | 0.98 | 29.13 |

- **策略选择依据**：纯离线字符向量在旧文档查询与中文改写（`q14`–`q20`）上漏掉 7 条正例；默认 `hybrid_rrf` 在无密钥模式下保持 **Recall@5 25/25、MRR 0.940、废弃 SOP 0/30、P95 20.87 ms**，且配置外部 OpenAI 兼容语义 Embedding 后可直接由向量路补强语义召回。

### 2. M4.2 共享 MySQL 并发负载优化前后对比（低 / 中 / 高三档 · 4,868 条操作观测）

使用固定种子与同套夹具在共享单库 MySQL 8.4.13 中混合运行只读检索（每档 192 次）、Worker 领取与调查（每档 12 个目标）、双倍幂等人工命令与断线重连 SSE（Before 2,497 条 + After 2,371 条观测，`real_model_requests=0`，归档 [`evaluation/baselines/m4_2_load_v1.json`](evaluation/baselines/m4_2_load_v1.json)）：

| 并发档位（检索 / Worker / 命令 / SSE） | 死锁 Before → After | 调查完成 Before → After | 总时长 (s) Before → After | 并发检索 P95 (ms) Before → After | Worker 领取 P95 (ms) Before → After | 50 ms 慢查询增量 | SSE 丢失 / 重复 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **低档**（2 / 2 / 4 / 2） | 3 → **0** | 12/12 → **12/12** | 35.62 → **27.72** | 251.09 → **190.93** | 200.28 → **47.99** | 8 → 14 | 0 / 0 |
| **中档**（6 / 4 / 8 / 6） | 4 → **0** | 12/12 → **12/12** | 40.84 → **25.73** | 779.02 → **506.60** | 137.08 → **167.95** | 14 → 22 | 0 / 0 |
| **高档**（12 / 8 / 16 / 12） | 11 → **0** | 11/12 → **12/12** | 99.36 → **43.17** | 3124.27 → **2692.17** | 266.96 → **175.63** | 14 → 41 | 0 / 0 |

- **并发锁与连接治理收益**：统一投影确认与 Worker 的 Session 行锁顺序、`runtime_coordination` 直接 `SELECT ... FOR UPDATE`、按需复核租约并将只读路径收敛为显式 `REPEATABLE READ, READ ONLY` 事务后，三档自然死锁由 **`3 / 4 / 11` 清零至 `0 / 0 / 0`**，高档总时长由 `99.36s`（含 1 次 90s 排空超时）降至 `43.17s`，After 阶段 **1,003 条 SSE 事件与 36 次断线续传零丢失、零重复**。
- **诚实记录的容量边界**：高档 50 ms 慢查询增量升至 41、并发只读检索 P95 为 `2,692.17 ms`、SSE 实时 / 断线补齐 P95 分别为 `1,078.31 ms` 与 `3,412.10 ms`；当前仅覆盖单机小语料短批次，生产大语料线性向量扫描与高档尾延迟仍是已知边界。

### 3. M4.1 离线诊断对照基线（8 个冻结案例 × 2 组 · 16 个独立 Session）

在 [`evaluation/cases/m4_1_v1.json`](evaluation/cases/m4_1_v1.json)（5 条已知根因 + 3 条证据不足案例）上使用相同告警、观测与预算，仅在工具作用域内切换 `search_runbooks`（归档 [`evaluation/baselines/m4_1_v1.json`](evaluation/baselines/m4_1_v1.json)，`real_model_requests=0`）：

| 对照组 | 根因命中 | 证据不足正确保留 | 有效引用（坐标/发布态核验） | 废弃 SOP 引用 | 工具执行 / 模型轮次 | 端到端 P50 / P95 (ms) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `no_rag` | 5/5 | 3/3 | 0/0（不适用） | 0 | 46 / 16 | 2,961.57 / 3,802.97 |
| `with_rag` | 5/5 | 3/3 | **6/6** | **0** | 54 / 24 | 3,679.95 / 4,540.85 |

- 两组均通过完整持久化、引用坐标校验与防过度推断检验（且跨干净容器复跑 `content_sha256` 完全一致）；因决策层为确定性脚本，两组根因成绩相同不用于宣称真实模型准确率提升。

<details>
<summary>展开查看 2026-11-23 单次真实 DeepSeek RAG 闭环联调明细与检索 dev / holdout 分集数据</summary>

#### 2026-11-23 单次真实 DeepSeek RAG 联调（`deepseek-flash`）

在隔离 Compose 环境中触发真实 `HighHttp5xxRate` 告警，经 `IncidentMonitor → Worker → Agent(LOCAL_READ_ONLY_TOOLS) → ModelClient → ToolManager` 完成唯一一次真实 Attempt（耗时 `71.993s`，详见 [单次真实模型验收报告](docs/STAGE2_REAL_MODEL_ACCEPTANCE_2026-11-23_14-33-46.md)）：

| 核验维度 | 实测结果 |
| :--- | :--- |
| 请求与工具预算 | 6 轮请求全部 `HTTP 200 / completed`，13 次工具执行（12 次模型调用 + 1 次自动 `/version` 预探针），0 次未发布工具请求 |
| Token 与预计数对账 | 输入 `90,594` Token（缓存命中 `26,240`，逐轮预计数与官方 `input_tokens` 差值全为 `0`），输出 `9,911` Token（含推理 `7,675`），费用未记录 |
| 引用与语义审查 | 最终正文含 1 条精确内联引用 `order-service-high-http-5xx@ver-49ac7a996550d3f421e8bfc1#L46-L51`（与已发布原文逐字一致），废弃 SOP 引用 `0`，工作台点击高亮及 MySQL 重启前后 7 张表回读完全一致 |
| 边界说明 | 仅此单次历史真实模型样例，未进行批量真模型对照，未执行真人审批处置 |

#### Runbook 检索 `dev` / `holdout` 分集数据

| 数据集（正例 / 无匹配） | `mysql_ngram` Recall@5 / MRR | `vector_cosine` Recall@5 / MRR | `hybrid_rrf` Recall@5 / MRR / P95 | `offline_bm25` Recall@5 / MRR |
| :--- | ---: | ---: | ---: | ---: |
| `dev`（13 / 2） | 1.000 / 0.885 | 0.846 / 0.846 | **1.000 / 0.885 / 18.72 ms** | 1.000 / 0.885 |
| `holdout`（12 / 3） | 1.000 / 1.000 | 0.583 / 0.438 | **1.000 / 1.000 / 19.08 ms** | 1.000 / 1.000 |

</details>

---

## 技术栈与目录结构

| 层级 | 核心技术 |
| :--- | :--- |
| **前端工作台** | React 19 · TypeScript · Vite 8 · React Router 7 · Lucide React · `react-markdown` · Vitest · `fetch` + `ReadableStream` SSE 续传 |
| **后端与运行时** | Python 3.12 · FastAPI · Uvicorn · Pydantic v2 · SQLAlchemy 2.0 · PyMySQL · Alembic · OpenAI SDK · 官方 MCP Python SDK (`mcp==2.3.0`) |
| **观测与检索** | Prometheus · Grafana Loki & Alloy · PostgreSQL Exporter · MySQL InnoDB `FULLTEXT ngram` · 离线/可插拔 Embedding + RRF 融合 |
| **存储与部署** | MySQL 8.4（16 张 InnoDB 业务与知识库表，Alembic 迁移 0001–0006） · 被观测示例库 PostgreSQL · Nginx 同源反代（关闭 SSE 缓冲） · Docker Compose 11 服务编排 |

```text
incident-agent/
├── compose.yaml                  # 编排 mysql + migrate + order-db/exporter/service + prometheus/loki/alloy + monitor + api + frontend
├── main.py                       # 显式装配与启停入口（监控轮询、调度器、Worker 与恢复验证，普通导入无副作用）
├── runtime_cli.py                # 调查运行时 CLI（查询 Session/Incident、回复人工请求、模型解封与人工重开）
├── remediation_cli.py            # 独立修复审批、受控执行与审计 CLI
├── config.py / .env.example      # 预算上限、服务视图与密钥/数据库/Embedding 配置模板
├── monitor/ & alert_*.py         # Prometheus 告警轮询、解析、稳定 Fingerprint、候选关联与再调查冷却
├── investigation/                # Durable Runtime（状态机、租约/Fencing、Checkpoint、事件游标、HITL 与投影对账）
├── agent/ & model_client/        # 证据约束调查循环、DeepSeek/OpenAI 适配、本地 Token 预计数与无密钥 demo_replay
├── tools/ & clients/ & services/ # ServiceRegistry、ToolManager 会话作用域控制与 Prometheus/Loki/GitHub/健康客户端
├── knowledge/                    # Markdown 切片、版本发布、混合 RRF 检索、16 份 Runbook 语料与 30 条检索标注
├── remediation/ & recovery/      # 独立修复提案、审批、受控执行、补偿状态机与无副作用业务恢复验证
├── mcp_server/                   # 独立 stdio 只读 MCP 服务（query_metric_range / check_service_health）
├── web_api/ & frontend/          # FastAPI 网关（REST + SSE + 本地五维分权）与 React 19 调查工作台
├── db/ & migrations/             # MySQL 8.4 表元数据（16 张表）、Alembic 迁移链（0001–0006）与历史数据导入校验
├── evaluation/                   # M4.1 离线诊断对照、M4.2 共享库并发压测与 3 份只读历史基线快照
├── deploy/ & scripts/            # 多阶段 Dockerfile、Nginx/Prometheus/Loki/Alloy 配置与端到端演示验收脚本
└── docs/ & tests/                # 99 个后端测试文件、前端测试与全阶段开发计划/架构指南/验收报告
```

---

## 快速启动

### 1. 一键无密钥拉起 11 服务演示栈（Docker Compose）

在干净目录打开 PowerShell 7（需 Docker Linux 容器与支持 `--wait` 的 Compose，无需创建 `.env`；确认网段 `172.30.193.0/24` 与回环端口 `24843` / `24844` 空闲）：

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

# 构建并拉起 11 个容器，校验就绪并幂等导入 16 份 Runbook 手册
docker compose -p $p up --build -d --wait --wait-timeout 240
if ($LASTEXITCODE -ne 0) { throw 'Check this Compose project before continuing' }
Invoke-RestMethod http://127.0.0.1:24843/readyz
docker compose -p $p exec -T api python -c "from knowledge.evaluator import main; main()" --split all
```

启动后访问：
- **[调查工作台](http://127.0.0.1:24843)**：查看总览、Incidents、Sessions、知识库（16 份手册：13 已发布 / 3 草稿）与 Remediations（默认只读模式）；
- **[只读评测摘要](http://127.0.0.1:24843/evaluations)**：查看检索、M4.1 诊断对照与 M4.2 共享库负载三组历史基线（接口 `GET /api/evaluations`）。

### 2. 触发订单 5xx 演练、核对引用与重启回读

使用 Python 3.12 在**该隔离项目**内执行端到端演练（自动注入并恢复订单 5xx 故障、核对告警/指标/日志/Runbook 引用与独立业务查询，并重启本项目 MySQL 校验持久化一致性）：

```powershell
python -B scripts/stage1_demo_acceptance.py --project $p --web-port 24843 --order-port 24844 --require-runbook
```

在工作台 `Sessions` 中点击手册引用即可跳转高亮对应原文行，并在脚本输出中核对 `alert_state=cleared`、`business_recovery=verified`、`fault_flag_restored=true`。演练结束后停止或彻底清理隔离项目：

```powershell
# 仅停止容器并保留卷
docker compose -p $p down
# 彻底删除本轮演示容器与数据卷
docker compose -p $p down -v
```

### 3. 运行模式切换、stdio 只读 MCP 与本地工作台

| 运行方式 | 启动 / 配置方式 |
| :--- | :--- |
| **无密钥 Compose 演示（默认）** | `INCIDENT_DEMO_MODEL_MODE=demo_replay`，不配置 `.env`，工作台默认只读，查询真实本地 Prometheus / Loki / MySQL。 |
| **stdio 只读 MCP 接入** | 演示栈运行期间在客户端配置命令 `docker compose -p $p exec -T api python -m mcp_server`（本地已配端点可直接 `python -m mcp_server`）；Windows 客户端若过滤环境需允许 Docker CLI 读取 `ProgramFiles`。仅开放 `order-service` / `order-db` 与 `check_service_health` / `query_metric_range` 两项只读工具。 |
| **本地前后端开发与授权写入** | 终端 1 运行 `python -B -m web_api`（默认 `127.0.0.1:8010`），终端 2 在 `frontend/` 执行 `npm ci && npm run dev`（Node 24，访问 `http://127.0.0.1:5173`）；在后端设置 `INCIDENT_AGENT_WEB_OPERATORS` 启用本地写权限（`investigate` / `knowledge_write` / `request` / `approve` / `execute`），切勿写入前端环境变量。 |
| **独立部署与真实模型 / 源码取证** | Python 3.12 安装 `requirements.lock.txt`，复制 `.env.example` 为 `.env`，填写 MySQL 8.4 连接串 `INCIDENT_AGENT_DATABASE_URL` 并执行 `python -m alembic upgrade head`；按需配置 `DEEPSEEK_API_KEY`、`GITHUB_TOKEN`（仅需目标仓库 Contents 只读权限）及可选 `INCIDENT_AGENT_EMBEDDING_*` 后运行 `python main.py`。 |

<details>
<summary>展开查看独立部署迁移、Runtime CLI 常用操作与代码级取证工具说明</summary>

#### 独立部署初始化（Python 3.12 + MySQL 8.4）

```powershell
python -m pip install -r requirements.lock.txt
if (-not (Test-Path -LiteralPath .env)) { Copy-Item .env.example .env }
$env:INCIDENT_AGENT_DATABASE_URL = 'mysql+pymysql://incident_agent:CHANGE_ME@127.0.0.1:13308/incident_agent?charset=utf8mb4'
python -m alembic upgrade head
python main.py
```

#### Runtime CLI 调查查询与人工介入

```powershell
python -B runtime_cli.py list-sessions
python -B runtime_cli.py show-session ses-替换为真实ID
python -B runtime_cli.py show-incident inc-替换为真实ID
python -B runtime_cli.py list-human-requests
python -B runtime_cli.py answer-human-request ses-替换为真实ID --request-id req-替换为真实ID --actor 本地操作员 --text '回答内容'
# 全局模型认证/余额阻塞恢复后显式解封，或人工重开终态 Session（同 command-id 幂等）
python -B runtime_cli.py unblock-model --actor 本地操作员
python -B runtime_cli.py reopen ses-替换为真实ID --actor 本地操作员 --reason '原因已处理，重新授权有限调查' --command-id reopen-001
```

- `--store` 接收 MySQL URL（默认读取 `INCIDENT_AGENT_DATABASE_URL`）；`--incidents`、`--remediations` 参数置于子命令之前。正式修复批准与执行统一使用独立 `remediation_cli.py`。
- 源码级只读取证工具：`get_running_version`（读取 `/version` 自报 SHA 与启动时间）、`get_commit_diff`（受 `CODE_REPOSITORIES` 白名单与 15 文件 / 24,000 字符上限约束）与 `get_source_file`（拒绝目录穿越与二进制，最多 20,000 字符；大文件仅读受限前缀并显式标记截断）；`query_logs` 保留 Loki 纳秒精度 `timestamp_utc`。

</details>

### 4. 命令行复跑检索、诊断对照与并发压测

```powershell
# 1. 复跑 Runbook 混合检索评测（支持 --split all | dev | holdout）
docker compose -p $p exec -T api python -c "from knowledge.evaluator import main; main()" --split all

# 2. 在独立非 3306 空 MySQL 复跑 M4.1 离线诊断对照并校验 content_sha256
docker run --rm --network "container:$db" -e INCIDENT_AGENT_DATABASE_URL `
  --mount "type=bind,source=$out,target=/results" "$p-runtime:local" `
  python -m evaluation --output /results/m41.json --compare evaluation/baselines/m4_1_v1.json

# 3. 在含 .git 的检出与隔离依赖环境中复跑 M4.2 共享 MySQL 低/中/高三档负载（可加 --level low）
python -B -m evaluation.load_test --output "$out/m42.json" --observations "$out/m42.jsonl"
```

隔离评测库建库、迁移、回查与彻底清理的完整 PowerShell 剧本见 [第三方复现指南](docs/STAGE4_DELIVERY_AND_REPRODUCIBILITY_2026-12-12_10-36-20.md)。

---

## 工程验证与测试

- **CI 与后端隔离回归**：GitHub Actions（[`.github/workflows/runtime-tests.yml`](.github/workflows/runtime-tests.yml)）在 `main` 上执行三项自动化门禁（Linux MySQL 8.4 全量回归与 agent 镜像语料校验、Windows 独立 MySQL 8.4 修复边界专项、前端测试与构建）；本地运行隔离测试需配置专用 `INCIDENT_AGENT_TEST_DATABASE_URL` 后执行 `python -B -m pytest tests -q --disable-warnings`（自动创建并清理 `ia_test_*` schema；阶段 1 全量基线记录 2,818 passed、105 skipped、190 subtests，M4.3 交付组合回归 182/182 passed）。
- **前端工程门禁与浏览器验收**：Node.js 24 下运行 `npm test`（M4.3 交付记录 10 个文件、**121/121 passed**）与 `npm run build`（`tsc --noEmit && vite build` 零报错），JSON / SSE 契约测试与后端严格同步；Playwright 驱动真实 Edge 实测 1440×900 与 390×844 布局零溢出、零控制台报错，覆盖 SSE 断线续传补齐、权限拦截与 Runbook 原文行高亮。
- **已诚实记录的验证边界与已知限制**：三组工作台历史评测快照均为 `real_model_requests=0`，真实模型表现目前仅有 2026-11-23 单次 DeepSeek 联调样例、尚未开展大样本真实模型批量对照；真人签字审批、真实外部语义 Embedding API、生产多机长稳容量与真实可执行安全补偿动作尚未验证（当前缺少可信补偿目标时会持久化阻断申请）；Runtime、Incident 与 Remediation 共用 MySQL Schema 但各自使用独立事务，通过幂等投影对账。

---

## 文档导航

- **架构与总入口**：[四阶段开发路线图](docs/INCIDENT_AGENT_DEVELOPMENT_PLAN_2026-11-11_10-49-02.md) · [M4.3 总交付与第三方复现指南](docs/STAGE4_DELIVERY_AND_REPRODUCIBILITY_2026-12-12_10-36-20.md) · [完整项目说明](docs/PROJECT_GUIDE_2026-10-07_18-16-15.md) · [Web 工作台使用指南](docs/WEB_WORKBENCH_GUIDE_2026-10-11_12-17-36.md)
- **核心专题指南**：[Durable Runtime 指南](docs/DURABLE_AGENT_RUNTIME_GUIDE.md) · [服务注册指南](docs/SERVICE_REGISTRY_GUIDE_2026-10-08_10-41-45.md) · [多信号告警指南](docs/MULTI_SIGNAL_ALERTS_GUIDE_2026-10-08_18-17-52.md) · [修复与审批流程指南](docs/REMEDIATION_GUIDE_2026-10-07_19-04-33.md) · [开发协作约定（AGENTS）](AGENTS.md)

<details>
<summary>展开查看完整分阶段开发与验收归档（按演进阶段正序）</summary>

1. **基座、Runtime 与安全边界**：[回归测试报告](docs/REGRESSION_REPORT_2026-10-06_14-32-43.md) · [代码证据报告](docs/CODE_EVIDENCE_REPORT_2026-10-07_17-04-57.md) · [修复验证报告](docs/REMEDIATION_VALIDATION_2026-10-07_19-07-56.md) · [服务注册验证](docs/SERVICE_REGISTRY_VALIDATION_2026-10-08_10-43-29.md) · [多信号告警验证](docs/MULTI_SIGNAL_ALERTS_VALIDATION_2026-10-08_18-24-41.md) · [Runtime 质量修复验证](docs/RUNTIME_QUALITY_FIX_VALIDATION_2026-10-09_19-01-18.md) · [CI 与 Remediation 安全恢复验证](docs/CI_REMEDIATION_SAFETY_VALIDATION_2026-10-10_14-14-13.md) · [Runtime 稳定性验收](docs/RUNTIME_STABILITY_VALIDATION_2026-10-10_17-40-32.md) · [Durable Runtime 验收](docs/DURABLE_AGENT_RUNTIME_VALIDATION.md) · [FastAPI 说明](docs/FASTAPI_LEARNING_2026-10-11_11-58-48.md) · [安全补偿闭环与工作台交付](docs/COMPENSATION_WORKBENCH_2026-10-22_19-02-52.md)
2. **MySQL 8.4 迁移与历史导入**：[Remediation MySQL 迁移](docs/REMEDIATION_MYSQL_MIGRATION_2026-11-14_10-43-33.md) · [历史数据导入与一致性校验](docs/LEGACY_DATA_IMPORT_2026-11-14_10-42-54.md) · [双版本 MySQL 真实验收](docs/MYSQL_DUAL_VERSION_ACCEPTANCE_2026-11-15_12-20-55.md)
3. **阶段 1｜部署与迁移闭环**：[部署与迁移验收](docs/STAGE1_ACCEPTANCE_2026-11-15_14-50-13.md) · [部署手册](docs/STAGE1_DEPLOYMENT_GUIDE_2026-11-21_10-31-39.md) · [P95 补测与演示复验](docs/STAGE1_REPAIR_AND_DEMO_ACCEPTANCE_2026-11-21_11-29-58.md)
4. **阶段 2｜运维知识库与 RAG**：[知识库与混合检索验收](docs/STAGE2_KNOWLEDGE_ACCEPTANCE_2026-11-21_14-38-26.md) · [单次 DeepSeek 真实 RAG 联调验收](docs/STAGE2_REAL_MODEL_ACCEPTANCE_2026-11-23_14-33-46.md) · [检索基线 JSON](evaluation/baselines/stage2_retrieval_v1.json)
5. **阶段 3｜实时工作台与只读 MCP**：[M3.2 SSE 与人工调查验收](docs/STAGE3_M3_2_WORKBENCH_ACCEPTANCE_2026-12-01_16-34-32.md) · [M3.3 stdio 只读 MCP 验收](docs/STAGE3_M3_3_MCP_ACCEPTANCE_2026-12-02_18-48-27.md)
6. **阶段 4｜评测、负载与交付**：[M4.1 离线诊断对照基线](docs/STAGE4_M4_1_EVALUATION_BASELINE_2026-12-03_17-06-41.md) · [诊断基线 JSON](evaluation/baselines/m4_1_v1.json) · [M4.2 共享 MySQL 并发负载验收](docs/STAGE4_M4_2_SHARED_DB_LOAD_2026-12-04_15-57-47.md) · [负载快照 JSON](evaluation/baselines/m4_2_load_v1.json) · [M4.3 总交付与复现指南](docs/STAGE4_DELIVERY_AND_REPRODUCIBILITY_2026-12-12_10-36-20.md)

</details>
