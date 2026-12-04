"""Observations and versioned summary for the shared database load suite."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from threading import Lock
from time import perf_counter
from typing import Literal

import httpx2
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.exc import TimeoutError as PoolTimeout

from evaluation.scoring import percentile
from knowledge.retriever import RetrievalMeasurement


@dataclass(frozen=True, slots=True)
class Trace:
    incident_id: str | None = None
    session_id: str | None = None
    tool_call_id: str | None = None
    observation_id: str | None = None
    command_id: str | None = None
    event_id: str | None = None


@dataclass(frozen=True, slots=True)
class Observation:
    kind: str
    offset_ms: float
    elapsed_ms: float
    trace: Trace
    error: str | None
    timeout: bool
    retrieval: RetrievalMeasurement | None = None

    def as_json(self) -> dict:
        value = asdict(self)
        return value | value.pop("trace")


class Observations:
    def __init__(self):
        self.origin = perf_counter()
        self.rows: list[Observation] = []
        self._lock = Lock()

    def add(
        self,
        kind: str,
        started: float,
        trace: Trace,
        *,
        elapsed_ms: float | None = None,
        error: str | None = None,
        timeout: bool = False,
        retrieval: RetrievalMeasurement | None = None,
    ) -> None:
        row = Observation(
            kind=kind,
            offset_ms=round((started - self.origin) * 1000, 3),
            elapsed_ms=round(
                (perf_counter() - started) * 1000 if elapsed_ms is None else elapsed_ms, 3,
            ),
            trace=trace,
            error=error,
            timeout=timeout,
            retrieval=retrieval,
        )
        with self._lock:
            self.rows.append(row)

    def failed(self, kind: str, started: float, trace: Trace, error: Exception):
        # Retain a bounded error category without SQL, credentials or operator text.
        code = getattr(getattr(error, "orig", None), "args", ())
        self.add(
            kind, started, trace,
            error=f"mysql_{code[0]}" if code and isinstance(code[0], int) else type(error).__name__,
            timeout=isinstance(error, (TimeoutError, PoolTimeout, httpx2.TimeoutException))
            or bool(code and code[0] == 1205),
        )


class SummaryRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Distribution(SummaryRecord):
    n: int = Field(ge=0)
    min: float | None
    p50: float | None
    p95: float | None
    p99: float | None
    max: float | None


def distribution(values) -> dict:
    values = list(values)
    return {
        "n": len(values),
        "min": min(values, default=None),
        "p50": percentile(values, 0.50) if values else None,
        "p95": percentile(values, 0.95) if values else None,
        "p99": percentile(values, 0.99) if values else None,
        "max": max(values, default=None),
    }


class OperationSummary(SummaryRecord):
    samples: int
    failures: int
    timeouts: int
    error_rate: float
    error_categories: dict[str, int]
    latency_ms: Distribution
    retrieval: dict[str, Distribution] | None


def summarize_observations(rows: list[Observation]) -> dict:
    groups = defaultdict(list)
    for row in rows:
        groups[row.kind].append(row)
    result = {}
    for kind, group in sorted(groups.items()):
        errors = Counter(row.error for row in group if row.error is not None)
        successful = [row for row in group if row.error is None]
        retrieval = [row.retrieval for row in successful if row.retrieval is not None]
        result[kind] = {
            "samples": len(group),
            "failures": sum(errors.values()),
            "timeouts": sum(row.timeout for row in group),
            "error_rate": round(sum(errors.values()) / len(group), 6),
            "error_categories": dict(errors),
            "latency_ms": distribution(row.elapsed_ms for row in successful),
            "retrieval": {
                key: distribution(round(getattr(stat, key), 3) for stat in retrieval)
                for key in (
                    "vector_pool_count", "vector_candidate_count", "lexical_candidate_count",
                    "embedding_ms", "sql_read_ms", "similarity_ms", "total_ms",
                )
            } if retrieval else None,
        }
    return result


class RunSummary(SummaryRecord):
    level: str
    concurrency: dict[str, int]
    wall_seconds: float
    operations: dict[str, OperationSummary]
    retried_claim_errors: dict[str, int]
    invariants: dict[str, int]
    mysql: dict
    sample_ids: dict[str, dict | None]
    passed: bool


class LoadPhase(SummaryRecord):
    git_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    git_worktree_dirty: bool
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    runs: list[RunSummary] = Field(min_length=1)


class LoadSummary(SummaryRecord):
    schema_version: Literal[1]
    real_model_requests: Literal[0]
    git_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    dataset: dict
    workload: dict
    known_limitations: list[str]
    before: LoadPhase
    after: LoadPhase | None

    @model_validator(mode="after")
    def validate_phases(self):
        if self.git_sha != (self.after or self.before).git_sha:
            raise ValueError("git_sha must describe the latest load phase")
        if self.after and [
            (run.level, run.concurrency) for run in self.before.runs
        ] != [(run.level, run.concurrency) for run in self.after.runs]:
            raise ValueError("Before and After require the same load profiles")
        return self
