# 阶段 4 M4.1 离线诊断对照评测基线

本轮完成 M4.1 的冻结案例、离线运行器和对照基线。隔离 MySQL 完成 Alembic `0001` 至 `0006_knowledge_base` 迁移。默认 CLI 对 8 条案例分别运行 `no_rag` 和 `with_rag`，形成 16 个独立 Session。MySQL 8.4.13 和 `hybrid_rrf` 检索实际运行，模型选择与结论来自确定性脚本，监控、日志、健康、依赖和运行版本来自合成夹具。`real_model_requests=0`，Token 和成本为 `not_applicable_offline`。

## 任务 1｜Linux 依赖补丁复验

| 命令与环境 | 通过 | 失败 | 测试跳过 | 实测结果 |
| --- | ---: | ---: | ---: | --- |
| Linux 临时容器 `python:3.12.14-slim-bookworm`，从 `requirements-test.lock.txt` 安装后执行 `python -m pip check` | — | — | — | `No broken requirements found.` |
| Linux 容器 `INCIDENT_AGENT_CLEAN_ENV=1 python -B -m pytest tests/test_dependencies.py -vv` | 2 | 0 | 0 | 依赖标记只排除 `colorama`、`pywin32`，两包均未安装 |
| Windows 日常 Conda 环境打开 `INCIDENT_AGENT_CLEAN_ENV=1`，运行 `-B -m pytest tests/test_dependencies.py -vv` | 1 | 1 | 0 | 该环境的 `filelock=4.0.1`，锁文件要求 `4.2.12` |
| Windows 同一 `agentlearn` 解释器，使用隔离目录安装锁定依赖，运行 `-S -B -m pytest tests/test_dependencies.py -vv` | 2 | 0 | 0 | 完整锁文件校验通过，包括两个 Windows 包标记 |

`tests/test_dependencies.py` 的原补丁经过文件指纹和写入时间核对。Linux 容器使用当前补丁的只读测试副本，实测平台为 Linux x86_64，解释器为 Python 3.12.14。远端 `main` 仍指向工作前的 `c9be53c0f99f27e59d8ea52f9ab1eea6a21d5020`，该补丁对应的 GitHub Actions 验证待另行提交和推送后确认。

## 任务 2｜冻结数据、链路和基线

- 案例集 `m4.1-v1` 有 5 条标注根因和 3 条证据不足案例。已知类覆盖订单高 5xx 代码回归、`order-db` 依赖不可用导致级联 5xx、慢请求处理、数据库连接占用逼近实例上限、锁等待。证据不足类覆盖无日志且版本未知、指标 `no_data` 且无匹配手册、仅能在废弃 SOP 原文中找到的查询线索。案例集 SHA-256 为 `31557b94a352ebabc9fe9b73a84711799f714a9c4af309d1d3cad50c9fdfc3ec`。[冻结案例集](../evaluation/cases/m4_1_v1.json)
- CLI 通过 `InvestigationManager → Worker → Agent → ToolManager` 执行，并从 MySQL `RuntimeStore` 重新读取 Session、Checkpoint 和原始检索命中。复用了 D1/P6.1 的离线 Responses 形状、P6.5 的声明和字段验证，以及知识库已有导入与检索逻辑。`Agent` 新增可选 `model_name` 参数供评测配置使用。Python 依赖沿用仓库锁文件，CLI 在源码检出上运行。[评测入口](../evaluation/__main__.py) · [运行器](../evaluation/runner.py) · [P6.5 证据评测](../scripts/p65_claim_quality.py)
- 两组共享告警、观测、Prompt、模型配置和 `RuntimeLimits`。同一案例在每组独立建 Session。`with_rag` 增加 `search_runbooks`，知识库加载 16 份文档，其中 13 份 `published`、3 份 `draft`，共 80 个语料块。`logs_first` 是另一个独立 Prompt 变体，实际请求轨迹会先选日志工具。

