# 阶段 4 M4.2 共享 MySQL 混合负载验收

M4.2 实测验收通过，具备推进 M4.3 的条件。 After 共 3/3 档通过，收到 1003 条 SSE 事件及 36 次重连补齐。 双领取、非法状态转换、重复提交异常、SSE 丢失与重复及连接泄漏均为 0。

## 环境与口径

- 基线为 `main` 的 `c457409976dfe48bde7ba2b079014eda0a6e040d`。Before 取该基线与本轮观测代码。After 使用同一版采集器及本轮定向修复。JSON 记录两个实测源码指纹。 [阶段计划](INCIDENT_AGENT_DEVELOPMENT_PLAN_2026-11-11_10-49-02.md) · [结构化快照](../evaluation/baselines/m4_2_load_v1.json)
- Windows 主机 i5-10300H，4 核 8 线程。Python 3.12.14 使用 `D:\conda\envs\agentlearn\python.exe` 和临时锁定依赖目录。Docker Linux x86-64 实例为 MySQL 8.4.13，监听 `127.0.0.1:24342`，数据放在专用容器的 `tmpfs`。每档创建新的空 schema，执行 Alembic `upgrade head` 到 `0006_knowledge_base`，导入后再计时。语句计数来自 Performance Schema，慢查询阈值为 50 ms。 [语句摘要口径](https://dev.mysql.com/doc/refman/8.4/en/performance-schema-statement-summary-tables.html)
- 固定输入为 M4.1 的 8 条冻结告警和查询，以及默认 16 份 Runbook。数据库实际导入 13 份已发布、3 份草稿、80 个切片，其中 67 个属于已发布版本。检索限定在单个服务的已发布切片。向量用 `offline-ngram-v1`，检索用 `hybrid_rrf`，`top_k=5`。Worker 的两轮 Responses 使用本地夹具，第一轮请求真实 `search_runbooks`，第二轮读取该次持久化观测后结束。压测进程只允许访问隔离 MySQL 和自己的回环 HTTP。 `real_model_requests=0`。 [冻结样本](../evaluation/cases/m4_1_v1.json) · [负载入口](../evaluation/load_test.py)
- 每档固定种子 `42042`，192 次只读检索、4 个预先排队的调查、8 个并发人工启动的调查，以及 12 个带待答请求的人工会话。每档 `enqueue_manual`、`answer`、`message` 分别 16、24、24 次请求，每个命令 ID 发两次。人工入队阶段同步运行 SSE 和前 48 次只读检索。入队结束后，实际 Worker、答复、留言、其余 144 次只读检索和 SSE 继续混合运行。这样可在相同 schema 验证人工入队，并避免自动恢复先为待测 Incident 创建 Session。已有 Web 回归单独覆盖监控和人工启动同时争取同一活跃 Session 的情况。
- 真实 SSE 通过回环 HTTP 接收完整帧。每个目标先收初始事件，提交实时标记，主动关闭连接，在离线期间写入两条标记，再携带 `Last-Event-ID` 补齐，随后持续读取人工命令事件至终止标记。每个已触发的预期帧最多等待 15 秒。交付对照采用逐帧期限与持续读取，早期诊断用的全订阅 15 秒期限会把等待未产生的终止标记计入超时。

| 并发档 | 只读检索线程 | Worker 线程 | 人工命令线程 | SSE 客户端 | 调查 / 最终重连目标 |
| --- | ---: | ---: | ---: | ---: | --- |
| 低 | 2 | 2 | 4 | 2 | 12 / 12 |
| 中 | 6 | 4 | 8 | 6 | 12 / 12 |
| 高 | 12 | 8 | 16 | 12 | 12 / 12 |

这些数值是客户端并发上限。Worker 空轮询次数取决于调度，轮询间隔为 50 ms。人工 `answer` 表格记录提交到收据，后台应用另记在 JSON 的 `answer_apply`。延迟用最近秩分位数。样本量小的 P99 可能等于最大样本。

## 瓶颈与处理

1. InnoDB 现场记录显示，同一个 Session 的投影确认和 Worker 保存分别持有 `investigation_checkpoints.ix_investigation_checkpoints_session_sequence` 与 `runtime_work.PRIMARY`，再等待对方。确认投影时现在先锁 Session，再校验版本和写 Checkpoint，把并发写统一到 Worker 已有的行锁顺序。Incident 写入和 Runtime 确认仍分两次提交，中断后可按原流程恢复。 [投影确认](../investigation/manager.py)
2. 第一轮优化的中高档仍有领取内重试。InnoDB 记录中，两条事务在 `runtime_coordination.PRIMARY` 同持共享锁，再同时执行排他 `FOR UPDATE`。已迁移数据库的协调行现在直接使用 `SELECT ... FOR UPDATE`。缺行时通过幂等 upsert 补建并取得排他锁。在一次高档复测中，领取按状态索引加锁和 Worker 完成按主键更新仍发生了一次死锁。当前领取先读取活动租约，只在可能过期时按 Session 键加锁复核续租。协调行仍约束并发领取，1205 和 1213 仍重试整笔事务。 [Worker 领取](../investigation/store.py)
3. 第一轮高档诊断测到共享池 8,950 次获取（含准备及核对），P99 为 1,233.69 ms，322 次达到 50 ms。其中 43 次慢获取来自投影内部的第二次池获取。投影在两仓使用同一引擎时复用当前连接，独立引擎沿用各自事务。Performance Schema 同时确认大量 `SET SESSION TRANSACTION` 与 `COMMIT`，因此 Incident、Runtime 和 Knowledge 的读法统一为显式的单事务 `REPEATABLE READ, READ ONLY`，事务结束后连接继续支持常规写入。 [快照实现](../db/config.py) · [MySQL 事务设置](https://dev.mysql.com/doc/refman/8.4/en/set-transaction.html)
4. FULLTEXT、向量池、SSE 游标与排队计划均从实际发出的 SQL 获取。带精确标识的词法分支含 `LIKE`，及向量池扫描，在默认语料上的读延迟与候选规模详见下表。此次迁移和索引版本相同，生产连接池尺寸仍使用项目默认值。较大语料的线性扫描和高档剩余的尾延迟仍是容量边界。

初次通过功能验收的实例已连续用于多个诊断跑次，Performance Schema 的 10,000 个摘要槽已满。CLI 现在核对语句摘要实际计数和摘要丢失增量。交付的 Before 与 After 均在重建后的同一个隔离实例采样，摘要容量设为 20,000。

按低 / 中 / 高档统计，MySQL 自然死锁增量从 `[3, 4, 11]` 变为 `[0, 0, 0]`。高档总时长为 99.36 → 43.17 秒，并发只读检索 P95 为 3124.27 → 2692.17 ms，调查内检索 P95 为 215.66 → 161.06 ms，领取 P95 为 266.96 → 175.63 ms。高档 50 ms 慢查询增量为 14 → 41，共享连接池最大借出 10。高档 SSE 实时与补齐 P95 分别是 1078.31 ms 和 3412.10 ms。 行锁次数、慢查询与尾延迟各项仍见原始对照，功能验收以持久化一致性和客户端实际完成为准。 Before 高档总时长含一次 90 秒的 Worker 排空超时。

## 客户端采样

向量池计数为实际完成余弦比较的切片数。向量候选和词法候选取排序后的候选数。SQL 读取包含客户端借用连接、事务往返和取行，覆盖词法、向量池和 Top-K 回查。相似度耗时包含解码、余弦与 RRF。表中候选列为 P50 / P95 计数，其余耗时列为 P50 / P95 毫秒。 [检索打点](../knowledge/retriever.py)

| 档位 | 入口 | 样本 | 向量池最小 / 最大 | 向量候选 | 词法候选 | Embedding | SQL 读取 | 相似度与融合 | 检索总耗时 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Before 低 | 并发只读 | 192 | 20.00 / 28.00 | 12.00 / 21.00 | 4.00 / 11.00 | 0.46 / 0.82 | 99.26 / 246.62 | 2.36 / 3.46 | 102.99 / 251.09 |
| Before 低 | 调查内 | 12 | 20.00 / 28.00 | 13.00 / 21.00 | 6.00 / 11.00 | 0.60 / 1.04 | 45.31 / 102.75 | 2.21 / 3.31 | 48.81 / 106.97 |
| Before 中 | 并发只读 | 192 | 20.00 / 28.00 | 12.00 / 21.00 | 4.00 / 11.00 | 0.60 / 0.98 | 333.94 / 775.76 | 2.64 / 4.15 | 338.01 / 779.02 |
| Before 中 | 调查内 | 12 | 20.00 / 28.00 | 13.00 / 21.00 | 6.00 / 11.00 | 0.59 / 0.82 | 52.45 / 128.23 | 2.49 / 5.01 | 56.97 / 132.87 |
| Before 高 | 并发只读 | 192 | 20.00 / 28.00 | 12.00 / 21.00 | 4.00 / 11.00 | 0.49 / 0.85 | 724.71 / 3121.60 | 2.27 / 3.72 | 728.94 / 3124.27 |
| Before 高 | 调查内 | 11 | 20.00 / 28.00 | 13.00 / 21.00 | 6.00 / 11.00 | 0.54 / 0.79 | 76.19 / 212.51 | 2.48 / 3.47 | 81.19 / 215.66 |
| After 低 | 并发只读 | 192 | 20.00 / 28.00 | 12.00 / 21.00 | 4.00 / 11.00 | 0.61 / 0.91 | 68.88 / 186.97 | 2.76 / 3.72 | 74.80 / 190.93 |
| After 低 | 调查内 | 12 | 20.00 / 28.00 | 13.00 / 21.00 | 6.00 / 11.00 | 0.43 / 2.22 | 21.63 / 71.24 | 1.97 / 3.44 | 23.74 / 77.13 |
| After 中 | 并发只读 | 192 | 20.00 / 28.00 | 12.00 / 21.00 | 4.00 / 11.00 | 0.43 / 0.74 | 135.44 / 502.77 | 2.05 / 3.30 | 138.41 / 506.60 |
| After 中 | 调查内 | 12 | 20.00 / 28.00 | 13.00 / 21.00 | 6.00 / 11.00 | 0.48 / 0.71 | 26.80 / 139.06 | 2.35 / 3.31 | 29.01 / 142.41 |
| After 高 | 并发只读 | 192 | 20.00 / 28.00 | 12.00 / 21.00 | 4.00 / 11.00 | 0.46 / 0.84 | 559.01 / 2689.11 | 2.08 / 3.46 | 562.31 / 2692.17 |
| After 高 | 调查内 | 12 | 20.00 / 28.00 | 13.00 / 21.00 | 6.00 / 11.00 | 0.50 / 1.05 | 49.08 / 157.39 | 2.21 / 4.25 | 51.52 / 161.06 |

Worker 与人工命令延迟为 P50 / P95 毫秒。`checkpoint` 和 `save` 测量 Worker 持有 Session 后的调用边界。单次 `claim` latency 包含必要的重试等待。总时长从建立首批订阅计到四类任务结束并释放订阅，准备、迁移和验收回查单独进行。

| 档位 | 总时长 s | claim 有任务 | claim 空轮询 | checkpoint | save | enqueue_manual | answer | message | claim 1205 / 1213 重试 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Before 低 | 35.62 | 61.03 / 200.28 | 12.04 / 23.83 | 30.49 / 83.73 | 6.92 / 33.28 | 70.82 / 172.73 | 38.81 / 180.23 | 108.05 / 235.85 | 0 / 1 |
| Before 中 | 40.84 | 45.89 / 137.08 | 40.98 / 136.82 | 32.19 / 91.97 | 7.67 / 19.69 | 363.91 / 461.12 | 119.50 / 724.91 | 399.87 / 837.36 | 0 / 1 |
| Before 高 | 99.36 | 81.74 / 266.96 | 28.29 / 87.37 | 37.37 / 93.88 | 9.72 / 21.35 | 1240.13 / 1421.80 | 1219.65 / 5477.48 | 2480.31 / 5309.61 | 0 / 2 |
| After 低 | 27.72 | 21.19 / 47.99 | 11.08 / 55.51 | 26.58 / 64.38 | 5.09 / 35.88 | 189.31 / 286.70 | 58.88 / 308.16 | 136.43 / 378.22 | 0 / 0 |
| After 中 | 25.73 | 31.93 / 167.95 | 15.12 / 51.73 | 28.22 / 64.76 | 6.13 / 13.21 | 219.46 / 468.79 | 154.17 / 542.41 | 332.76 / 720.32 | 0 / 0 |
| After 高 | 43.17 | 53.16 / 175.63 | 37.14 / 101.58 | 36.16 / 98.28 | 10.81 / 29.55 | 795.77 / 995.11 | 1236.64 / 4172.84 | 1365.09 / 3894.48 | 0 / 0 |

SSE 毫秒列为 P50 / P95 / P99。实时提交使用持久化事件写入时间到客户端完整帧时间，重连从发出带游标请求到收到断线期间的最后一个标记。人工命令列只计订阅建立以后实际收到的相关事件。每条记录按适用范围关联真实 Incident、Session、命令、调用和事件，空领取及纯只读等场景没有对应工具调用的字段记为 `null`。

| 档位 | 实时事件 | 重连补齐 | 人工命令事件 | 实时 / 重连 / 命令样本 | 已收事件 | 成功重连 | 缺失 / 重复 | 断开后 active_count |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Before 低 | 682.34 / 835.76 / 919.97 | 566.40 / 862.59 / 862.59 | 326.57 / 468.37 / 468.37 | 24 / 12 / 12 | 335 | 12 | 0 / 0 | 0 |
| Before 中 | 690.33 / 1597.24 / 1623.02 | 1996.70 / 2456.26 / 2456.26 | 789.65 / 1286.77 / 1297.72 | 24 / 12 / 36 | 335 | 12 | 0 / 0 | 0 |
| Before 高 | 803.90 / 1392.62 / 1430.89 | 3234.12 / 3413.64 / 3413.64 | 1067.21 / 2948.56 / 3064.20 | 24 / 12 / 72 | 333 | 12 | 0 / 0 | 0 |
| After 低 | 656.80 / 778.80 / 789.52 | 589.82 / 1063.12 / 1063.12 | 721.77 / 864.47 / 864.47 | 24 / 12 / 12 | 335 | 12 | 0 / 0 | 0 |
| After 中 | 692.13 / 955.36 / 1026.11 | 1266.53 / 2042.28 / 2042.28 | 800.54 / 1145.19 / 1151.58 | 24 / 12 / 36 | 335 | 12 | 0 / 0 | 0 |
| After 高 | 830.38 / 1078.31 / 1213.82 | 3326.49 / 3412.10 / 3412.10 | 1048.19 / 3023.91 / 3131.79 | 24 / 12 / 72 | 333 | 12 | 0 / 0 | 0 |

| 样本 | incident_id | session_id | tool_call_id | observation_id | command_id | event_id |
| --- | --- | --- | --- | --- | --- | --- |
| `retrieval_tool` | `inc-2f5c4844` | `ses-31dd0f2d46b042cd9c47f5a325db5b6a` | `m42-ses-31dd0f2d46b042cd9c47f5a325db5b6a` | `obs-ec507984bcad426f875b1bc6618d9722` | — | — |
| `retrieval_read` | `inc-07f830b8` | `ses-17b5ba8b411543238b276b5dcf1d169f` | — | — | — | — |
| `claim` | `inc-2f5c4844` | `ses-31dd0f2d46b042cd9c47f5a325db5b6a` | `m42-ses-31dd0f2d46b042cd9c47f5a325db5b6a` | `obs-ec507984bcad426f875b1bc6618d9722` | — | — |
| `answer` | `inc-ab8fdf37` | `ses-9b381d68dac540ec824e1b0e9f97fd77` | — | — | `m42-answer-10` | — |
| `sse_reconnect` | `inc-52d374f2` | `ses-44d5441d1356494ba0378209c1bcb42c` | — | — | — | `evt-1b8db477c70b4b15a1af5334a3a9f1b8` |

## MySQL 状态与查询计划

`Threads_connected` 含一个诊断连接。断开订阅后应用池保留空闲连接，`dispose` 后再次核对实际连接。`Max_used_connections` 是本 MySQL 实例自启动以来的峰值。行锁时间的累计平均值按状态读取，本轮均值采用时间增量除以等待次数增量。死锁计数由 `INNODB_METRICS.lock_deadlocks` 补齐。每档执行前后的完整数值、样本和分项摘要见 JSON。 [服务器计数说明](https://dev.mysql.com/doc/refman/8.4/en/server-status-variables.html)

| 档位 | Threads_connected 前 / 断开 / dispose | Max_used_connections 前后 | 池最大借出 | 新连接 Δ | 行锁等待前后 | 累计均值前后 / 本轮均值 ms | 死锁前后 | 慢查询前后 | 语句计数 Δ | 语句摘要丢失 Δ |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Before 低 | 3 → 6 → 1 | 3 → 11 | 8 | 129 | 0 → 43 | 0 → 29 / 29.39 | 0 → 3 | 0 → 8 | 31656 | 0 |
| Before 中 | 3 → 6 → 1 | 11 → 17 | 10 | 147 | 43 → 93 | 29 → 34 / 39.68 | 3 → 7 | 8 → 22 | 51013 | 0 |
| Before 高 | 3 → 6 → 1 | 17 → 23 | 10 | 235 | 93 → 159 | 34 → 36 / 39.83 | 7 → 18 | 23 → 37 | 206166 | 0 |
| After 低 | 2 → 6 → 1 | 23 → 23 | 7 | 134 | 159 → 214 | 36 → 39 / 45.00 | 18 → 18 | 47 → 61 | 21302 | 0 |
| After 中 | 2 → 6 → 1 | 23 → 23 | 10 | 150 | 214 → 311 | 39 → 38 / 35.87 | 18 → 18 | 62 → 84 | 31136 | 0 |
| After 高 | 2 → 6 → 1 | 23 → 23 | 10 | 225 | 311 → 474 | 38 → 47 / 64.93 | 18 → 18 | 84 → 125 | 55806 | 0 |

| 查询 | Before 高档 | After 高档 |
| --- | --- | --- |
| `claim_coordination` | `runtime_coordination` const `PRIMARY` | `runtime_coordination` const `PRIMARY` |
| `claim_queue` | `investigation_sessions` ref `ix_investigation_sessions_status_queued` | `investigation_sessions` ref `ix_investigation_sessions_status_queued` |
| `event_cursor` | `investigation_events` range `ix_investigation_events_session_sequence` | `investigation_events` range `ix_investigation_events_session_sequence` |
| `event_cursor_seen` | `investigation_events` range `ix_investigation_events_session_sequence` | `investigation_events` range `ix_investigation_events_session_sequence` |
| `lexical_fulltext` | `knowledge_chunks` fulltext `ft_knowledge_chunks_heading_text`，`knowledge_versions` eq_ref `uq_knowledge_versions_version_id`，`knowledge_documents` eq_ref `uq_knowledge_documents_document_id` | `knowledge_chunks` fulltext `ft_knowledge_chunks_heading_text`，`knowledge_versions` eq_ref `uq_knowledge_versions_version_id`，`knowledge_documents` eq_ref `uq_knowledge_documents_document_id` |
| `lexical_with_exact` | `knowledge_versions` ALL 无键，`knowledge_documents` eq_ref `uq_knowledge_documents_document_id`，`knowledge_chunks` ref `ix_knowledge_chunks_version_ordinal` | `knowledge_versions` ALL 无键，`knowledge_documents` eq_ref `uq_knowledge_documents_document_id`，`knowledge_chunks` ref `ix_knowledge_chunks_version_ordinal` |
| `top_k_payload` | `knowledge_chunks` range `uq_knowledge_chunks_chunk_id`，`knowledge_versions` eq_ref `uq_knowledge_versions_version_id`，`knowledge_documents` eq_ref `uq_knowledge_documents_document_id` | `knowledge_chunks` range `uq_knowledge_chunks_chunk_id`，`knowledge_versions` eq_ref `uq_knowledge_versions_version_id`，`knowledge_documents` eq_ref `uq_knowledge_documents_document_id` |
| `vector_pool` | `knowledge_versions` ALL 无键，`knowledge_documents` eq_ref `uq_knowledge_documents_document_id`，`knowledge_chunks` ref `ix_knowledge_chunks_version_ordinal` | `knowledge_versions` ALL 无键，`knowledge_documents` eq_ref `uq_knowledge_documents_document_id`，`knowledge_chunks` ref `ix_knowledge_chunks_version_ordinal` |

`claim_queue` 用状态索引后依据 `created_seq` 排序，默认规模的计划估计很小。`event_cursor` 与带已见集合的 `event_cursor_seen` 均使用 `(session_id, sequence)` 复合索引。纯词法搜索命中 ngram FULLTEXT，Top-K 正文按切片 ID 索引回查。精确标识符分支和向量池会先读版本表再索引连接切片。默认语料保持原索引。三档测量窗口内 `Innodb_data_reads` 与 `Innodb_buffer_pool_reads` 的增量见 JSON。

| 档位 | 非零失败 / 总数与超时 | Worker 完成 | 双领取 / 非法转换 / 双活跃 | 命令异常 | 关联异常 | 清池后应用连接 | 验收 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Before 低 | `worker_tick` 2/14（14.3%），超时 0 | 12/12 | 0 / 0 / 0 | 0 | 0 | 0 | 未通过 |
| Before 中 | `worker_tick` 3/15（20.0%），超时 0 | 12/12 | 0 / 0 / 0 | 0 | 0 | 0 | 未通过 |
| Before 高 | `worker_drain` 1/1（100.0%），超时 1, `worker_tick` 9/20（45.0%），超时 0 | 11/12 | 0 / 0 / 0 | 0 | 0 | 0 | 未通过 |
| After 低 | 0 | 12/12 | 0 / 0 / 0 | 0 | 0 | 0 | 通过 |
| After 中 | 0 | 12/12 | 0 / 0 / 0 | 0 | 0 | 0 | 通过 |
| After 高 | 0 | 12/12 | 0 / 0 / 0 | 0 | 0 | 0 | 通过 |

## 自动化、边界与复跑

首轮组合回归为 1 failed, 131 passed, 12 subtests passed。失败项是 M4.1 离线矩阵在运行前调用 Git 时缺少 `GIT_CONFIG_VALUE_0`。复跑进程清除临时注入的 Git 配置变量后，用相同解释器与隔离 MySQL 重跑全部套件。

最终组合共 133 通过、0 失败、0 错误、0 跳过，另有 12 个通过的子测试。

```powershell
$env:INCIDENT_AGENT_TEST_DATABASE_URL = $env:INCIDENT_AGENT_DATABASE_URL
$env:INCIDENT_AGENT_CLEAN_ENV = '1'
& $m42Python -S -B -m pytest -q -ra -p no:cacheprovider `
  --basetemp (Join-Path $env:TEMP 'm42-regression') `
  --junitxml (Join-Path $env:TEMP 'm42-regression.xml') `
  tests/test_shared_db_load.py tests/test_diagnosis_evaluation.py `
  tests/test_session_sse.py tests/test_web_investigation.py tests/test_web_knowledge.py `
  tests/test_frontend_contract.py tests/test_runtime_stability.py `
  tests/test_knowledge_unit.py tests/test_knowledge_store.py tests/test_dependencies.py
```

| 测试文件 | 通过 | 失败 | 跳过 | 错误 |
| --- | ---: | ---: | ---: | ---: |
| `test_shared_db_load.py` | 9 | 0 | 0 | 0 |
| `test_diagnosis_evaluation.py` | 22 | 0 | 0 | 0 |
| `test_session_sse.py` | 27 | 0 | 0 | 0 |
| `test_web_investigation.py` | 11 | 0 | 0 | 0 |
| `test_web_knowledge.py` | 8 | 0 | 0 | 0 |
| `test_frontend_contract.py` | 11 | 0 | 0 | 0 |
| `test_runtime_stability.py` | 30 | 0 | 0 | 0 |
| `test_knowledge_unit.py` | 7 | 0 | 0 | 0 |
| `test_knowledge_store.py` | 6 | 0 | 0 | 0 |
| `test_dependencies.py` | 2 | 0 | 0 | 0 |

清空实例并启用摘要完整性检查后，单独执行 `tests/test_shared_db_load.py` 共 9 通过、0 失败、0 错误、0 跳过。 该命令沿用以上参数并使用新的临时目录与 XML 路径。

紧凑版混合负载使用同一 MySQL 8.4.13，逐条比对提交后事件、命令收据、持久化工具观测和关联 ID。 独立锁夹具验证实际 MySQL 1205 与 1213 后重新读取队列，复核领取只发生一次。 另验证投影先锁 Session、同库仅一次借用连接、协调行缺失后并发补齐，以及三种 Store 的只读快照、并发写提交不可见和池归还后的可写状态。 SSE 套件覆盖小序号晚提交及跨 Session 续传。依赖校验使用 `INCIDENT_AGENT_CLEAN_ENV=1`。 [负载回归](../tests/test_shared_db_load.py) · [SSE 回归](../tests/test_session_sse.py)

- 未测外部在线 Embedding API 与真实模型网络延迟。未测公网客户端、代理、生产磁盘、长时负载、多机分布式 MySQL 和扩展语料。高档指本报告的 12 个只读检索线程、8 个 Worker 线程、16 个人工命令线程及 12 个 SSE 客户端，单次样本数据不能外推到生产峰值。
- 三档均由 CLI 为各自 schema 执行空库 `upgrade head`。迁移目录、`db/tables.py`、HTTP 和 SSE 契约文件与基线一致。迁移没有改动，本轮范围为正向迁移与契约回归。

在项目根目录运行，使用独立的 MySQL 8.4.13 容器与回环非 3306 端口，创建空控制 schema，并在该独立 PowerShell 进程设置 `INCIDENT_AGENT_DATABASE_URL` 指向它。URL 必须使用 `mysql+pymysql` 与 `ia_eval_*` 或 `ia_test_*` 库名。CLI 为每档生成随机后缀的 schema，升级、压测、导出摘要并清理；它需要对一次性 schema 执行创建和删除的权限。容器参数可使用 `--rm --tmpfs /var/lib/mysql:rw,size=1073741824 -p 127.0.0.1:24342:3306`，并设置 `--mysqlx=0 --slow-query-log=ON --log-output=FILE --long-query-time=0.05 --performance-schema-digests-size=20000`。复跑完成后停止该隔离容器并移除专用网络。 [CLI 实现](../evaluation/load_test.py) · [M4.1 环境示例](STAGE4_M4_1_EVALUATION_BASELINE_2026-12-03_17-06-41.md)

```powershell
$m42Python = 'D:\conda\envs\agentlearn\python.exe'
$env:PYTHON_DOTENV_DISABLED = '1'
# 使用锁定依赖目录时，将 PYTHONPATH 指向该目录并保留 -S。
& $m42Python -S -B -m evaluation.load_test --output (Join-Path $env:TEMP 'm42-run.json')
& $m42Python -S -B -m evaluation.load_test --before (Join-Path $env:TEMP 'm42-run.json') --output (Join-Path $env:TEMP 'm42-after.json')
```

Before 一次性用 `c457409` 加本轮 `evaluation/load_*.py`、`evaluation/runner.py` 与检索打点版本运行。After 在实现后的工作区读该 Before JSON。`--level` 可单独选档，`--observations` 可另外输出逐条脱敏 JSONL。输出路径必须为新文件。验收项失败时 CLI 仍写摘要并返回状态 1。

## 资源清理与 Git 状态

- 本轮的两次隔离 MySQL 实例均已停止并随容器删除，专用网络已删除。复查本轮 Docker 标签下容器、网络、卷均为 0，`127.0.0.1:24342` 已释放。临时工作树、依赖目录、诊断及测试文件均已清理。Docker Desktop 在本轮启动，核查时运行中。
- 宿主 3306 仅核对系统监听信息，前后地址 `::`、PID `10188` 和启动时间一致。`.env`、`data/`、`docs/assets/` 与 24 项历史未跟踪条目的内容指纹、文件写入时间和目录内容前后一致。
- 逐条核对了 Before 的 2,497 条和 After 的 2,371 条观测。摘要按 `schema_version=1` 校验，SHA-256 为 `e47723b04167ccdb3fa6a2ad97f71be92cc5014c5cf2d39e71eb71e17d30ccd0`。
- `main` 与实际远端 `origin/main` 均是 `c457409976dfe48bde7ba2b079014eda0a6e040d`，暂存区为空。提交、推送与部署均为 0。

`git status --short --branch --untracked-files=normal` 的本轮文件如下，另外保留已核对的 24 项历史未跟踪条目。

```text
## main...origin/main
 M db/config.py
 M evaluation/runner.py
 M incident_store.py
 M investigation/manager.py
 M investigation/store.py
 M knowledge/retriever.py
 M knowledge/store.py
?? 本报告
?? evaluation/baselines/m4_2_load_v1.json
?? evaluation/load_metrics.py
?? evaluation/load_mysql.py
?? evaluation/load_sse.py
?? evaluation/load_test.py
?? evaluation/load_workloads.py
?? tests/test_shared_db_load.py
```
