"""Read immutable, reviewed snapshots only. No runtime, evaluator or DB access."""

from hashlib import sha256
import json
import re

from fastapi import HTTPException

from web_api.queries import ROOT, public_text
from web_api.schemas import EvaluationDetail, EvaluationList, EvaluationSummary


BASELINES = ROOT / "evaluation" / "baselines"


def _public(value):
    if isinstance(value, str):
        # Mask paths as a whole, including spaces. Ratios and citation line
        # ranges are ordinary cells, not filesystem paths.
        if re.search(r"[A-Za-z]:[\\/]|\\\\|(?:^|\s)/[A-Za-z._]|://", value):
            return "[redacted]"
        return public_text(value, limit=512)
    if isinstance(value, list):
        return [_public(item) for item in value]
    if isinstance(value, dict):
        return {key: _public(item) for key, item in value.items()}
    return value


def _table(title, columns, rows):
    return {"title": title, "columns": columns, "rows": rows}


def _ratio(metric):
    n = metric["denominator"]
    return f"{metric['numerator']}/{n}" if n else "不适用（0/0）"


def _diagnosis(data):
    groups = data["groups"]
    control, rag = (group["metrics"] for group in groups)
    timing = {row["group_id"]: row for row in data["wall_time"]["groups"]}
    rows, cases = [], []
    for group in groups:
        arm = group["rag_mode"]
        stats = group["metrics"]
        duration = timing[group["group_id"]]
        rows.append([
            arm,
            _ratio(stats["root_cause_hit_rate"]),
            _ratio(stats["insufficient_evidence_retention_rate"]),
            _ratio(stats["citation_validity_rate"]),
            stats["deprecated_sop_citations"],
            stats["tool_executions"]["total"],
            stats["model_rounds"]["total"],
            duration["p50_ms"],
            duration["p95_ms"],
        ])
        for case in group["cases"]:
            hits = case["runbooks"]["citations"]
            cases.append([
                case["case_id"], arm, case["declared_root_cause"] or "待核实",
                {"hit": "命中", "held": "保留待核实"}[case["outcome"]],
                case["tool_executions"], case["model_rounds"],
                "、".join(hit["citation"] for hit in hits) or "无引用",
            ])
    return {
        "kind": "diagnosis",
        "title": "诊断对照评测",
        "dataset_version": data["dataset"]["dataset_version"],
        "sample_count": data["dataset"]["case_count"],
        "sample_unit": "个案例 × 2 组",
        "execution_mode": data["model_mode"],
        "metrics": {
            "根因命中 · 各组": _ratio(control["root_cause_hit_rate"]),
            "保留待核实 · RAG": _ratio(rag["insufficient_evidence_retention_rate"]),
            "有效引用 · RAG": _ratio(rag["citation_validity_rate"]),
        },
        "scope_note": "Mock 脚本决定工具选择和结论。实际运行 MySQL、Worker 和手册检索，未测模型推理能力。",
        "tables": [
            _table(
                "诊断结果与端到端耗时",
                ["组别", "根因命中", "保留待核实", "有效引用", "废弃 SOP", "工具总数",
                 "总轮次", "P50 (ms)", "P95 (ms)"],
                rows,
            ),
        ],
        "samples": _table(
            "逐案诊断与引用",
            ["案例", "组别", "结论", "判定", "工具", "轮次", "引用坐标"],
            sorted(cases),
        ),
        "methodology": [
            "同一提示、预算与合成告警窗口。5 案有已知根因，3 案证据不足。引用按实际声明逐条核对已发布版本与持久化命中。",
            "耗时从 Incident 落库到 Worker 完成并回读 Checkpoint，每组 8 次，按最近秩取分位数。",
            "Token 用量和成本均不适用（离线回放），工具总数包含自动版本探针。",
        ],
        "known_limitations": [
            "两组根因命中相同，无法据此推断 RAG 对真实模型准确率的增益。",
            "手册只提供排查线索。字段核验未覆盖任意自然语言结论，也没有人工语义审批。",
        ],
        "source_report": "STAGE4_M4_1_EVALUATION_BASELINE_2026-12-03_17-06-41.md",
    }


def _pair(distribution):
    return f"{distribution['p50']:.2f} / {distribution['p95']:.2f}"