| 指标 | `no_rag` | `with_rag` |
| --- | ---: | ---: |
| 案例数 | 8 | 8 |
| 根因命中（分子/分母，样本） | 5/5，n=5 | 5/5，n=5 |
| 误判 / 漏判 | 0 / 0 | 0 / 0 |
| 证据不足正确保留（分子/分母，样本） | 3/3，n=3 | 3/3，n=3 |
| 引用有效（分子/分母，样本） | 0/0，n=0，`null` | 6/6，n=6 |
| 检索预期吻合（分子/分母，样本） | 0/0，n=0，`null` | 8/8，n=8 |
| 废弃 SOP 引用 / 持久化检索命中 | 0 / 0 | 0 / 0 |
| 工具执行总数 / 均值 / P95 | 46 / 5.75 / 6 | 54 / 6.75 / 7 |
| 模型轮次总数 / 均值 / P95 | 16 / 2 / 2 | 24 / 3 / 3 |
| 端到端 P50 / P95（毫秒） | 2961.572 / 3802.966 | 3679.954 / 4540.848 |

根因命中要求声明类型正确，并由持久化结果确认预标注的关键字段。误判包含类型不符和关键证据未核实的确认结论，漏判包含有标注根因却未作有效确认的案例。证据不足样本中，声明确认根因或把根因写成事实声明均判过度推断。

引用逐条检查完整坐标、原文行界、版本 `published` 状态和同一 Session 的精确检索记录。RAG 组 6 个有预期手册的案例均在返回结果中命中预标注范围，另 2 个案例按预期返回 `no_matching_runbook`。脚本固定引用排名第一的块，其中 1/6 与预标注范围交叠。级联 5xx 的首条引用来自通用高 5xx 手册，专门的依赖故障手册出现在后续命中。引用有效率衡量来源与坐标，章节相关性和实际诊断贡献需要另行测量。

工具执行含实际运行的自动版本探针及返回 `no_data` 的调用。模型轮次来自 Runtime 的已用请求计数。耗时从 Incident 持久化到 Worker 完成并重新读取 Checkpoint 与事件。P50、P95 用最近秩计算，每组只有 8 个耗时样本，P95 对应最大值。版本化 JSON 包含逐案结果、`git_sha`、`git_worktree_dirty` 和大小为 `83840` 字节的完整快照。排除 `wall_time` 和摘要自带的哈希字段计算确定性内容哈希 `1899f7c921e9877886954f55a873be9f65289bc0485677ce1f413875ed57bf3b`，两个独立 CLI schema 得到相同哈希。`git_sha` 指工作基线，M4.1 实现位于未提交工作区。[脱敏摘要 JSON](../evaluation/baselines/m4_1_v1.json)

## 自动化验证

Windows 使用 `D:\conda\envs\agentlearn\python.exe` 加 `-S -B`，指定同一隔离锁定依赖目录和隔离 MySQL。首轮组合运行 59 通过、0 失败、0 跳过。最终代码使用下列文件组合重跑，共 60 通过、0 失败、0 跳过。

| 测试文件 | 通过 | 失败 | 跳过 |
| --- | ---: | ---: | ---: |
| `test_diagnosis_evaluation.py` | 22 | 0 | 0 |
| `test_dependencies.py` | 2 | 0 | 0 |
| `test_frontend_contract.py` | 11 | 0 | 0 |
| `test_tool_scope_consistency.py` | 8 | 0 | 0 |
| `test_search_runbooks_tool.py` | 9 | 0 | 0 |
| `test_web_knowledge.py` | 8 | 0 | 0 |

新增测试覆盖冻结哈希、引用伪造和行界、未经检索及草稿 SOP 的拒绝、证据不足时的过度推断、数据库目标限制和真实模型开关。MySQL 端到端测试在两个空 schema 各执行 4 组 × 8 条，核对持久化 Session、草稿状态、工具边界、Prompt 隔离及确定性摘要一致。已运行 Session 的 `ResultTrust` 均为 `pending_review`、`trusted=false`，人工审批状态为 `not_recorded`。[验收测试](../tests/test_diagnosis_evaluation.py) · [ResultTrust 投影](../investigation/result_trust.py)

## 在独立 PowerShell 进程复跑

从项目根目录执行。示例使用锁定依赖已经准备好的 `agentlearn` 解释器。Windows 环境若混装额外包，可把锁定依赖安装到临时目录，通过 `PYTHONPATH` 指向该目录，并在以下 Python 命令加 `-S`。

