# Incident Agent 阶段 4 交付与复现

从一个全新检出开始，可以在本机复现订单 5xx、观察调查时间线、核对已发布的手册引用，最后独立检查业务恢复。历史页只读三份版本化快照。复跑产生的新结果保存在本机临时目录，不更新历史成绩。

[项目入口](../README.md) · [阶段计划](INCIDENT_AGENT_DEVELOPMENT_PLAN_2026-11-11_10-49-02.md) · [演示脚本](../scripts/stage1_demo_acceptance.py) · [只读视图](../web_api/evaluation_views.py)

## 1. 在干净目录启动

使用包含本次改动的源码目录。第三方可从交付提交检出到新目录，或直接解压交付源码。本轮验收对象为工作区导出的候选文件，单独检出旧基线 `0be8cc1` 不含本次改动。启动演示及 M4.1 可以没有 `.git`。M4.2 需要保留 Git 元数据以记录源码版本。

准备 Docker Linux 容器、支持 `--wait` 的 Compose、PowerShell 7、Python 3.12。镜像首次构建需要下载固定版本的镜像和依赖。全程使用**新开的同一个终端**，进入项目根目录，不复制 `.env`，不配置任何模型密钥。`$py` 默认取当前 Python，可改为单独的 3.12 解释器。先用 `docker network ls` 和 `docker network inspect` 核对网段，并确认回环端口 24843、24844、24344 空闲。若冲突，同时改网段和订单 IP，或成对替换对应端口。

```powershell
$py = (Get-Command python -CommandType Application | Select-Object -First 1).Source
$p = 'ia43-' + [guid]::NewGuid().ToString('N').Substring(0,10)
$env:COMPOSE_DISABLE_ENV_FILE = '1'
$env:COMPOSE_PROJECT_NAME = $p
$env:INCIDENT_DEMO_WEB_PORT = '24843'
$env:INCIDENT_DEMO_ORDER_PORT = '24844'
$env:INCIDENT_DEMO_SUBNET = '172.30.193.0/24'
$env:INCIDENT_DEMO_ORDER_IP = '172.30.193.10'
$env:INCIDENT_DEMO_MODEL_MODE = 'demo_replay'
$env:INCIDENT_DEMO_DEEPSEEK_API_KEY = ''
$env:INCIDENT_DEMO_REGRESSION = 'false'
$web = "http://127.0.0.1:$env:INCIDENT_DEMO_WEB_PORT"
$order = "http://127.0.0.1:$env:INCIDENT_DEMO_ORDER_PORT"
$p
docker compose -p $p up --build -d --wait --wait-timeout 240
if ($LASTEXITCODE -ne 0) { throw 'Check this Compose project before continuing' }
docker compose -p $p ps -a
docker compose -p $p logs migrate
Invoke-RestMethod "$web/readyz"
docker compose -p $p exec -T api python -m pip check
docker compose -p $p exec -T api python -c "import evaluation, evaluation.runner"
```

记下随机项目名。`migrate` 应退出 0，升级到 `0006_knowledge_base`。`/readyz` 应显示 `ok` 和 `read_only=true`，`pip check` 应无依赖错误。只有前端和订单服务发布回环端口，平台 MySQL 仅在本项目网络内部使用。若启动失败，查看该项目的 `ps -a` 和错误日志，先排除镜像拉取、端口及网段冲突。任何步骤异常均应停止相关演练并执行第 6 节恢复与清理。

## 2. 导入知识库，复跑检索

```powershell
docker compose -p $p exec -T api python -c "from knowledge.evaluator import main; main()" --split all
if ($LASTEXITCODE -ne 0) { throw 'Runbook evaluation failed' }
$kb = Invoke-RestMethod "$web/api/knowledge/documents?limit=100"
$kb.total
$kb.items | Group-Object published_status | Select-Object Name,Count
$kb.items.versions | Group-Object status | Select-Object Name,Count
(Invoke-RestMethod "$web/api/evaluations").items | Select-Object title,sample_count,sample_unit,real_model_requests
```