def _load(data):
    levels = {"low": "低", "medium": "中", "high": "高"}
    overview, retrieval, runtime, samples = [], [], [], []
    total = 0
    for phase in ("before", "after"):
        for run in data[phase]["runs"]:
            label = f"{phase.title()} · {levels[run['level']]}"
            audit = run["invariants"]
            delta = run["mysql"]["delta"]
            ops = run["operations"]
            total += sum(op["samples"] for op in ops.values())
            overview.append([
                label, "通过" if run["passed"] else "未通过",
                delta["Innodb_deadlocks"], delta["Slow_queries"],
                f"{audit['worker_sessions_completed']}/{audit['worker_sessions_expected']}",
                audit["sse_events_delivered"], audit["sse_reconnects"],
                audit["sse_lost"], audit["sse_duplicates"],
            ])
            for key, name in (("retrieval_read", "只读"), ("retrieval_tool", "调查内")):
                op = ops[key]
                parts = op["retrieval"]
                retrieval.append([
                    label, name, op["latency_ms"]["n"],
                    *(_pair(parts[field]) for field in (
                        "vector_pool_count", "vector_candidate_count",
                        "lexical_candidate_count", "embedding_ms", "sql_read_ms",
                        "similarity_ms", "total_ms",
                    )),
                ])
            runtime.append([
                label, *(_pair(ops[key]["latency_ms"]) for key in (
                    "claim", "enqueue_manual", "answer", "message",
                    "sse_live", "sse_reconnect",
                )),
            ])
            sample = run["sample_ids"]["retrieval_tool"]
            samples.append([
                label, sample["incident_id"], sample["session_id"],
                sample["tool_call_id"], sample["observation_id"],
            ])

    def deadlocks(phase):
        return " / ".join(
            str(run["mysql"]["delta"]["Innodb_deadlocks"])
            for run in data[phase]["runs"]
        )

    after = data["after"]["runs"]
    return {
        "kind": "load",
        "title": "共享 MySQL 并发负载",
        "dataset_version": data["dataset"]["case_version"],
        "sample_count": total,
        "sample_unit": "条操作观测",
        "execution_mode": "local_load",
        "metrics": {
            "死锁 · Before": deadlocks("before"),
            "死锁 · After": deadlocks("after"),
            "SSE 事件 · After": str(sum(
                run["invariants"]["sse_events_delivered"] for run in after
            )),
        },
        "scope_note": "本地 MySQL 8.4.13、真实 HTTP 与 SSE。模型响应和人工命令由脚本产生，未进行真人审批。",
        "tables": [
            _table(
                "并发与一致性",
                ["阶段 · 档位", "结果", "死锁", "慢查询", "调查完成", "SSE 事件",
                 "重连", "丢失", "重复"],
                overview,
            ),
            _table(
                "检索分项 · P50 / P95",
                ["阶段 · 档位", "入口", "样本", "向量池", "向量候选", "词法候选",
                 "Embedding (ms)", "SQL (ms)", "相似度与融合 (ms)", "总计 (ms)"],
                retrieval,
            ),
            _table(
                "Worker、人工命令与 SSE · P50 / P95 (ms)",
                ["阶段 · 档位", "Worker 领取", "发起调查", "回答", "消息", "实时", "重连补齐"],
                runtime,
            ),
        ],
        "samples": _table(
            "调查内检索关联样本",
            ["阶段 · 档位", "Incident ID", "Session ID", "工具调用 ID", "观测 ID"],
            samples,
        ),
        "methodology": [
            "总数汇总两阶段各档所有操作，含空轮询与失败。只对成功样本取最近秩分位数。每档独立建库，192 次只读查询，12 个调查目标。",
            "按检索、Worker、命令、SSE 的顺序，低档并发 2/2/4/2，中档 6/4/8/6，高档 12/8/16/12。慢查询阈值 50 ms。",
            "实时延迟从事件写入计至读完帧，重连从带 Last-Event-ID 请求计至最后一帧补齐。",
        ],
        "known_limitations": [
            "Before 高档有一次 90 秒排空超时。After 高档慢查询从 14 增至 41，尾延迟仍限制容量。",
            "只测单机和 67 个已发布切片，未测生产磁盘、多机、持续流量或在线模型。",
        ],
        "source_report": "STAGE4_M4_2_SHARED_DB_LOAD_2026-12-04_15-57-47.md",
    }


