# 阶段 2 工具作用域一致性修复与真实 RAG 闭环复验

**代码修复、受影响离线回归、隔离知识库与 Mock/门禁验收、单次 DeepSeek 真实 RAG 闭环、工作台点击高亮及独立业务恢复全部通过。** 本次针对上一轮“请求体工具清单与系统源码提示不一致导致第 3 轮触发 `tool_call_protocol_invalid`”的缺陷（见本地上轮记录 `docs/STAGE2_REAL_MODEL_ACCEPTANCE_2026-11-22_10-27-38.md`），让模型可见的工具列表、能力视图和调查指令在 `Agent` / `ToolManager` / `Worker` 共用同一会话作用域。2026-11-23 的唯一一次真实 Attempt 发送 6 轮（均为 `completed`，输入 Token 差值全为 0），模型自主调用 Prometheus、Loki 与 `search_runbooks` 并遵守无源码能力边界，在工具预算耗尽后于第 6 轮无工具输出自然 `COMPLETED` 总结，正文包含 1 条指向已发布原文的精确内联引用，0 条废弃 SOP 引用。

## 问题核实与最小代码改动

- 已核对本地上轮 `docs/assets/stage2-closeout-20261121-r1/freeze.json`、`reconciliation.json` 及隔离报文：上一轮唯一真实 Attempt 共发送 3 轮，预计数与官方 `input_tokens` 均为 `[10399, 15284, 14881]`（差值 0），第 3 轮模型请求了未发布的 `get_commit_diff` 与 `get_recent_code_changes` 并被门禁阻断，两项工具 0 执行，Session 结束于 `EXHAUSTED`，未调用 `search_runbooks`。
- **[ToolManager](../tools/tool_manager.py)**：新增 `LOCAL_READ_ONLY_TOOLS`、`SOURCE_TOOLS`、`ToolManager(allowed_tools=...)`、`has_explicit_scope`、`is_tool_allowed`、`describe_service_capabilities` 与 `scope_capabilities`。`run_tool` 对未开放工具返回 `tool_not_allowed` 且零执行；`get_service_capabilities` 按会话作用域裁减 `source`、`providers.source` 与 `source_paths`，并附带 `session_disabled_capabilities` 与 `session_capability_note`，同时保留 `ServiceRegistry` 与 `get_service_capabilities` 的原始服务配置语义及源码开放场景兼容。
- **[Agent](../agent/agent.py)**：新增 `_strip_source_tool_guidance`、`allowed_tools` 透传与 `_scope_investigation_hints`。在使用完整调查提示或显式作用域时，无源码能力则裁剪系统源码规则与 GitHub 引导并明确声明“本次会话无源码取证能力”，且按本轮是否发布工具与 `search_runbooks` / `request_human_input` 实际发布状态动态生成指引；对未设 `allowed_tools` 且无源码提示、无 `search_runbooks` 的冻结协议测试保持原有字符串契约兼容。
- **[Worker](../investigation/worker.py)**：`_validate_tool` 与自动版本预探针 `get_running_version` 均遵守 `tool_manager.is_tool_allowed`。保留原有 `max_output_tokens=8192` / `reasoning=None` 默认值、15 秒实时 TTL、`chain_fresh` 与 `evidence_rebuild` 手册坐标保留策略，以及未修改的 `prompts/agent_prompt.py` 与 `temp_test.py`。

## 离线与隔离验收

