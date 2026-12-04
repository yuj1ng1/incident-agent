"""Run the M4.2 offline mixed load suite: python -m evaluation.load_test."""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import asdict
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch


LIMITATIONS = [
    "未测外部在线 Embedding API 与真实模型网络延迟。",
    "仅测单机回环 HTTP 和单实例 MySQL，未测多机、真实网关、长时持续流量及生产磁盘。",
    "各档重新导入默认语料并预置相同规模的业务夹具。调度顺序和空领取数会波动。",
    "仅调查内检索具有实际工具调用 ID 与持久化观测 ID。只读查询、人工命令、空领取和非工具 SSE 事件保留适用的实体 ID。",
    "SSE 实时样本从持久化事件的写入时间计至客户端读完 HTTP 帧。重连样本从发起带 Last-Event-ID 请求至补齐离线期间的最后一帧。",
]


def _source_identity():
    from evaluation.cases import ROOT
    from evaluation.runner import _git_identity

    files = sorted({
        "db/config.py", "incident_store.py", "investigation/store.py", "investigation/manager.py",
        "investigation/worker.py", "knowledge/store.py", "knowledge/retriever.py",
        "tools/runbooks.py", "web_api/sse.py", "web_api/app.py", "evaluation/runner.py",
        *(file.relative_to(ROOT).as_posix() for file in (ROOT / "evaluation").glob("load_*.py")),
        *(file.relative_to(ROOT).as_posix() for file in (ROOT / "migrations/versions").glob("*.py")),
    })
    digest = sha256()
    for file in files:
        digest.update(file.encode("ascii") + b"\0")
        digest.update((ROOT / file).read_bytes())
    return _git_identity() | {"source_sha256": digest.hexdigest()}


async def _drain_streams(streams):
    async with asyncio.timeout(5):
        while streams.active_count:
            await asyncio.sleep(0.01)


def _passed(audit, operations, workload, mysql):
    return (
        not any(group["failures"] or group["timeouts"] for group in operations.values())
        and all(audit[name] == 0 for name in (
            "worker_incomplete_sessions", "double_claims", "fence_mismatches",
            "illegal_transitions", "double_active_incidents", "command_mismatches",
            "sse_lost", "sse_duplicates", "sse_unexpected", "correlation_mismatches",
            "sse_active_after_disconnect", "pool_checked_out_after_disconnect",
            "unpooled_connections_after_disconnect", "application_connections_after_dispose",
        ))
        and audit["max_running_workers"] == audit["stale_fence_rejected"] == 1
        and audit["second_active_session_rejected"] == 1
        and audit["sse_reconnects"] == workload.human_sessions
        and operations.get("retrieval_read", {}).get("samples") == workload.read_queries
        and operations.get("retrieval_tool", {}).get("samples") == audit["worker_sessions_expected"]
        and operations.get("enqueue_manual", {}).get("samples") == 2 * workload.manual_starts
        and all(operations.get(kind, {}).get("samples") == 2 * workload.human_sessions
                for kind in ("message", "answer", "sse_live"))
        and mysql["statement_statistics_complete"]
        and {"lexical_fulltext", "vector_pool", "event_cursor", "claim_queue"} <= mysql["explain"].keys()
    )