def _retrieval(data):
    splits = data["splits"]
    overall = splits["all"]
    hybrid = next(
        row for row in data["methods"]
        if row["split"] == "all" and row["method"] == "hybrid_rrf"
    )
    rows = []
    for method in sorted(data["methods"], key=lambda row: row["split"] != "all"):
        split = splits[method["split"]]
        rows.append([
            method["split"], method["method"],
            f"{split['positive']} / {split['no_match']}",
            *(f"{method[key]:.3f}" for key in ("recall_at_5", "mrr", "no_match", "forbidden")),
            method["p95_ms"], method["mean_candidates"], method["misses"],
        ])
    return {
        "kind": "retrieval",
        "title": "Runbook 检索对照",
        "dataset_version": data["dataset_version"],
        "sample_count": overall["positive"] + overall["no_match"],
        "sample_unit": "条标注查询",
        "execution_mode": "local_retrieval",
        "metrics": {
            "RRF Recall@5": f"{hybrid['recall_at_5']:.3f}",
            "MRR": f"{hybrid['mrr']:.3f}",
            "P95": f"{hybrid['p95_ms']} ms",
        },
        "scope_note": "阶段 2 本地 MySQL 与离线向量检索实测。16 份文档中 13 份已发布，3 份废弃草稿不参与召回。",
        "tables": [_table(
            "四种检索方式 · 全量与分集",
            ["分集", "方法", "正例 / 无匹配", "Recall@5", "MRR", "no_match",
             "forbidden", "P95 (ms)", "平均候选", "未命中"],
            rows,
        )],
        "samples": _table(
            "单独向量检索未命中的查询",
            ["场景", "标注 ID", "数量"],
            [[name, "、".join(ids), len(ids)] for name, ids in data["vector_misses"].items()],
        ),
        "methodology": [
            "80 个切片中 67 个已发布。离线 offline-ngram-v1，256 维。dev 与 holdout 各 15 条，all 为合并结果。",
            "Recall@5 和 MRR 按正例统计，no_match 为负例正确返回空的比例，forbidden 为禁用文档命中率。",
        ],
        "known_limitations": [
            "数据摘录自阶段 2 报告。离线字符向量漏掉旧文档与中文改写共 7 条，未测外部语义向量。",
            "小语料的历史 P95 不代表生产延迟，检索命中也不能证明诊断正确。",
        ],
        "source_report": data["source_report"],
    }


# Versioned archives are immutable. Pin the reviewed bytes with LF endings so
# an edited numeric result cannot silently become a new historical result.
_ARCHIVES = {
    "m4_1_v1": (
        "d45b0b88c9dc607fd6cc28eb9bb27bd535d87eef1dcf109b849a13ac1fd32cfa",
        _diagnosis,
    ),
    "m4_2_load_v1": (
        "8210de630da2b3625ff07237600322bc1c7b2abf94af4312590f50e09eab5960",
        _load,
    ),
    "stage2_retrieval_v1": (
        "65fca7fe59bdb5828ad4c7989f2e9857ac61a428cd3219c9132a9d3dca1798c9",
        _retrieval,
    ),
}


def evaluation_detail(evaluation_id: str) -> EvaluationDetail:
    if evaluation_id not in _ARCHIVES:
        raise HTTPException(404, "evaluation_not_found")
    digest, project = _ARCHIVES[evaluation_id]
    path = BASELINES / f"{evaluation_id}.json"
    try:
        if path.is_symlink() or path.stat().st_size > 1024 * 1024:
            raise ValueError("invalid archive")
        raw = path.read_bytes()
        if sha256(raw.replace(b"\r\n", b"\n")).hexdigest() != digest:
            raise ValueError("archive integrity mismatch")
        data = json.loads(raw)
        view = project(data)
        scope = {
            "mock": view["kind"] != "retrieval",
            "real_local_services": True,
            "real_model": data["real_model_requests"] > 0,
            "human_approval": False,
        }
        view["metrics"] = [
            {"label": label, "value": value}
            for label, value in view["metrics"].items()
        ]
        return EvaluationDetail.model_validate(_public({
            **view,
            "evaluation_id": evaluation_id,
            "version": data["schema_version"],
            "real_model_requests": data["real_model_requests"],
            "git_sha": data["git_sha"],
            "sha256": sha256(raw).hexdigest(),
            "validation_scope": scope,
            "verified_scopes": [key for key, verified in scope.items() if verified],
        }))
    except FileNotFoundError:
        raise HTTPException(404, "evaluation_not_found") from None
    except (OSError, ValueError, TypeError, KeyError, StopIteration):
        raise HTTPException(503, "evaluation_snapshot_invalid") from None


def evaluation_list() -> EvaluationList:
    return EvaluationList(items=[
        EvaluationSummary.model_validate(
            evaluation_detail(key).model_dump(include=set(EvaluationSummary.model_fields))
        )
        for key in _ARCHIVES
    ])