| 检查项 | 实际结果 |
| --- | --- |
| 受影响工作区回归 | 对 5 个受影响分组共运行 760 项测试用例：**759 通过，0 失败，0 错误，1 跳过**（`test_external_rules_contract_when_explicitly_configured`，因未设置可选变量 `ALERT_RULES_PATH` 跳过）；新增 8 项工具范围一致性回归全部通过。仓库其余未列入本次选集的测试文件本轮未执行。[回归汇总](assets/stage2-tool-scope-20261122-r1/pytest-summary.json) |
| 独立 Compose 与知识库 | 基于工作区最终快照（482 个文件，快照 SHA-256 `e3130529871e8d71de32afdbf7ad7a563d373b1027616459f78be58ff691b778`，仓库 HEAD `850740305b6d8529c6b13a600719a572dac6b55e`）构建与复用独立镜像。使用专属网络 `172.30.171.0/24` 与独立卷，仅绑定回环端口 `127.0.0.1:18096` 和 `127.0.0.1:18097`，常驻 `monitor` 保持停止，`/readyz` HTTP 200 只读。MySQL `8.4.13`、Alembic `0006_knowledge_base` 与 `FULLTEXT ngram` 就绪；导入 16 份手册（13 `published`、3 `draft`，80 条切片 / 67 条已发布切片），检索使用 `offline-ngram-v1`（256 维、`hybrid_rrf`），覆盖 API `ok`/`no_match` 与工具 `ok`/`no_data`，三项废弃 SOP 探测 0 召回。[部署清单](assets/stage2-tool-scope-20261122-r1/deployment.json) [知识库检验](assets/stage2-tool-scope-20261122-r1/corpus-and-search.json) |
| 全链路 Mock 与门禁 | 经 `Worker → Agent → ModelClient → AuditedTransport → ToolManager` 实测：`worker_full_rag`（3 轮 8 工具，自然 `COMPLETED`，差值 `[0,0,0]`，3 轮 `evidence_rebuild` 保留手册坐标与 API 引用）；`worker_no_tool_final`（`max_model_requests=2` 第 2 轮无工具总结保留引用坐标并自然 `COMPLETED`）；`native_pairing`（2 轮原生 `function_call_output` 配对与 `STOP_MODEL` 阻断）；`unreleased_source_repro`（重现未发布 `get_commit_diff` 与 `get_recent_code_changes`，0 执行、0 续发、账本 `CLOSED`、`EXHAUSTED`）；`http_500`、`token_diff_plus_one`、`incomplete` 与 `duplicate_call_id` 门禁均在首次故障后阻断。40 份离线产物扫描凭据 0 命中。[Mock 验收汇总](assets/stage2-tool-scope-20261122-r1/mock-suite.json) |

## 单次真实 DeepSeek RAG 复验

- 复用同一独立镜像，在启动前确认 `api.deepseek.com:443` `TLSv1.3` 握手正常、常驻 `monitor` 停止、业务库表为空。经 `IncidentMonitor → InvestigationManager → Worker(provider_verified=True) → Agent(allowed_tools=LOCAL_READ_ONLY_TOOLS) → ModelClient → AuditedTransport → ToolManager` 启动唯一新 Session `ses-4a763de3001742cba8aa60fb615913ec`（Incident `inc-ac1f6ca8`），记录 1/1 次 Attempt、0 次 resume、未触发 reopen，耗时 `71.993` 秒。
- 官方 `https://api.deepseek.com` 的 `deepseek-flash` 配置为：`fee_cap_enabled=False`、`max_input_tokens=65536`、`max_output_tokens=16384`、`reasoning={"effort":"low"}`、`model_timeout_seconds=120`、`lease_seconds=180`，上限 7 轮请求、13 次工具、600 秒，SDK/HTTP 重试为 0。凭据从本地 `.env` 经标准输入传入一次性容器。每轮请求经发送前工具作用域与 Checkpoint 门禁核对后发出，未执行 Remediation。[冻结参数](assets/stage2-tool-scope-20261122-r1/freeze.json) [完整对账](assets/stage2-tool-scope-20261122-r1/reconciliation.json)

### 逐轮用量、上下文与模型工具选择

