"""MySQL setup and server-side evidence for an isolated load run."""

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
import os
from threading import Lock
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from db.config import DATABASE_URL_ENV, get_engine
from evaluation.cases import ROOT


STATUS_KEYS = (
    "Threads_connected", "Threads_running", "Max_used_connections", "Connections",
    "Innodb_row_lock_waits", "Innodb_row_lock_time", "Innodb_row_lock_time_avg",
    "Innodb_deadlocks", "Innodb_buffer_pool_reads", "Innodb_data_reads", "Slow_queries",
    "Performance_schema_digest_lost",
)
COUNTERS = (
    "Connections", "Innodb_row_lock_waits", "Innodb_row_lock_time", "Innodb_deadlocks",
    "Innodb_buffer_pool_reads", "Innodb_data_reads", "Slow_queries",
    "Performance_schema_digest_lost",
)
CLAIM_DB_ERRORS: ContextVar[list[int] | None] = ContextVar("claim_db_errors", default=None)


def mysql_configuration(control) -> dict:
    configuration = control.exec_driver_sql(
        "SELECT VERSION(), @@ngram_token_size, @@performance_schema, "
        "@@performance_schema_digests_size, @@slow_query_log, @@long_query_time"
    ).one()
    version, ngram, performance_schema, digest_size, slow_log, slow_threshold = configuration
    if version != "8.4.13" or not performance_schema:
        raise RuntimeError("shared load requires MySQL 8.4.13 with Performance Schema")
    return {
        "version": version,
        "ngram_token_size": ngram,
        "performance_schema": bool(performance_schema),
        "performance_schema_digests_size": digest_size,
        "slow_query_log": bool(slow_log),
        "slow_query_threshold_ms": float(slow_threshold) * 1000,
    }


@contextmanager
def migrated_schema(control, base):
    """Create and remove only the schema allocated by this invocation."""
    prefix = "ia_test" if base.database.startswith("ia_test_") else "ia_eval"
    schema = f"{prefix}_m42_{uuid4().hex[:16]}"
    url = base.set(database=schema)
    control.exec_driver_sql(
        f"CREATE DATABASE `{schema}` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin"
    )
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    try:
        with patch.dict(os.environ, {
            DATABASE_URL_ENV: url.render_as_string(hide_password=False),
            "PYTHON_DOTENV_DISABLED": "1",
        }):
            command.upgrade(config, "head")
        yield url
    finally:
        control.exec_driver_sql(f"DROP DATABASE `{schema}`")


def status(control, schema: str) -> dict:
    values = dict(control.exec_driver_sql(
        "SHOW GLOBAL STATUS WHERE Variable_name IN %(names)s", {"names": STATUS_KEYS},
    ).tuples().all())
    result = {name: int(value) for name, value in values.items()}
    if "Innodb_deadlocks" not in result:
        result["Innodb_deadlocks"] = control.exec_driver_sql(
            "SELECT COUNT FROM information_schema.INNODB_METRICS WHERE NAME='lock_deadlocks'"
        ).scalar_one()
    result["application_connections"] = control.execute(text(
        "SELECT COUNT(*) FROM performance_schema.threads WHERE PROCESSLIST_DB=:schema"
    ), {"schema": schema}).scalar_one()
    return result


def status_delta(before, after) -> dict:
    result = {key: after[key] - before[key] for key in COUNTERS}
    waits = result["Innodb_row_lock_waits"]
    result["row_lock_wait_delta_avg_ms"] = (
        round(result["Innodb_row_lock_time"] / waits, 3) if waits else None
    )
    return result


def statement_family(statement: str) -> str | None:
    query = " ".join(statement.casefold().replace("`", "").split())
    if query.startswith("select"):
        if "from knowledge_chunks" in query:
            if "match(" in query or "match (" in query:
                return "lexical_with_exact" if " like " in query else "lexical_fulltext"
            if "embedding_vector" in query:
                return "vector_pool"
            if "chunk_id in" in query:
                return "top_k_payload"
        if "from investigation_events" in query and "sequence >" in query:
            return "event_cursor_seen" if "not in" in query else "event_cursor"
        if "from investigation_sessions" in query:
            if "skip locked" in query:
                return "claim_queue"
            if "session_id =" in query:
                return "session_by_id"
        if "from runtime_coordination" in query and "for update" in query:
            return "claim_coordination"
    return None


