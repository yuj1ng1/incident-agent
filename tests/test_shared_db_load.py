"""M4.2 regression against the offline metrics and disposable MySQL runtime."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
from threading import Barrier, Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, event, select, text
from sqlalchemy.exc import OperationalError

from db import tables
from db.config import get_engine
from evaluation.load_metrics import LoadSummary
from evaluation.load_mysql import migrated_schema, mysql_configuration, status
from evaluation.load_test import run_load_suite
from evaluation.load_workloads import Concurrency, Workload
from evaluation.runner import _mysql_only_sockets, isolated_database_url
from incident_store import IncidentStore
from investigation.manager import InvestigationManager
from investigation.store import RuntimeStore
from knowledge import retriever as retrieval
from knowledge.embeddings import encode_float32
from knowledge.models import EmbeddingError
from knowledge.store import KnowledgeStore
from mysql_support import empty_database_url
from runtime_support import create_session


@pytest.mark.parametrize("fallback", [False, True])
def test_retrieval_measurements_preserve_search_result(monkeypatch, fallback):
    now = 0.0

    def advance(seconds, value):
        nonlocal now
        now += seconds
        return value

    monkeypatch.setattr(retrieval, "time", SimpleNamespace(perf_counter=lambda: now))
    row = {
        "document_id": "runbook-database", "version_id": "version-1",
        "chunk_id": "chunk-1", "service": "order-service", "title": "Database timeout",
        "source": "offline.md", "heading_path": "Timeout", "start_line": 1, "end_line": 4,
        "chunk_text": "database timeout", "ft_score": 2.0,
    }
    vectors = [
        {"chunk_id": f"chunk-{index}", "embedding_vector": encode_float32(vector, expected_dim=2)}
        for index, vector in enumerate(([1, 0], [0.9, 0.1], [0, 1]), 1)
    ]
    store = SimpleNamespace(
        search_published_fulltext=lambda **_: advance(0.003, [row]),
        list_published_chunk_vectors=lambda **_: advance(0.005, vectors),
        fetch_published_chunks_by_ids=lambda **_: advance(0.007, {
            "chunk-2": row | {"chunk_id": "chunk-2"},
        }),
    )

    def embed_query(_):
        vector = advance(0.002, [1, 0])
        if fallback:
            raise EmbeddingError("offline_fixture_failed")
        return vector

    provider = SimpleNamespace(model_name="fixture", dimension=2, embed_query=embed_query)
    decode = retrieval.decode_float32
    monkeypatch.setattr(retrieval, "decode_float32", lambda *a, **kw: advance(0.001, decode(*a, **kw)))
    fuse = retrieval.reciprocal_rank_fusion
    monkeypatch.setattr(retrieval, "reciprocal_rank_fusion", lambda *a, **kw: advance(0.004, fuse(*a, **kw)))
    retriever = retrieval.KnowledgeRetriever(
        store, embedding_provider=provider, allow_lexical_fallback=True,
    )
    args = {"service": "order-service", "query": "database timeout", "top_k": 2, "method": "hybrid_rrf"}
    unmeasured = retriever.search(**args).model_dump(exclude={"elapsed_ms"})
    with retrieval.capture_retrieval_measurements() as measured:
        result = retriever.search(**args)
    assert result.model_dump(exclude={"elapsed_ms"}) == unmeasured
    sample, = measured
    assert sample.embedding_ms == pytest.approx(2)
    assert sample.lexical_candidate_count == 1
    assert sample.vector_pool_count == (0 if fallback else 3)
    assert sample.vector_candidate_count == (0 if fallback else 2)
    # Even lexical fallback runs RRF and an empty Top-K callback in this store double.
    assert sample.sql_read_ms == pytest.approx(10 if fallback else 15)
    assert sample.similarity_ms == pytest.approx(4 if fallback else 7)
    assert sample.total_ms == pytest.approx(16 if fallback else 24)
    assert "sql_read_ms" not in result.model_dump()


def test_mixed_shared_mysql_load_and_trace(tmp_path):
    url = empty_database_url(tmp_path)
    raw = io.StringIO()
    compact = Workload(read_queries=12, seed_worker_sessions=1, manual_starts=2, human_sessions=3)
    summary = run_load_suite(
        url, profiles={"compact": Concurrency(2, 2, 4, 3)}, workload=compact, observations=raw,
    )
    checked = LoadSummary.model_validate_json(summary.model_dump_json())
    run, = checked.before.runs
    assert checked.real_model_requests == 0
    assert checked.dataset["corpus"]["documents"] == 16
    assert checked.dataset["corpus"]["published_chunks"] > 0
    assert run.passed, (
        run.invariants,
        {
            key: stats.error_categories
            for key, stats in run.operations.items()
            if stats.failures
        },
        {
            "statement_statistics_complete": run.mysql["statement_statistics_complete"],
            "digest_lost_delta": run.mysql["delta"]["Performance_schema_digest_lost"],
            "statement_count": run.mysql["statements"]["statement_count"],
        },
        list(run.mysql["explain"]),
    )
    assert run.invariants["sse_reconnects"] == compact.human_sessions
    assert run.mysql["statement_statistics_complete"]
    assert run.mysql["delta"]["Performance_schema_digest_lost"] == 0
    for invariant in (
        "double_claims", "double_active_incidents", "illegal_transitions", "fence_mismatches",
        "sse_lost", "sse_duplicates", "sse_active_after_disconnect", "command_mismatches",
        "pool_checked_out_after_disconnect", "unpooled_connections_after_disconnect",
        "application_connections_after_dispose",
        "correlation_mismatches",
    ):
        assert run.invariants[invariant] == 0
    samples = [json.loads(line) for line in raw.getvalue().splitlines()]
    lookup = [row for row in samples if row["kind"] == "retrieval_tool"]
    assert len(lookup) == 3
    assert len({(row["incident_id"], row["session_id"], row["tool_call_id"], row["observation_id"])
                for row in lookup}) == len(lookup)
    for row in samples:
        assert {"incident_id", "session_id", "tool_call_id", "observation_id", "command_id"} <= row.keys()
        if row["kind"] != "claim_idle":
            assert row["incident_id"] and row["session_id"]
        if row in lookup:
            assert row["tool_call_id"] and row["observation_id"]
    for kind in ("enqueue_manual", "answer", "message"):
        commands = [row for row in samples if row["kind"] == kind]
        assert len(commands) == 2 * len({row["command_id"] for row in commands})
        for row in commands:
            assert sum(
                other["command_id"] == row["command_id"] and other["session_id"] == row["session_id"]
                for other in commands
            ) == 2


@pytest.fixture
def migrated_mysql(tmp_path):
    base = isolated_database_url(empty_database_url(tmp_path))
    control_engine = get_engine(base, pooled=False)
    try:
        with _mysql_only_sockets(base), control_engine.connect() as control:
            mysql_configuration(control)
            with migrated_schema(control, base) as url:
                try:
                    yield control, url
                finally:
                    get_engine(url.render_as_string(hide_password=False)).dispose()
    finally:
        control_engine.dispose()


def test_shared_pool_read_snapshots_keep_repeatable_read_and_restore_writer(migrated_mysql):
    _, url = migrated_mysql
    db_url = url.render_as_string(hide_password=False)
    runtime = RuntimeStore(db_url)
    knowledge = KnowledgeStore(db_url, read_only=True)
    incidents = IncidentStore(db_url, read_only=True)
    with runtime.transaction() as writer:
        runtime.metadata(writer, "m42-snapshot", 0, write=True)
    with (
        runtime.read() as snapshot,
        knowledge.read() as knowledge_snapshot,
        incidents.read() as incident_snapshot,
    ):
        connections = (snapshot, knowledge_snapshot, incident_snapshot)
        assert [runtime.metadata(connection, "m42-snapshot") for connection in connections] == [0, 0, 0]
        with runtime.transaction() as writer:
            runtime.metadata(writer, "m42-snapshot", 1, write=True)
        assert [runtime.metadata(connection, "m42-snapshot") for connection in connections] == [0, 0, 0]
        for connection in connections:
            with pytest.raises(OperationalError) as error:
                runtime.metadata(connection, "m42-snapshot", 2, write=True)
            assert error.value.orig.args[0] == 1792
    with runtime.read():
        pass
    with runtime.transaction() as writer:
        assert tuple(writer.exec_driver_sql(
            "SELECT @@transaction_isolation, @@transaction_read_only"
        ).one()) == ("READ-COMMITTED", 0)
        assert runtime.metadata(writer, "m42-snapshot") == 1
        runtime.metadata(writer, "m42-snapshot", 3, write=True)


def test_projection_acknowledgement_locks_session_before_checkpoint(migrated_mysql, monkeypatch):
    _, url = migrated_mysql
    db_url = url.render_as_string(hide_password=False)
    store = RuntimeStore(db_url)
    manager = InvestigationManager(store, IncidentStore(db_url))
    session = create_session(manager)
    reached, release = Event(), Event()
    checkpoint = store.checkpoint
    checkouts = []

    def observe_projection(conn, cursor, statement, parameters, context, executemany):
        if "FROM incidents" in statement and "FOR UPDATE" in statement:
            checkouts.append(store.engine.pool.checkedout())

    def pause_ack(*args, acknowledge=False, **kwargs):
        if acknowledge:
            reached.set()
            assert release.wait(5)
        return checkpoint(*args, acknowledge=acknowledge, **kwargs)

    monkeypatch.setattr(store, "checkpoint", pause_ack)
    event.listen(store.engine, "before_cursor_execute", observe_projection)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            projection = executor.submit(manager.sync_incident, session.session_id)
            try:
                assert reached.wait(5)
                with store.transaction() as competitor:
                    with pytest.raises(OperationalError) as error:
                        competitor.execute(select(tables.investigation_sessions.c.session_id).where(
                            tables.investigation_sessions.c.session_id == session.session_id,
                        ).with_for_update(nowait=True))
                    assert error.value.orig.args[0] == 3572
            finally:
                release.set()
            projection.result(timeout=8)
    finally:
        event.remove(store.engine, "before_cursor_execute", observe_projection)
    assert checkouts == [1]
    assert store.load_checkpoint(store.get(session.session_id))["projected"] is True


def test_concurrent_claim_repairs_missing_coordination_row_once(migrated_mysql):
    _, url = migrated_mysql
    db_url = url.render_as_string(hide_password=False)
    store = RuntimeStore(db_url)
    manager = InvestigationManager(store, IncidentStore(db_url))
    queued = create_session(manager)
    coordination = tables.runtime_coordination
    with store.transaction() as connection:
        connection.execute(delete(coordination).where(coordination.c.name == "worker_claim"))
    start = Barrier(4)

    def claim(index):
        start.wait(5)
        return store.claim(f"repair-worker-{index}", manager.limits)

    with ThreadPoolExecutor(max_workers=4) as threads:
        claimed = [row for row in threads.map(claim, range(4)) if row is not None]
    assert [row.session_id for row in claimed] == [queued.session_id]
    assert claimed[0].fencing_token == 1
    with store.read() as connection:
        assert connection.execute(select(coordination.c.name)).scalars().all() == ["worker_claim"]


def _wait_for_mysql_row_lock(control, blocker):
    deadline = monotonic() + 4
    while not control.execute(text("""
        SELECT COUNT(*) FROM performance_schema.data_lock_waits w
        JOIN performance_schema.threads t ON w.BLOCKING_THREAD_ID=t.THREAD_ID
        WHERE t.PROCESSLIST_ID=:blocker
    """), {"blocker": blocker}).scalar_one():
        assert monotonic() < deadline, "Worker never reached the held Session row"
        sleep(0.02)


def test_claim_rechecks_lease_renewed_during_expiry_read(migrated_mysql):
    control, url = migrated_mysql
    db_url = url.render_as_string(hide_password=False)
    now = datetime.now(timezone.utc)
    store = RuntimeStore(db_url, clock=lambda: now)
    manager = InvestigationManager(store, IncidentStore(db_url))
    running = create_session(manager)
    assert store.claim("running-owner", manager.limits).session_id == running.session_id
    queued = create_session(manager, suffix="lease-renewal")
    with ThreadPoolExecutor(max_workers=1) as threads:
        with store.transaction() as writer:
            current = store.guard(writer, running.session_id, "running-owner", 1)
            now += timedelta(seconds=manager.limits.lease_seconds + 1)
            current.lease_until = now + timedelta(seconds=manager.limits.lease_seconds)
            store.save(current, writer)
            contender = threads.submit(store.claim, "contender", manager.limits)
            blocker = writer.exec_driver_sql("SELECT CONNECTION_ID()").scalar_one()
            _wait_for_mysql_row_lock(control, blocker)
        assert contender.result(timeout=8) is None
    assert store.get(queued.session_id).status.value == "QUEUED"
    assert store.get(running.session_id).fencing_token == 1


@pytest.mark.parametrize("lock_error", [1205, 1213], ids=["lock-wait", "deadlock"])
def test_mysql_claim_retries_real_innodb_error(migrated_mysql, lock_error):
    control, url = migrated_mysql
    _claim_under_contention(control, url, lock_error)


def _claim_under_contention(control, url, lock_error):
    db_url = url.render_as_string(hide_password=False)
    current = datetime.now(timezone.utc)

    def clock():
        return current

    store = RuntimeStore(db_url, clock=clock)
    candidate = RuntimeStore(db_url, clock=clock, pooled=False)
    manager = InvestigationManager(store, IncidentStore(db_url))
    running = create_session(manager)
    assert store.claim("original-owner", manager.limits).session_id == running.session_id
    queued = create_session(manager, suffix="retry")
    current += timedelta(seconds=manager.limits.lease_seconds + 1)

    seen = []
    found = Event()
    released = Event()
    worker_row = select(tables.runtime_coordination.c.name).where(
        tables.runtime_coordination.c.name == "worker_claim",
    ).with_for_update()

    def set_wait(dbapi_connection, _):
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f"SET SESSION innodb_lock_wait_timeout={1 if lock_error == 1205 else 5}")

    def reject(context):
        code = context.original_exception.args[0]
        if code in (1205, 1213):
            seen.append(code)
            found.set()
            released.wait(5)

    event.listen(candidate.engine, "connect", set_wait)
    event.listen(candidate.engine, "handle_error", reject)
    before = status(control, url.database)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                with store.engine.connect() as holder, holder.begin() as transaction:
                    if lock_error == 1205:
                        holder.execute(worker_row)
                    else:
                        # The larger transaction wins the deadlock. All of its writes roll back.
                        store.get(running.session_id, holder, for_update=True)
                        holder.execute(tables.runtime_coordination.insert(), [
                            {"name": f"m42-lock-fixture-{i}"} for i in range(32)
                        ])
                    future = executor.submit(candidate.claim, "retry-owner", manager.limits)
                    if lock_error == 1213:
                        blocker = holder.exec_driver_sql("SELECT CONNECTION_ID()").scalar_one()
                        _wait_for_mysql_row_lock(control, blocker)
                        holder.execute(worker_row)
                    assert found.wait(5), "MySQL did not return the expected contention error"
                    transaction.rollback()
            finally:
                released.set()
            assert future.result(timeout=8).session_id == queued.session_id
        assert seen == [lock_error]
        assert [row["data"]["fence"] for row in store.events(queued.session_id)
                if row["event_type"] == "worker_claimed"] == [1]
        after = status(control, url.database)
        assert after["Innodb_row_lock_waits"] > before["Innodb_row_lock_waits"]
        if lock_error == 1213:
            assert after["Innodb_deadlocks"] == before["Innodb_deadlocks"] + 1
    finally:
        candidate.engine.dispose()
        store.engine.dispose()