[检索评测器](../knowledge/evaluator.py) 按内容幂等导入 16 份手册，13 份已发布、3 份草稿，共 80 个切片。评测器只统计已发布的 13 份、67 个切片。分别改为 `--split dev`、`--split holdout` 可复跑两组 15 条查询。使用 256 维离线向量，单机时间随缓存和负载变化。

打开[工作台](http://127.0.0.1:24843)与[历史评测摘要](http://127.0.0.1:24843/evaluations)。端口变更后使用 `$web`。从左侧“评测摘要”分别检查诊断、负载和检索，核对详情的验证范围、指标、样本、局限和文件 SHA-256。`GET /api/evaluations` 输出列表，`GET /api/evaluations/{evaluation_id}` 只接受已归档 ID。文件缺失返回 `404 evaluation_not_found`，完整性失败返回 `503 evaluation_snapshot_invalid`。页面不会启动新评测或读取业务库。校验白名单按 LF 统一换行，公开 SHA-256 对应当前快照原始字节，Windows 的 CRLF 转换会改变文件摘要。

## 3. 触发一次告警，核实引用与恢复

只在上述全新项目内执行。保持该终端运行，在浏览器同时打开 [Sessions](http://127.0.0.1:24843/sessions)。从脚本启动到告警形成需要采集和轮询时间。列表按需刷新，点击新 Session，详情通过 SSE 接收已提交事件。快速回放可能在打开前已结束，仍可从事件时间线回看工具记录。

```powershell
& $py -B scripts/stage1_demo_acceptance.py --project $p --web-port $env:INCIDENT_DEMO_WEB_PORT --order-port $env:INCIDENT_DEMO_ORDER_PORT --require-runbook
(Invoke-RestMethod "$order/version").runtime_flags
Invoke-RestMethod "$order/order"
```

脚本先核对 Compose 服务标签、端口、版本、监控和无密钥模式，再仅重建本项目的 `order-service`，临时设 `SIMULATE_CODE_REGRESSION=true` 并请求 `/order`。看到 `HighHttp5xxRate` 后，检查 Prometheus 样本、Loki 应用异常、完成的调查与回答中的手册坐标。点击“查看手册原文”，应跳至对应文档版本并高亮引用行。手册仅提供线索，回放回答保留根因待核实。

`finally` 重建正常订单服务。脚本等待 `alert_state=cleared` 和 `business_recovery=verified`，核对业务 HTTP 200，再重启**此隔离栈内**的 MySQL 并比较 Session 和 Incident。成功时输出 `restart_readback=true` 和 `fault_flag_restored=true`。单独检查 `/version` 的两个开关均为 false，`/order` 含非空订单与 `dependency=order-db`。`/health` 仅检查进程。不要把告警解除、调查完成或进程健康当作业务恢复。脚本中断时按第 6 节恢复。

## 4. 在 agent 镜像复跑 M4.1

使用全新的一次性评测 MySQL。与演示库、宿主数据库隔离，随机密码仅在当前进程传入。该实例只允许测试使用，通过回环 24344 与宿主通信。评测镜像加入这一个容器的网络命名空间，保留运行器的 `127.0.0.1`、非 3306、库名前缀及空库校验。

```powershell
$db = "$p-eval"
$net = "$p-bench"
$out = Join-Path ([IO.Path]::GetTempPath()) "$p-results"
New-Item -ItemType Directory -Path $out | Out-Null
$env:MYSQL_ROOT_PASSWORD = [guid]::NewGuid().ToString('N')
$env:MYSQL_DATABASE = 'ia_eval_m41'
$env:MYSQL_ROOT_HOST = '%'
$env:INCIDENT_AGENT_DATABASE_URL = "mysql+pymysql://root:$env:MYSQL_ROOT_PASSWORD@127.0.0.1:24344/ia_eval_m41?charset=utf8mb4"
docker network create $net
if ($LASTEXITCODE -ne 0) { throw 'Choose a new evaluation network' }
docker run -d --rm --name $db --network $net --tmpfs /var/lib/mysql:rw,size=2g -p 127.0.0.1:24344:24344 -e MYSQL_ROOT_PASSWORD -e MYSQL_ROOT_HOST -e MYSQL_DATABASE mysql:8.4.13 --port=24344 --mysqlx=0 --slow-query-log=ON --log-output=FILE --long-query-time=0.05 --performance-schema-digests-size=20000
if ($LASTEXITCODE -ne 0) { throw 'Check the evaluation container and port' }
if ((docker port $db 24344/tcp) -ne '127.0.0.1:24344') { throw 'Unexpected evaluation endpoint' }
$ready = $false
foreach ($i in 1..45) {
    docker exec $db sh -c 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -h127.0.0.1 -P24344 -uroot -Nse "SELECT VERSION()" "$MYSQL_DATABASE"' 2>$null
    if ($LASTEXITCODE -eq 0) { $ready = $true; break }
    Start-Sleep -Seconds 2
}
if (!$ready) { throw 'Evaluation database not ready' }
docker run --rm --network "container:$db" -e INCIDENT_AGENT_DATABASE_URL "$p-runtime:local" python -m alembic upgrade head
if ($LASTEXITCODE -ne 0) { throw 'Evaluation migration failed' }
docker run --rm --network "container:$db" -e INCIDENT_AGENT_DATABASE_URL --mount "type=bind,source=$out,target=/results" "$p-runtime:local" python -m evaluation --output /results/m41.json --compare evaluation/baselines/m4_1_v1.json
if ($LASTEXITCODE -ne 0) { throw 'Check the M4.1 result before continuing' }
```

预期两组各 8 案，`real_model_requests=0`。[原始归档](../evaluation/baselines/m4_1_v1.json) 的 `replay_sha256` 为 `1899f7c921e9877886954f55a873be9f65289bc0485677ce1f413875ed57bf3b`。v1 摘要包含基线提交和工作区状态，镜像没有 Git 元数据，两字段为 null。`--compare` 先分别验证原有 v1 摘要，再从两端排除 Git 两字段，和原先一样排除单次耗时及摘要字段。仍比较数据、提示、语料、存储版本、逐案证据、回答哈希和各组结果。两端 `content_sha256` 应同为 `65e7aa2db8c7ec0b8fdf4e3124d0b00cfdc42fc249a40868638aa58ff1b4e130`，不一致则命令返回非零。重新运行需要新空库与新输出路径，勿清空旧库。

## 5. 复跑 M4.2 共享库并发负载

回到含 `.git` 的同版源码根目录。使用单独的 Python 3.12 虚拟环境安装 [测试锁](../requirements-test.lock.txt)，也可用已按该锁隔离的环境。不要直接覆盖其他项目的 Python 包。复用第 4 节的专用 MySQL 作为控制连接，运行器每档新建随机 schema、迁移、装载、测量、回查后只移除该档 schema。保持其他任务不使用该实例。

```powershell
& $py -m venv (Join-Path $out 'env')
if ($LASTEXITCODE -ne 0) { throw 'Cannot create the isolated environment' }
$benchPy = Join-Path $out 'env/Scripts/python.exe'
if (!(Test-Path $benchPy)) { $benchPy = Join-Path $out 'env/bin/python' }
& $benchPy -m pip install -r requirements-test.lock.txt
if ($LASTEXITCODE -ne 0) { throw 'Check the locked dependencies' }
if ((docker port $db 24344/tcp) -ne '127.0.0.1:24344') { throw 'Unexpected evaluation endpoint' }
$env:PYTHON_DOTENV_DISABLED = '1'
& $benchPy -B -m evaluation.load_test --output "$out/m42.json" --observations "$out/m42.jsonl"
if ($LASTEXITCODE -ne 0) { throw 'Check load results and failed invariants' }
(Get-Content -Raw "$out/m42.json" | ConvertFrom-Json).before.runs | Select-Object level,passed,wall_seconds
```

可加 `--level low` 单档调试。使用已有隔离目录时将解释器换成对应的 `$py -S -B` 并设置 `PYTHONPATH`。新运行从当前代码采样，输出位于 `before`。后续修改后可加 `--before "$out/m42.json"` 并换用新的输出文件，输入必须是相同数据、配置和负载的单阶段记录。[历史双阶段快照](../evaluation/baselines/m4_2_load_v1.json) 已含 After，不能当作单阶段输入。当前代码已包含死锁优化，复跑不会还原当年的优化前代码或保证相同延迟。以 `passed`、死锁增量、调查完成、人工命令幂等、SSE 丢重和连接释放逐档判断。

每次完整测量建议新建一次性 MySQL。重复运行大量测试可能耗尽 Performance Schema 的语句摘要槽。出现 `Performance_schema_digest_lost` 增量时，该次统计不完整，保留失败记录，换全新同配置实例再测。不要在共用库上重置计数器。

## 6. 恢复和清理

正常结束也需复核。中断时先确认项目名、端口、服务标签仍对应自己的隔离演示。若故障开关仍开启，执行以下恢复命令，再持续请求正常订单，等待对应 Incident 告警解除和业务验证通过。若启动阶段尚未创建该项目，跳过不存在的资源。

```powershell
$env:INCIDENT_DEMO_REGRESSION = 'false'
if ((Invoke-RestMethod "$order/version").runtime_flags.simulate_code_regression) {
    docker compose -p $p up -d --no-deps --force-recreate --wait order-service
}
(Invoke-RestMethod "$order/version").runtime_flags
Invoke-RestMethod "$order/order"
(Invoke-RestMethod "$web/api/incidents?service=order-service").items | Select-Object incident_id,alert_state,recovery_verified_at
```

保留需要的 JSON 与 JSONL。核对名称后，只清理本次新建、可丢弃的项目和评测实例。以下 `-v` 会删除指定项目的演示卷。未执行第 4 节时跳过评测库和网络两行。不要对共用项目运行。

```powershell
docker stop $db
docker network rm $net
docker compose -p $p down -v --remove-orphans
docker ps -a --filter "name=$p"
docker network ls --filter "name=$p"
docker volume ls --filter "name=$p"
Remove-Item Env:MYSQL_ROOT_PASSWORD,Env:MYSQL_ROOT_HOST,Env:MYSQL_DATABASE,Env:INCIDENT_AGENT_DATABASE_URL -ErrorAction SilentlyContinue
```

三项资源查询应为空。`$out` 仅存用户本轮结果与可能的临时环境，核对路径并按需留存。关闭该终端即可丢弃演示变量。

## 7. 历史结果与验证范围

各行按其原始报告计数，浏览器自动化和脚本身份不等于真人签字。Git 标识为当时工作基线，可能还叠加了未提交的代码。三份归档均不含在线模型调用。

| 阶段、版本与来源 | 样本与评价口径 | 结果 | Mock | 真实本地隔离服务 | 真实模型 | 真人审批 |
| --- | --- | --- | --- | --- | --- | --- |
| [1 部署与迁移](STAGE1_ACCEPTANCE_2026-11-15_14-50-13.md) · `2bee6ee` 候选 | 2 轮故障与恢复，重启后回读 | 两轮均恢复。后端 2,818 通过、105 跳过，190 个子测试通过，前端 88 通过 | 模型回放与测试身份 | Compose、MySQL、PostgreSQL、Prometheus、Loki | 未在该组验证 | 仅 Windows 自动化 |
| [1 P95 复验](STAGE1_REPAIR_AND_DEMO_ACCEPTANCE_2026-11-21_11-29-58.md) · `89329b0` 候选 | 既有告警窗口 41 个采样位置 | P95 有 9 个有效样本和 1 条修正提示，保留缺口 | 异常响应夹具 | Prometheus 3.15.0 与业务回读 | 0 次 | 未测 |
| [2 检索](STAGE2_KNOWLEDGE_ACCEPTANCE_2026-11-21_14-38-26.md) · `4722ede` · 查询集 1.0 | 16 份文档、30 条查询，25 正例、5 无匹配 | 混合检索命中 25/25，无匹配 5/5，禁用命中 0/30 | 无模型决策，确定性向量 | MySQL 8.4.13、词法与向量检索 | 外部 Embedding 未测 | 未测 |
| [2 真实 RAG 历史联调](STAGE2_REAL_MODEL_ACCEPTANCE_2026-11-23_14-33-46.md) · `8507403` 候选 | 1 个订单告警，1 次 Attempt，6 轮请求 | `deepseek-flash` 使用 13 次工具，5 个手册命中、1 条有效内联引用、废弃引用 0。输入 90,594、输出 9,911 Token，费用未知 | 同报告另有门禁夹具 | 真实本地告警、指标、日志、引用跳转、恢复与重启 | 仅此历史样例，不外推准确率 | 未执行处置 |
| [3 实时调查与人工输入](STAGE3_M3_2_WORKBENCH_ACCEPTANCE_2026-12-01_16-34-32.md) · M3.1–M3.2 | 1 条浏览器断线重连与回复链路 | 续传 32 条，终态 60 条与数据库逐条核对，重复回复仅消费 1 次，越权 403，过期 409 | 模型、工具输入与测试身份 | MySQL、FastAPI、Nginx、Edge | 0 次 | 人工线索不授予修复权 |
| [3 stdio MCP](STAGE3_M3_3_MCP_ACCEPTANCE_2026-12-02_18-48-27.md) · M3.3 | 2 个工具，2 个允许服务，覆盖健康、区间、无数据、非法输入、超时 | 真实发现与调用成功，越界拒绝。故障时进程 HTTP 200，但 64/64 次订单查询失败，恢复后业务查询成功 | 自动化含 HTTP 替身 | 独立 Demo、真实 MCP 客户端 | 0 次 | 无写工具 |
| [4 诊断](STAGE4_M4_1_EVALUATION_BASELINE_2026-12-03_17-06-41.md) · M4.1 v1 | 8 个冻结案例，两组 16 个独立 Session | 两组已知根因各 5/5，证据不足各 3/3，启用 RAG 有效引用 6/6 | 模型与观测回放 | MySQL、检索、Worker | 0 次，Token 与费用不适用 | 语义待审 |
| [4 共享库](STAGE4_M4_2_SHARED_DB_LOAD_2026-12-04_15-57-47.md) · M4.2 v1 | 同一批夹具，低中高各跑 Before 和 After。操作观测 2,497 + 2,371 条 | After 3/3 档通过，36 次补齐，1,003 条事件无丢重 | 模型回放和命令生成 | 专用 MySQL、回环 HTTP/SSE | 0 次 | 未测 |
| 4 交付 · M4.3 · `0be8cc1` 候选 | 1 个新告警、3 份历史快照、1 次双组诊断复跑 | 见下节本轮记录 | 演示模型与诊断回放 | 隔离 Compose、MySQL、Playwright、stdio | 0 次 | 未测 |

### 检索与诊断的分母

[检索快照](../evaluation/baselines/stage2_retrieval_v1.json) 摘录原报告 dev、holdout 和 all 共 12 行。下表为 all。Recall@5 统计前五名包含任一期望文档的正例，MRR 用首条命中的倒数排名在 25 个正例上取均值，未命中记 0。单独向量检索漏掉 `q14` 至 `q20`，涉及旧文档与中文改写。[查询标注](../knowledge/eval/queries.json)

| 方法 | Recall@5 | MRR | 正确无匹配 | 禁用命中 | P95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| mysql_ngram | 25/25 | 0.940 | 5/5 | 0/30 | 8.63 |
| vector_cosine | 18/25 | 0.650 | 5/5 | 0/30 | 16.64 |
| hybrid_rrf | 25/25 | 0.940 | 5/5 | 0/30 | 20.87 |
| offline_bm25 | 25/25 | 0.940 | 5/5 | 0/30 | 0.98 |

[冻结案例](../evaluation/cases/m4_1_v1.json)的两组使用相同提示、预算和脚本。仅在工具作用域内切换 `search_runbooks`。时间从 Incident 持久化到 Worker 结束并回读，最近秩 P95 在 8 案中等于最大值。手册引用须匹配实际保存的已发布切片。6/6 条引用的来源与坐标有效，其中仅 1/6 与预标注章节范围交叠。两组根因成绩相同，无法用来证明真实模型有准确率增益。

| 组别 | 根因命中 | 保留待核实 | 有效引用 | 废弃 SOP | 工具 / 轮次 | P50 / P95 (ms) |
| --- | --- | --- | --- | ---: | --- | --- |
| no_rag | 5/5 | 3/3 | 0/0 不适用 | 0 | 46 / 16 | 2961.572 / 3802.966 |
| with_rag | 5/5 | 3/3 | 6/6 | 0 | 54 / 24 | 3679.954 / 4540.848 |

### 并发负载与容量边界

按检索线程、Worker、命令线程和 SSE 客户端排序。每档 192 次只读检索，12 个 Worker 调查目标。分位数只取成功样本。三档的 Before 和 After 均观察到 SSE 丢失 0、重复 0，调查完成量仍需单独核对。

| 档位与并发 | 死锁 Before → After | 调查完成 Before → After | 只读检索 P95 (ms) | 50 ms 慢查询增量 |
| --- | --- | --- | --- | --- |
| 低 2/2/4/2 | 3 → 0 | 12/12 → 12/12 | 251.09 → 190.93 | 8 → 14 |
| 中 6/4/8/6 | 4 → 0 | 12/12 → 12/12 | 779.02 → 506.60 | 14 → 22 |
| 高 12/8/16/12 | 11 → 0 | 11/12 → 12/12 | 3124.27 → 2692.17 | 14 → 41 |

Before 高档有一次 90 秒排空超时。After 高档 Worker 领取 P95 为 175.63 ms，SSE 实时和重连补齐 P95 分别为 1078.31 和 3412.10 ms。相同口径的分项见负载详情。仅覆盖小语料、单机、临时内存盘与短批次，未测生产容量、长稳、多机及外部模型延迟。

## 8. 本轮验收记录

2026-12-12，北京时间。`main` 基线为 `0be8cc1fedf05497878c07c5839531881ba71284`。开始时本地 HEAD、跟踪分支与查询到的远端 main 相同。下列结果针对在该基线上叠加本轮工作区改动的候选版本，未提交、未推送、未外部部署。`real_model_requests=0`。第 7 节的 DeepSeek 数字只属于 11 月 23 日的历史联调。

### 干净目录与业务链路

将 Git 跟踪文件的当前内容和本次新增的源码、快照与测试导出到独立目录。构建时 541 个文件，排除 `.git`、`.env`、`data/`、依赖缓存、构建产物及原有 24 项未跟踪内容。镜像构建与业务验收完成后只补齐本报告和 README 索引等文档改动。覆盖同机模拟第三方复现，尚无来自另一台电脑或已发布提交的独立验收。

| 检查 | 实测结果 |
| --- | --- |
| 构建与启动 | Compose v5.5.1 独立项目、子网及卷，回环 24843、24844。11 个容器，迁移 `0001` → `0006_knowledge_base` 正常退出，`/readyz` 只读就绪。agent 镜像 `pip check` 无损坏依赖，成功导入 `evaluation` 和 `evaluation.runner` |
| 检索 | 全量 30 条，重复导入后仍为 16 份、16 个版本、80 个切片，13 份已发布、67 个已发布切片。四种方法的 Recall@5、MRR、无匹配和禁用命中与第 7 节 all 表相同。按表中顺序，首次 P95 为 8.95、19.07、15.85、0.55 ms，按第 2 节入口复查为 6.42、8.73、11.85、0.56 ms。未另跑 dev、holdout |
| 告警与证据 | `HighHttp5xxRate`，Incident `inc-15cc697e`，Session `ses-1c053eee48ab4bec8d6998d481e25b9c`。5xx 比例峰值 100%，5xx、P95、CPU、RSS 各有 3、3、8、9 个采样，Loki 返回 50 条应用异常日志 |
| 决策与引用 | monitor 使用 `demo_replay`，未配置密钥。2 轮脚本回放，4 次工具执行，含自动版本探针、指标、日志与手册检索。回答引用 `order-service-high-http-5xx@ver-49ac7a996550d3f421e8bfc1#L20-L22`，与已发布切片一致。根因仍待核实 |
| 恢复 | 10:20:12 告警解除，10:20:13 独立 `order_read_query` 首次验证通过。隔离 MySQL 重启后 Incident 与 Session 回读一致。清理前两个故障开关均为 false，订单服务活动告警 0，`/order` 返回 200、`order-db` 及订单 1，商品 `demo-order`，数量 1 |
| 浏览器 | Playwright 驱动真实 Edge 147.0.3912.98，直连演示栈。现场从 QUEUED 进入 COMPLETED，看到 42 个不同事件，稍后重开时看到 43 个。跳转手册高亮第 20–22 行。历史列表 3 行，诊断表 2、16 行，负载表 6、12、6、6 行，检索表 12、2 行。检查 1440×900 和 390×844、键盘访问、横向滚动、减少动效与页面溢出。应用控制台错误、Page Error、工作台 HTTP 5xx 均为 0。故障注入时订单接口的预期 5xx 单独统计 |
| MCP 与架构图 | 真实 stdio 客户端在镜像内发现 2 个只读工具，两个允许服务的健康状态均为 ok，`service_scrape_up` 和 `postgres_up` 各返回 4 个样本。越界服务返回 `service_not_allowed`。Windows 首次因客户端过滤 `ProgramFiles` 找不到 Compose，按 README 传入后成功。Mermaid 11 在浏览器解析并渲染出 18 个节点、21 条连线 |

### 诊断与负载复跑

M4.1 使用上面的干净镜像和专用 MySQL 8.4.13。两组共 16 个 Session，结果与第 7 节诊断表一致，耗时单列。`no_rag` 的 P50 / P95 为 1879.076 / 2273.383 ms，`with_rag` 为 1922.833 / 2741.085 ms。归档和新结果分别通过原有 v1 校验。新 `replay_sha256` 为 `5447411c8dd3cfc5f408f01b56d2ccb6d6aa241fe59a7c736ea1388c46fffa30`。两份 JSON 仅 `git_sha`、`git_worktree_dirty`、`wall_time` 和 `replay_sha256` 不同。第 4 节的 `content_sha256` 两端相同。没有改写旧归档，也没有为镜像填入虚构的提交号。

M4.2 在保留 Git 元数据的同版工作区使用隔离锁定依赖，连接第 4 节的专用实例，完整复跑当前代码低、中、高三档。这是优化后单次测量。没有重建历史 Before。宿主还运行过其他测试，不宜用本次延迟推算优化幅度。

| 档位 | 观测条数 | 墙钟秒 | 死锁 / 慢查询 | 只读检索 P95 (ms) | Worker 领取 P95 (ms) | SSE 实时 / 重连 P95 (ms) | SSE 事件 |
| --- | ---: | ---: | --- | ---: | ---: | --- | ---: |
| 低 | 735 | 22.971 | 0 / 13 | 161.061 | 51.473 | 797.437 / 835.969 | 335 |
| 中 | 785 | 27.428 | 0 / 19 | 534.548 | 110.574 | 965.950 / 2103.161 | 335 |
| 高 | 858 | 41.918 | 0 / 35 | 2862.597 | 477.825 | 1478.352 / 3397.643 | 333 |

3/3 档通过。逐条核对 2,378 条 JSONL 与聚合计数，错误及超时为 0。每档完成 12/12 个调查、12 次重连。共 1,003 条 SSE 事件，丢失与重复均为 0。未匹配命令、未归还连接和 SQL 摘要丢失均为 0。复查评测临时 schema 已移除。高档检索与重连仍有秒级尾延迟。

### 自动化回归与异常记录

- 后端为 Python 3.12.14、测试锁和隔离 MySQL 8.4.13，回环端口 24343。`pytest` 共 **182/182 通过**，用时 362.20 秒。覆盖 `test_web_evaluations`、`test_frontend_contract`、`test_web_api`、`test_web_knowledge`、`test_web_investigation`、`test_session_sse`、`test_diagnosis_evaluation`、`test_shared_db_load`、`test_mcp_server`、`test_dependencies` 和 `test_demo_replay`。这是组合回归，未执行全仓或远端 CI。
- Windows 下使用 `-S` 时需补上隔离目录的 pywin32 路径。早期缺少该路径导致收集失败。禁用插件自动发现后另有 8 个异步 MCP 用例未执行成功，最终显式加载 `-p anyio.pytest_plugin`。重复使用的测试实例在一次组合回归中通过 181/182，语句摘要槽已占满 20,000/20,000，单独复现时丢失 3,915 条摘要。换相同配置全新测试实例后整组通过，结束时占用 11,301/20,000，丢失 0。保留原统计完整性检查。
- 前端为 Node.js 24.15，`npm test` 共 **10 个文件、121/121 通过**，`npm run build` 的 TypeScript 校验与 Vite 构建通过。一次中间运行的 Remediation 页面断言超时，单文件复测 25/25，最终全组通过，未修改该测试。评测和知识库按路由加载，主包 486.76 kB，评测分包 6.04 kB，均为未压缩体积。
- 重新导出 JSON 契约。新增两条 GET 的类型等价、负例、空态与错误态验证，SSE 契约文件 SHA-256 保持 `e519121e2f58f59ea244e86e7598b83d4f7aba8bea73f42913f9e9564d7658a4`。评测接口仅投影三份白名单快照，不读取业务库、不启动任务。添加新归档需同步审核文件摘要、结构与验证范围。

### 文件与交付边界

| 范围 | 新增 | 修改 |
| --- | --- | --- |
| 只读 API 与快照 | `web_api/evaluation_views.py`、`evaluation/baselines/stage2_retrieval_v1.json` | `web_api/app.py`、`web_api/schemas.py` |
| 演示、镜像与诊断 | 无 | `.dockerignore`、`deploy/Dockerfile`、`model_client/demo_replay.py`、`scripts/stage1_demo_acceptance.py`、`evaluation/__main__.py`、`evaluation/runner.py` |
| 工作台 | `frontend/src/pages/EvaluationsPage.tsx` | `frontend/src/App.tsx`、`frontend/src/api/client.ts`、`frontend/src/api/types.ts`、`frontend/src/styles.css` |
| 测试与契约 | `tests/test_web_evaluations.py`、`frontend/tests/evaluations.test.tsx` | `tests/test_demo_replay.py`、`tests/test_diagnosis_evaluation.py`、`tests/test_frontend_contract.py`、`frontend/tests/api-contract.json`、`frontend/tests/contract.test.ts` |
| 文档 | 本报告 | `README.md` |

未新增项目依赖，未修改数据库结构、告警阈值、调查预算、工具权限或正式审批路径。演示只在原工具列表包含手册检索时调用它。新增的 `--require-runbook` 对演示开启严格核验，`--compare` 用于跨检出核对诊断内容。临时浏览器和图表校验工具独立安装。

确认业务恢复后已删除演示项目的容器、6 个具名卷与网络，以及本轮专用测试和评测实例、网络、项目镜像标签。宿主 3306 只核对系统监听元数据，未连接数据库。对 `.env`、`data/`、`docs/assets/` 和原 24 项未跟踪内容复查，9,376 个文件的字节数、修改时间与 SHA-256 全部一致，2,048 个目录的路径与修改时间一致。系统对其中 661 个目录返回了不同的目录大小，未发现文件增删或内容差异。

阶段 4 及四阶段计划按本地可复现交付标准可以收口。真实模型批量对照、真人审批、生产容量、远端自动化及正式发布均未由本轮验证。