| 轮次 | HTTP / 状态 | 预计输入 | 官方输入 | 差值 | 缓存 | 输出 | 推理 | 合计 | 上下文模式 | 发布工具数与实际请求 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| 1 | 200 / completed | 8915 | 8915 | 0 | 0 | 564 | 246 | 9479 | `evidence_rebuild` | 11 个本地工具；请求 Prometheus（2 项）、健康检查、Loki、依赖与 `search_runbooks` |
| 2 | 200 / completed | 16722 | 16722 | 0 | 5248 | 429 | 386 | 17151 | `evidence_rebuild` | 11 个本地工具；请求 `check_dependency_health(order-db)` |
| 3 | 200 / completed | 13798 | 13798 | 0 | 5248 | 628 | 407 | 14426 | `evidence_rebuild` | 11 个本地工具；请求早窗 Loki 日志与 5.5 分钟范围指标（30 秒步长） |
| 4 | 200 / completed | 17119 | 17119 | 0 | 5248 | 338 | 247 | 17457 | `evidence_rebuild` | 11 个本地工具；预探针超 15s 后自主重采 `get_running_version` 与 `http_5xx_rate` |
| 5 | 200 / completed | 17457 | 17457 | 0 | 5248 | 479 | 439 | 17936 | `evidence_rebuild` | 11 个本地工具；请求最新 Loki `query_logs` |
| 6 | 200 / completed | 16583 | 16583 | 0 | 5248 | 7473 | 5950 | 24056 | `evidence_rebuild` | 0 个工具（13/13 预算已满）；无工具调用，自然输出完整调查结论 |
| 合计 | 账本 CLOSED | 90594 | 90594 | 0 | 26240 | 9911 | 7675 | 100505 | 全部 `scope_gate_passed` | 12 次模型工具加 1 次预探针共 13 次执行，0 个未发布工具请求 |

### 证据、引用与独立语义审查

- 模型自主取得 Prometheus 实时指标（`http_5xx_rate=0.98049` / `1.0`、`http_request_rate=1.12578 req/s`、范围点 `0.97642`）、Loki 故障日志（故障前窗口 17 条 200 INFO；故障期前后两批各 50 条截断样本均含 `path=/order`、`status=500`、`error_type=application_error`、`exception_type=RuntimeError` 与 `simulated application code regression`）、服务与 `order-db` 健康探测、`get_running_version`（`commit_sha=0e2f6f3220b9fb9f0baf8730de5ffaaac00d8c38`、`simulate_code_regression=true`）及 `search_runbooks` 命中（`hybrid_rrf`、候选 35 条、前 5 条命中落库为 5 张 Session 引用卡片）。
- 最终正文 SHA-256 为 `d1a60a1a9aea9bc6a1aa71d9ccebc2028dbef531c79f1052e6f2798dd8e8d688`，与 Provider 原生 `output_text` 完全一致且未截断。正文含 1 条精确内联引用 `order-service-high-http-5xx@ver-49ac7a996550d3f421e8bfc1#L46-L51`，经知识库版本 API 核对属于本轮 `search_runbooks` 实际命中、当前为 `published` 状态（Chunk `chk-4f6d98b8f6824080b95f3254`，`content_sha256=bcf97ec5a8f5894b60db87e3ec1bf31ede1ff45980ff32454908f6be82762859`）、原文第 46–51 行与《业务读链路恢复验证》逐字一致；**废弃 SOP 引用数为 0**。[最终模型正文](assets/stage2-tool-scope-20261122-r1/final-answer.txt)
- 独立语义审查核实正文中的数值与时间戳（如 Loki `timestamp_utc`、范围查询 11 个缺失评估点、日志截断限制、`check_service_health=200` 的有限语义）均与本轮 ToolManager 观测一致。模型高确定度判断根因位于 `order-service` 应用层 `/order` 路径的模拟回归开关，明确注明“当前会话没有源码、提交或部署工具可用于核对具体变更”，亦明确当时故障窗口内恢复尚未验证，未将参考手册冒充当前状态或虚构代码 diff 因果。[独立语义审查](assets/stage2-tool-scope-20261122-r1/semantic-review.json)