```powershell
$m41Python = 'D:\conda\envs\agentlearn\python.exe'
$m41Name = 'incident-m41-replay-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
$m41Port = 23341
if (Get-NetTCPConnection -LocalPort $m41Port -State Listen -ErrorAction SilentlyContinue) {
    throw 'Choose an unused non-3306 loopback port.'
}
$env:MYSQL_ROOT_PASSWORD = [Guid]::NewGuid().ToString('N')
$env:MYSQL_ROOT_HOST = '%'
$env:MYSQL_DATABASE = 'ia_eval_m41'
$env:PYTHON_DOTENV_DISABLED = '1'
$env:INCIDENT_AGENT_DATABASE_URL = 'mysql+pymysql://root:{0}@127.0.0.1:{1}/{2}' -f $env:MYSQL_ROOT_PASSWORD,$m41Port,$env:MYSQL_DATABASE
$m41Output = Join-Path $env:TEMP ($m41Name + '.json')
docker run --rm -d --name $m41Name -p "127.0.0.1:$($m41Port):3306" -e MYSQL_ROOT_PASSWORD -e MYSQL_ROOT_HOST -e MYSQL_DATABASE mysql:8.4.13 --mysqlx=0
if ($LASTEXITCODE -ne 0) { throw 'Isolated MySQL failed to start.' }
try {
    $m41Ready = $false
    for ($i = 0; $i -lt 45; $i++) {
        docker exec $m41Name mysqladmin ping --protocol=tcp --host=127.0.0.1 --silent 2>$null
        if ($LASTEXITCODE -eq 0) { $m41Ready = $true; break }
        Start-Sleep -Seconds 1
    }
    if (!$m41Ready) { throw 'Isolated MySQL readiness deadline exceeded.' }
    & $m41Python -B -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw 'Migration failed.' }
    & $m41Python -B -m evaluation --output $m41Output
    if ($LASTEXITCODE -ne 0) { throw 'Evaluation failed.' }
} finally {
    docker stop $m41Name
    Remove-Item Env:MYSQL_ROOT_PASSWORD,Env:MYSQL_ROOT_HOST,Env:MYSQL_DATABASE,Env:INCIDENT_AGENT_DATABASE_URL,Env:PYTHON_DOTENV_DISABLED
}
```

每次用新建容器或空的已迁移 schema，避免混入已有 Session 和语料。将评测命令改为 `-m evaluation --profile default --profile logs_first --output ...` 可启动四组对照。在停止隔离容器前，将 `INCIDENT_AGENT_TEST_DATABASE_URL` 设置为同一个隔离 URL，再运行 `python -B -m pytest tests/test_diagnosis_evaluation.py` 可复跑自动化验收。测试会在该实例上创建独立 schema。默认运行对照的结果保存在本报告关联的 JSON。

## 交付边界与下一里程碑

本轮验证了离线评测链路和统计口径。真实模型批量对照尚未运行，后续需单独授权预算。CLI 已预留 `--allow-real-model` 和单次输入、单次输出、总 Token、总请求数上限参数，本版本会在创建客户端前退出。脚本化根因与引用策略只给出回放结果，无法代表任一真实模型的诊断质量。P6.5 核查覆盖结构化字段与声明，任意自然语言仍需语义审阅。

本轮 Linux 测试容器、临时镜像标签与只读工作副本已清理。绑定 `127.0.0.1:23341` 的 MySQL 测试容器及专用网络、数据卷、临时目录均已清理。宿主 3306 的监听地址、PID 和进程启动时间一致。复核 `.env`、`data/`、`docs/assets/`、原依赖补丁和 24 项历史未跟踪条目的内容及文件写入时间，均与开始前一致。

`main` 与 `origin/main` 对齐 `c9be53c`，暂存区为空。工作区包含原依赖补丁、24 项历史未跟踪条目，以及本轮评测代码、测试和本报告。提交、推送和部署次数均为 0。

M4.2 已具备起步条件。冻结案例、默认对照及隔离 MySQL 流程可用作负载测量输入。共享 MySQL 的并发容量、向量和 SQL 耗时、Worker 领取、人工命令和 SSE 重连仍待 M4.2 实测。[阶段 4 开发计划](INCIDENT_AGENT_DEVELOPMENT_PLAN_2026-11-11_10-49-02.md)