async def _run_level(control, url, listener, level, profile, dataset, workload):
    from db.config import get_engine
    from evaluation.load_metrics import Trace, summarize_observations
    from evaluation.load_mysql import explain, observe_database, statement_counters
    from evaluation.load_mysql import statement_deltas, status, status_delta
    from evaluation.load_sse import local_stream_server
    from evaluation.load_workloads import MixedWorkload
    from evaluation.runner import CORPUS_DIR
    from knowledge.embeddings import OfflineHashEmbeddingProvider
    from knowledge.evaluator import import_corpus_into_store
    from knowledge.retriever import KnowledgeRetriever
    from knowledge.store import KnowledgeStore
    from tools import runbooks

    db_url = url.render_as_string(hide_password=False)
    engine = get_engine(db_url)
    try:
        with engine.connect() as connection:
            revision = connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            pool_size = engine.pool.size()
        embeddings = OfflineHashEmbeddingProvider()
        corpus = import_corpus_into_store(
            KnowledgeStore(db_url), CORPUS_DIR, embedding_provider=embeddings,
        )
        retriever = KnowledgeRetriever(
            KnowledgeStore(db_url, read_only=True), embedding_provider=embeddings,
        )
        load = MixedWorkload(db_url, retriever, dataset, workload)
        if corpus["documents"] != 16:
            raise RuntimeError("M4.2 requires the default 16-document corpus")
        async with local_stream_server(listener, db_url, embeddings) as (client, streams):
            before = status(control, url.database)
            statements_before = statement_counters(control, url.database)
            started = perf_counter()
            with observe_database(engine) as (statements, pool):
                with patch.object(runbooks, "_build_retriever", return_value=retriever):
                    await load.run(profile, client)
                try:
                    await _drain_streams(streams)
                except TimeoutError as error:
                    load.observations.failed("sse_drain", started, Trace(), error)
            elapsed = perf_counter() - started
            active_count = streams.active_count
            after = status(control, url.database)
            statements_after = statement_counters(control, url.database)
            usage = engine.pool.checkedout()
            idle = engine.pool.checkedin()
            sse_poll = streams.poll_interval
        plans = explain(engine, statements)
        audit = load.audit()
        with engine.connect() as connection:
            published_chunks = connection.exec_driver_sql("""
                SELECT COUNT(*) FROM knowledge_chunks AS c
                JOIN knowledge_documents AS d ON c.version_id = d.published_version_id
            """).scalar_one()
    finally:
        engine.dispose()
    after_dispose = status(control, url.database)

    operations = summarize_observations(load.observations.rows)
    audit.update({
        "sse_active_after_disconnect": active_count,
        "pool_checked_out_after_disconnect": usage,
        "unpooled_connections_after_disconnect": after["application_connections"] - idle - usage,
        "application_connections_after_dispose": after_dispose["application_connections"],
    })
    delta = status_delta(before, after)
    statement_stats = statement_deltas(statements_before, statements_after)
    mysql = {
        "alembic_revision": revision,
        "before": before,
        "after_disconnect": after,
        "after_pool_dispose": after_dispose,
        "delta": delta,
        "application_pool": dict(pool) | {"size": pool_size, "idle_after_disconnect": idle},
        "sse_poll_interval_seconds": sse_poll,
        "statements": statement_stats,
        "statement_statistics_complete": (
            statement_stats["statement_count"] > 0 and delta["Performance_schema_digest_lost"] == 0
        ),
        "explain": plans,
    }
    examples = {}
    for row in load.observations.rows:
        if row.error is None and row.trace.session_id:
            examples.setdefault(row.kind, row.as_json())
    return {
        "level": level,
        "concurrency": asdict(profile),
        "wall_seconds": round(elapsed, 3),
        "operations": operations,
        "retried_claim_errors": {str(code): load.retry_codes[code] for code in (1205, 1213)},
        "invariants": audit,
        "mysql": mysql,
        "sample_ids": examples,
        "passed": _passed(audit, operations, workload, mysql),
    }, corpus | {
        "published_chunks": published_chunks, "embedding": embeddings.model_name,
    }, load.observations.rows


async def _run_phase(base, profiles, dataset, workload, observations, phase):
    from db.config import get_engine
    from evaluation.load_mysql import migrated_schema, mysql_configuration
    from evaluation.runner import _mysql_only_sockets

    checks = []
    storage = corpus = None
    control_engine = get_engine(base, pooled=False)
    loop = asyncio.get_running_loop()
    # One thread per admission/read/worker lane plus one per SSE writer.
    loop.set_default_executor(ThreadPoolExecutor(max_workers=max(
        sum(asdict(profile).values()) for profile in profiles.values()
    )))
    try:
        for level, profile in profiles.items():
            print(f"M4.2 {phase}/{level}", flush=True)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                http_port = listener.getsockname()[1]
                with _mysql_only_sockets(base, loopback_http_port=http_port):
                    with control_engine.connect() as control:
                        configuration = mysql_configuration(control)
                        with migrated_schema(control, base) as url:
                            run, imported, rows = await _run_level(
                                control, url, listener, level, profile, dataset, workload,
                            )
            if corpus is not None and (corpus, storage) != (imported, configuration):
                raise RuntimeError("load profiles used different corpus or MySQL configuration")
            corpus, storage = imported, configuration
            checks.append(run)
            if observations:
                for row in rows:
                    observations.write(json.dumps(
                        row.as_json() | {"phase": phase, "level": level}, allow_nan=False,
                    ) + "\n")
            print(f"M4.2 {phase}/{level} {'passed' if run['passed'] else 'failed'}", flush=True)
    finally:
        control_engine.dispose()
    return checks, corpus, storage