## 独立观测、工作台截图与持久性核对

- **故障触发与业务恢复**：北京时间 `2026-11-23 14:18:01` 开启隔离开关，46 次 `/order` 500 后于 `14:18:26` 捕获 Prometheus 真实 `HighHttp5xxRate` `firing`（故障期间累计 149 次 `/order` 500）。容器 `/srv/order/app.py` SHA-256 `1a3960e9098fb32b57d84f883639c5df305d5fec5752190a4b197812cacc26a5` 与冻结代码一致。在 `finally` 恢复 `SIMULATE_CODE_REGRESSION=false` 后执行 30 次 `/order` HTTP 200 请求，于 `14:20:52` 确认告警 `cleared`，同秒独立 `RecoveryWorker` 对 `order_read_query` 的状态码与 JSON 校验结果为 `verified`。[真实告警](assets/stage2-tool-scope-20261122-r1/controller-firing.json) [隔离应用源码](../deploy/order-demo/app.py#L133-L149) [恢复记录](assets/stage2-tool-scope-20261122-r1/recovery.json)
- **工作台与原文高亮**：headless Chromium `157.0.8103.79` 在 1440×900 下巡检 `/knowledge`（13 已发布 / 3 未发布、`no_match` 与 `ok` 检索）、`/sessions/ses-4a763de3001742cba8aa60fb615913ec`（正文内联引用与 5 张引用卡片全部可见）并点击卡片跳转到版本原文 `/knowledge/documents/order-service-high-http-5xx/versions/ver-49ac7a996550d3f421e8bfc1?start=46&end=51&chunk=chk-4f6d98b8f6824080b95f3254` 验证第 `46..51` 行精确高亮；同时核查 1024×768 视口下主内容区可见，全程控制台、页面与 HTTP 错误均为 0。[工作台巡检](assets/stage2-tool-scope-20261122-r1/browser-check.json) [知识库截图](assets/stage2-tool-scope-20261122-r1/knowledge-page.png) [Session 截图](assets/stage2-tool-scope-20261122-r1/session-detail.png) [原文高亮截图](assets/stage2-tool-scope-20261122-r1/version-highlight.png)
- **MySQL 重启对账**：仅重启本轮隔离 MySQL 容器（ID `49befe046dff4c4c89631867bcec2522dd9b7afa5c84fe24f0b4449961709fac`），`/readyz` 恢复，重启前后 7 张库表（1 个 Incident、1 个 Session、12 个 Checkpoint、103 条事件、16 份文档、16 个版本、80 条切片）与 5 项 API 摘要完全一致，总 SHA-256 为 `0744263e1d0bc16723b4b43ed25a23feb833dfb43cf516ce20e281c65d195055`。[MySQL 重启对账](assets/stage2-tool-scope-20261122-r1/restart-comparison.json)

## 清理、保护核对与凭据扫描

- 已仅清理本轮 Compose 项目 `incident-stage2-tool-scope-20261122-r1` 的容器与网络，剩余容器与网络均为 **0**（保留该项目 6 个隔离数据卷）；37 个无关容器、其余网络及卷均无变化；宿主 MySQL `:::3306` 全程为 `pid=11136`。`data/`、`.env`、历史报告/附件、原有 `prompts/agent_prompt.py` 与 `temp_test.py` 经 SHA-256 核对未变，暂存区为空且未提交/推送。[清理与保护对账](assets/stage2-tool-scope-20261122-r1/isolation-and-cleanup.json)
- 原始模型报文仅留存于隔离目录；交付附件已移除恢复令牌（`attempts[].token`）。对本报告正文与全部公开附件按 `.env` 实际非占位符凭据值及 6 类编码变体与凭据正则扫描，**命中数为 0**。[扫描记录](assets/stage2-tool-scope-20261122-r1/credential-scan.json) [附件 SHA-256](assets/stage2-tool-scope-20261122-r1/sha256.json)