PLAN_FAMILIES = {
    "lexical_fulltext", "lexical_with_exact", "vector_pool", "top_k_payload",
    "event_cursor", "event_cursor_seen", "claim_queue", "claim_coordination",
}


@contextmanager
def observe_database(engine):
    """Capture representative application SQL in memory and monitor shared pool use."""
    plans = {}
    pool_counts = Counter(checked_out=0, max_checked_out=0, checkouts=0)
    lock = Lock()

    def before_execute(conn, cursor, statement, parameters, context, executemany):
        if len(plans) == len(PLAN_FAMILIES) or conn.engine.url != engine.url:
            return
        family = statement_family(statement)
        if family in PLAN_FAMILIES and family not in plans:
            with lock:
                plans.setdefault(family, (statement, parameters))

    def handle_error(context):
        errors = CLAIM_DB_ERRORS.get()
        args = context.original_exception.args
        if errors is not None and args and args[0] in {1205, 1213}:
            errors.append(args[0])

    def checkout(*_):
        with lock:
            pool_counts["checkouts"] += 1
            pool_counts["checked_out"] += 1
            pool_counts["max_checked_out"] = max(
                pool_counts["checked_out"], pool_counts["max_checked_out"],
            )

    def checkin(*_):
        with lock:
            pool_counts["checked_out"] -= 1

    listeners = (
        (Engine, "before_cursor_execute", before_execute),
        (engine, "handle_error", handle_error),
        (engine, "checkout", checkout),
        (engine, "checkin", checkin),
    )
    for target, name, listener in listeners:
        event.listen(target, name, listener)
    try:
        yield plans, pool_counts
    finally:
        for target, name, listener in listeners:
            event.remove(target, name, listener)


def explain(engine, statements: dict) -> dict:
    fields = ("table", "type", "possible_keys", "key", "rows", "filtered", "Extra")
    with engine.connect() as connection:
        return {
            name: [
                {key: float(row[key]) if key == "filtered" and row[key] is not None else row[key]
                 for key in fields}
                for row in connection.exec_driver_sql("EXPLAIN " + sql, params).mappings()
            ]
            for name, (sql, params) in sorted(statements.items())
        }


def statement_counters(control, schema: str) -> dict:
    rows = control.execute(text("""
        SELECT DIGEST, DIGEST_TEXT, COUNT_STAR, SUM_TIMER_WAIT, SUM_LOCK_TIME, SUM_ROWS_EXAMINED
        FROM performance_schema.events_statements_summary_by_digest
        WHERE SCHEMA_NAME=:schema AND DIGEST IS NOT NULL
    """), {"schema": schema})
    return {row[0]: (statement_family(row[1]), *row[2:]) for row in rows}


def statement_deltas(before: dict, after: dict) -> dict:
    entries = []
    for digest, (family, count, elapsed, locked, examined) in after.items():
        _, old_count, old_elapsed, old_locked, old_examined = before.get(
            digest, (None, 0, 0, 0, 0),
        )
        n = count - old_count
        if n > 0:
            total_ms = (elapsed - old_elapsed) / 1e9
            entries.append({
                "family": family,
                "digest_prefix": digest[:12],
                "count": n,
                "total_ms": round(total_ms, 3),
                "mean_ms": round(total_ms / n, 3),
                "statement_lock_ms": round((locked - old_locked) / 1e9, 3),
                "rows_examined": examined - old_examined,
            })
    return {
        "statement_count": sum(row["count"] for row in entries),
        "top_by_total_time": sorted(entries, key=lambda row: -row["total_ms"])[:10],
        "core_statements": [row for row in entries if row["family"] is not None],
    }