def run_load_suite(database_url, *, profiles=None, workload=None, baseline=None, observations=None):
    """Return a validated offline snapshot. Use a dedicated MySQL control schema."""
    from evaluation.cases import load_dataset
    from evaluation.load_metrics import LoadSummary
    from evaluation.load_sse import SSE_DEADLINE_SECONDS
    from evaluation.load_workloads import (
        LEVELS, WORKER_DEADLINE_SECONDS, WORKER_POLL_SECONDS, Workload, load_limits,
    )
    from evaluation.runner import CORPUS_DIR, isolated_database_url
    from knowledge.evaluator import load_corpus_documents
    from scripts.preflight_evidence_refs import json_sha256

    base = isolated_database_url(database_url)
    profiles = dict(LEVELS if profiles is None else profiles)
    if not profiles:
        raise ValueError("at least one concurrency level is required")
    workload = workload or Workload()
    dataset = load_dataset()
    limits = asdict(workload) | {
        "duplicate_submissions_per_command": 2,
        "reads_during_manual_admission": workload.reads_during_manual_admission,
        "worker_poll_seconds": WORKER_POLL_SECONDS,
        "worker_deadline_seconds": WORKER_DEADLINE_SECONDS,
        "sse_expected_frame_deadline_seconds": SSE_DEADLINE_SECONDS,
        "retrieval_method": "hybrid_rrf",
        "top_k": 5,
        "percentile_method": "nearest_rank",
        "runtime_limits": load_limits(dataset).model_dump(mode="json"),
    }
    provenance = _source_identity()
    if baseline and (
        baseline.workload != limits or baseline.after is not None
        or [(run.level, run.concurrency) for run in baseline.before.runs]
        != [(level, asdict(profile)) for level, profile in profiles.items()]
    ):
        raise ValueError("Before and After require identical workloads and an original baseline")
    runs, corpus, server = asyncio.run(_run_phase(
        base, profiles, dataset, workload, observations, "after" if baseline else "before",
    ))
    data = {
        "case_version": dataset.dataset_version,
        "case_sha256": dataset.frozen_sha256,
        "corpus": corpus | {"sha256": json_sha256(load_corpus_documents(CORPUS_DIR))},
        "mysql": server,
    }
    if baseline and baseline.dataset != data:
        raise ValueError("Before and After require the same data and MySQL configuration")
    current = {**provenance, "runs": runs}
    return LoadSummary.model_validate({
        "schema_version": 1,
        "real_model_requests": 0,
        "git_sha": provenance["git_sha"],
        "dataset": data,
        "workload": limits,
        "known_limitations": LIMITATIONS,
        "before": baseline.before if baseline else current,
        "after": current if baseline else None,
    })


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--level", action="append", choices=("low", "medium", "high"))
    parser.add_argument("--before", type=Path, help="existing Before snapshot for a same-shape After")
    parser.add_argument("--observations", type=Path, help="optional log of individual samples (JSONL)")
    args = parser.parse_args(argv)
    if args.output.exists() or (args.observations and args.observations.exists()):
        parser.error("output files must be new")
    if args.observations and args.observations.resolve() == args.output.resolve():
        parser.error("the summary and observation log must use different files")

    with TemporaryDirectory(prefix="incident-m42-logs-") as directory:
        with patch.dict(os.environ, {
            "INCIDENT_AGENT_LOG_PATH": str(Path(directory) / "agent.log"),
            "PYTHON_DOTENV_DISABLED": "1",
        }):
            from evaluation.load_metrics import LoadSummary
            from evaluation.load_workloads import LEVELS

            baseline = LoadSummary.model_validate_json(args.before.read_bytes()) if args.before else None
            profiles = {key: LEVELS[key] for key in args.level or LEVELS}
            sink = args.observations.open("x", encoding="utf-8") if args.observations else nullcontext()
            try:
                with sink as rows:
                    summary = run_load_suite(
                        os.environ.get("INCIDENT_AGENT_DATABASE_URL", ""),
                        profiles=profiles, baseline=baseline, observations=rows,
                    )
                with args.output.open("x", encoding="utf-8") as output:
                    output.write(summary.model_dump_json(indent=2) + "\n")
            finally:
                logging.shutdown()
    return 0 if all(run.passed for run in (summary.after or summary.before).runs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
