"""Deterministic fixtures and concurrent clients for the shared MySQL suite."""

import asyncio
from collections import Counter
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from itertools import cycle
import json
import random
from threading import Barrier
from time import perf_counter

from sqlalchemy import select

from agent.agent import Agent
from db import tables
from evaluation.load_metrics import Observations, Trace
from evaluation.load_mysql import CLAIM_DB_ERRORS
from evaluation.load_sse import SSE_DEADLINE_SECONDS, StreamClient, StreamRun
from incident_factory import create_incident_from_alert
from incident_store import IncidentStore
from investigation.manager import InvestigationManager
from investigation.models import HumanCommand, InvestigationSession, SessionStatus as S
from investigation.state import LostClaim, RuntimeErrorBase, TRANSITIONS
from investigation.store import RuntimeStore
from investigation.worker import Worker
from knowledge.retriever import capture_retrieval_measurements
from scripts.p61_readonly_integration import _call, _response


ACTOR = "m42-load-operator"
WORKER_POLL_SECONDS = 0.05
WORKER_DEADLINE_SECONDS = 90


@dataclass(frozen=True, slots=True)
class Concurrency:
    retrieval_threads: int
    worker_threads: int
    command_threads: int
    sse_clients: int

    def __post_init__(self):
        if min(asdict(self).values()) < 1 or self.command_threads % 2:
            raise ValueError("positive concurrency and whole command pairs required")


LEVELS = {
    "low": Concurrency(2, 2, 4, 2),
    "medium": Concurrency(6, 4, 8, 6),
    "high": Concurrency(12, 8, 16, 12),
}


@dataclass(frozen=True, slots=True)
class Workload:
    read_queries: int = 192
    seed_worker_sessions: int = 4
    manual_starts: int = 8
    human_sessions: int = 12
    seed: int = 42042

    def __post_init__(self):
        if min(self.read_queries, self.seed_worker_sessions, self.manual_starts, self.human_sessions) < 1:
            raise ValueError("every workload requires a positive sample count")

    @property
    def reads_during_manual_admission(self) -> int:
        return max(1, self.read_queries // 4)


def load_limits(dataset):
    # M4.1 disables human requests. M4.2 needs one durable request per human fixture.
    return dataset.runtime_limits.model_copy(update={"max_human_requests": 1})


@dataclass(slots=True)
class WorkerTick:
    session: InvestigationSession | None = None
    tool_started: float | None = None
    claim_errors: list[int] = field(default_factory=list)
    stage_times: list[tuple[str, float, float]] = field(default_factory=list)


_tick: ContextVar[WorkerTick | None] = ContextVar("shared_db_worker_tick", default=None)


class MeasuredRuntimeStore(RuntimeStore):
    """Time the Worker persistence calls without changing their transactions."""

    def claim(self, owner, limits):
        tick = _tick.get()
        if tick is None:
            return super().claim(owner, limits)
        started = perf_counter()
        token = CLAIM_DB_ERRORS.set(tick.claim_errors)
        try:
            tick.session = super().claim(owner, limits)
            return tick.session
        finally:
            CLAIM_DB_ERRORS.reset(token)
            tick.stage_times.append(("claim", started, (perf_counter() - started) * 1000))

    def checkpoint(self, session, payload, db, keep=4, *, acknowledge=False):
        started = perf_counter()
        super().checkpoint(session, payload, db, keep, acknowledge=acknowledge)
        self._capture_stage("checkpoint", session, started)

    def save(self, session, db):
        started = perf_counter()
        super().save(session, db)
        self._capture_stage("save", session, started)

    @staticmethod
    def _capture_stage(kind, session, started):
        tick = _tick.get()
        if tick and tick.session and tick.session.session_id == session.session_id:
            tick.stage_times.append((kind, started, (perf_counter() - started) * 1000))


class ReplayResponses:
    """Two local Responses-shaped turns per Session, with one real Runbook tool."""

    def __init__(self, by_incident):
        self.by_incident = by_incident
        self.responses = self

    def with_options(self, **_):
        return self

    def create(self, *, input, tools, **_):
        session = _tick.get().session
        case = self.by_incident[session.incident_id]
        call_id = "m42-" + session.session_id
        # Use the same rebuilt context as the M4.1 replay for unverified providers.
        context = json.loads(input[-1]["content"].rsplit("\n", 1)[-1])
        if any(
            item["call_id"] == call_id and item["observation_id"]
            for item in context["recent_function_call_results"]
        ):
            return _response(answer="已完成离线手册检索，故障结论留待核实。")
        if "search_runbooks" not in {item["name"] for item in tools}:
            raise RuntimeError("offline Runbook tool was not advertised")
        return _response([_call("search_runbooks", {
            "service": case.alert.service,
            "query": case.runbook_query,
            "limit": 5,
        }, call_id)])


@dataclass(frozen=True, slots=True)
class CommandJob:
    kind: str
    trace: Trace
    request_id: str | None = None


class MixedWorkload:
    def __init__(self, db_url, retriever, dataset, workload: Workload):
        self.store = MeasuredRuntimeStore(db_url)
        self.manager = InvestigationManager(
            self.store, IncidentStore(db_url), limits=load_limits(dataset),
        )
        self.retriever = retriever
        self.workload = workload
        self.observations = Observations()
        self.retry_codes = Counter({1205: 0, 1213: 0})
        self.worker_cases = {}
        self.completed = set()
        self.streams: list[StreamRun] = []
        self.jobs: list[CommandJob] = []
        self.stale_fence_rejected = 0
        self.command_receipt_mismatches = 0

        rng = random.Random(workload.seed)
        cases = rng.sample(list(dataset.cases), len(dataset.cases))
        sequence = cycle(cases)
        read_targets = []
        for index in range(workload.human_sessions):
            case = next(sequence)
            incident = self._incident(case, f"human-{index}")
            session = self.manager.enqueue(incident)
            claim = self.store.claim("m42-fixture", self.manager.limits)
            if claim.session_id != session.session_id:
                raise RuntimeError("load fixture claimed an unexpected session")
            if index == 0:
                with self.store.transaction() as connection:
                    self.store.guard(connection, claim.session_id, "m42-fixture", claim.fencing_token)
                    try:
                        self.store.guard(
                            connection, claim.session_id, "m42-fixture", claim.fencing_token - 1,
                        )
                    except LostClaim:
                        self.stale_fence_rejected += 1
            request = self.manager.request_human(
                claim.session_id, ("m42-fixture", claim.fencing_token),
                "离线负载夹具请求补充一条线索", self.store.load_checkpoint(claim),
            )
            self.manager.submit(HumanCommand(
                command_id=f"m42-setup-pause-{index}", session_id=claim.session_id,
                actor=ACTOR, command_type="pause",
            ))
            trace = Trace(incident_id=incident.incident_id, session_id=claim.session_id)
            self.jobs.extend([
                CommandJob("answer", replace(trace, command_id=f"m42-answer-{index}"), request.request_id),
                CommandJob("message", replace(trace, command_id=f"m42-message-{index}")),
            ])
            read_targets.append((case, trace))
        self.manager.recover()
        for _, trace in read_targets:
            initial = self.store.events(trace.session_id, limit=1)[0]["sequence"]
            self.streams.append(StreamRun(trace, initial))

        worker_sequence = cycle(case for case in cases if case.expected_runbook_hits)
        for index in range(workload.seed_worker_sessions + workload.manual_starts):
            case = next(worker_sequence)
            incident = self._incident(case, f"worker-{index}")
            self.worker_cases[incident.incident_id] = case
            if index < workload.seed_worker_sessions:
                self.manager.enqueue(incident)
            else:
                trace = Trace(incident_id=incident.incident_id, command_id=f"m42-start-{index}")
                self.jobs.append(CommandJob("enqueue_manual", trace))
        rng.shuffle(self.jobs)
        self.lookup_jobs = rng.choices(read_targets, k=workload.read_queries)

    def _incident(self, case, label):
        fingerprint = f"m42:{label}:{case.case_id}"
        incident = create_incident_from_alert(case.alert, fingerprint)
        self.manager.incident_store.save_incident(fingerprint, incident)
        return incident

    @staticmethod
    def _tool_boundary(phase, _session_id):
        if phase == "tool_before_io":
            _tick.get().tool_started = perf_counter()

    def _run_worker_tick(self, worker):
        started = perf_counter()
        tick = WorkerTick()
        token = _tick.set(tick)
        error = None
        record = None
        session = None
        try:
            with capture_retrieval_measurements() as measurements:
                session = worker.run_once()
            if session:
                checkpoint = self.store.load_checkpoint(session)
                records = [row for row in checkpoint["records"] if row["name"] == "search_runbooks"]
                record, = records
                measurement, = measurements
        except Exception as failure:
            error = failure
        finally:
            _tick.reset(token)

        claimed = tick.session
        trace = Trace(
            incident_id=claimed.incident_id if claimed else None,
            session_id=claimed.session_id if claimed else None,
            tool_call_id=record["call_id"] if record else None,
            observation_id=record["observation_id"] if record else None,
        )
        # Operational errors escaping claim are failures, not completed retries.
        claim_failed = error is not None and tick.stage_times and claimed is None
        for kind, stage_start, elapsed in tick.stage_times:
            if kind == "claim" and claimed is None:
                kind = "claim_idle"
            if kind == "claim_idle" and claim_failed:
                self.observations.failed("claim", stage_start, trace, error)
            else:
                self.observations.add(kind, stage_start, trace, elapsed_ms=elapsed)
        retries = tick.claim_errors[:-1] if claim_failed else tick.claim_errors
        if error:
            self.observations.failed("worker_tick", started, trace, error)
        elif session is not None:
            self.observations.add(
                "worker_tick", started, trace,
                error=None if session.status == S.COMPLETED else "worker_not_completed",
            )
            self.observations.add(
                "retrieval_tool", tick.tool_started, trace, elapsed_ms=measurement.total_ms,
                retrieval=measurement,
                error=None if record["result"]["status"] == "ok" else "tool_retrieval_failed",
                timeout="timeout" in (record["result"].get("reason") or "").lower(),
            )
        return session, retries

    async def _worker(self, deadline):
        agent = Agent(
            ReplayResponses(self.worker_cases), "离线共享数据库负载回放。",
            allowed_tools={"search_runbooks"}, model_name="m42-offline-fixture",
            input_token_counter=lambda _: 0,
        )
        worker = Worker(self.manager, agent, boundary_hook=self._tool_boundary)
        while len(self.completed) < len(self.worker_cases) and perf_counter() < deadline:
            session, retries = await asyncio.to_thread(self._run_worker_tick, worker)
            self.retry_codes.update(retries)
            if session:
                self.completed.add(session.session_id)
            else:
                await asyncio.sleep(WORKER_POLL_SECONDS)

    def _lookup(self, job):
        case, trace = job
        started = perf_counter()
        try:
            with capture_retrieval_measurements() as measurements:
                result = self.retriever.search(
                    service=case.alert.service, query=case.runbook_query, top_k=5, method="hybrid_rrf",
                )
            measurement, = measurements
            expected_status = "ok" if case.expected_runbook_hits else "no_match"
            self.observations.add(
                "retrieval_read", started, trace, elapsed_ms=measurement.total_ms,
                retrieval=measurement,
                error=None if result.status == expected_status else "unexpected_retrieval_status",
                timeout="timeout" in (result.reason or "").lower(),
            )
        except Exception as error:
            self.observations.failed("retrieval_read", started, trace, error)

    def _submit(self, job: CommandJob, barrier: Barrier):
        trace = job.trace
        started = perf_counter()
        try:
            barrier.wait(timeout=5)
            started = perf_counter()
            if job.kind == "enqueue_manual":
                session_id = self.manager.enqueue_manual(
                    trace.incident_id, actor=ACTOR, command_id=trace.command_id,
                )
            else:
                payload = {"text": "隔离负载测试线索"}
                if job.request_id:
                    payload["request_id"] = job.request_id
                receipt = self.manager.submit(HumanCommand(
                    session_id=trace.session_id, command_id=trace.command_id, actor=ACTOR,
                    command_type=job.kind, payload=payload,
                ), require_pending_answer=job.kind == "answer")
                session_id = receipt.session_id
                if receipt.command_id != trace.command_id:
                    raise RuntimeError("load_command_receipt_mismatch")
            self.observations.add(job.kind, started, replace(trace, session_id=session_id))
            return session_id
        except Exception as error:
            self.observations.failed(job.kind, started, trace, error)
            return None

    async def _command_pair(self, job, limit):
        async with limit:
            barrier = Barrier(2)
            first, second = await asyncio.gather(*(
                asyncio.to_thread(self._submit, job, barrier) for _ in range(2)
            ))
            self.command_receipt_mismatches += int(first is None or first != second)
            if job.kind == "answer" and (first or second):
                started = perf_counter()
                try:
                    await asyncio.to_thread(self.manager.process_commands, job.trace.session_id)
                except Exception as error:
                    self.observations.failed("answer_apply", started, job.trace, error)
                else:
                    self.observations.add("answer_apply", started, job.trace)

    async def run(self, profile: Concurrency, client):
        self.observations = Observations()
        ready = asyncio.Event()
        started = asyncio.Event()
        admissions_done = asyncio.Event()
        commands_done = asyncio.Event()
        stream_client = StreamClient(self.store, client, self.observations)
        first_clients = min(profile.sse_clients, len(self.streams))
        stream_slots = asyncio.Semaphore(profile.sse_clients)
        read_slots = asyncio.Semaphore(profile.retrieval_threads)
        command_slots = asyncio.Semaphore(profile.command_threads // 2)
        ready_count = 0
        worker_started = None

        def stream_ready():
            nonlocal ready_count
            ready_count += 1
            if ready_count == first_clients:
                ready.set()

        async def stream(run):
            async with stream_slots:
                await stream_client.run(run, stream_ready, started, commands_done)

        async def lookup(index, job):
            if index >= self.workload.reads_during_manual_admission:
                await admissions_done.wait()
            async with read_slots:
                await asyncio.to_thread(self._lookup, job)

        async def worker():
            await admissions_done.wait()
            await self._worker(worker_started + WORKER_DEADLINE_SECONDS)

        async def commands():
            nonlocal worker_started
            try:
                # Recovery also auto-enqueues uncovered firing Incidents. Finish the
                # manual admission races before starting that legitimate recovery path.
                await asyncio.gather(*(
                    self._command_pair(job, command_slots)
                    for job in self.jobs if job.kind == "enqueue_manual"
                ))
                worker_started = perf_counter()
                admissions_done.set()
                await asyncio.gather(*(
                    self._command_pair(job, command_slots)
                    for job in self.jobs if job.kind != "enqueue_manual"
                ))
            finally:
                commands_done.set()

        async with asyncio.TaskGroup() as tasks:
            for run in self.streams:
                tasks.create_task(stream(run))
            try:
                await asyncio.wait_for(ready.wait(), timeout=SSE_DEADLINE_SECONDS)
            except TimeoutError as error:
                self.observations.failed("sse_startup", self.observations.origin, Trace(), error)
            started.set()
            for _ in range(profile.worker_threads):
                tasks.create_task(worker())
            for index, job in enumerate(self.lookup_jobs):
                tasks.create_task(lookup(index, job))
            tasks.create_task(commands())
        if len(self.completed) < len(self.worker_cases):
            self.observations.add(
                "worker_drain", worker_started, Trace(),
                error="worker_deadline", timeout=True,
            )

    def audit(self) -> dict:
        """Validate observations against the committed domain records and event journal."""
        session_columns = tables.investigation_sessions.c
        with self.store.read() as connection:
            sessions = connection.execute(select(
                session_columns.session_id, session_columns.incident_id, session_columns.status,
            )).all()
        owners = {row.session_id: row.incident_id for row in sessions}
        events = {sid: self.store.events(sid, limit=1000) for sid in owners}
        event_owners = {row["event_id"]: sid for sid, rows in events.items() for row in rows}
        identities = {}
        requested = Counter()
        messages = Counter()
        worker_owners = set()
        fence_mismatches = double_claims = incomplete = 0
        transitions = []
        for sid, incident, status in sessions:
            rows = events[sid]
            transitions.extend(row for row in rows if row["event_type"] == "session_status_changed")
            for row in rows:
                command_id = row["data"].get("command_id")
                if row["event_type"] in {"investigation_requested", "answer_requested", "message_requested"}:
                    requested[command_id] += 1
                elif row["event_type"] == "human_message_received":
                    messages[command_id] += 1
            if incident in self.worker_cases:
                claimed = [row for row in rows if row["event_type"] == "worker_claimed"]
                claims = [row["data"]["fence"] for row in claimed]
                worker_owners.update(row["actor"] for row in claimed)
                double_claims += max(0, len(claims) - 1)
                fence_mismatches += int(claims != [1])
                fence_mismatches += sum(row["event_type"] == "worker_claim_lost" for row in rows)
                session = self.store.get(sid)
                checkpoint = self.store.load_checkpoint(session)
                for record in checkpoint["records"]:
                    identities[(sid, record["call_id"])] = record["observation_id"]
                incomplete += int(
                    status != S.COMPLETED.value or not checkpoint.get("projected")
                    or session.total_model_requests != 2 or session.total_tool_executions != 1
                )

        illegal = max_running = 0
        states = {}
        running = set()
        for row in sorted(transitions, key=lambda item: item["sequence"]):
            sid = row["session_id"]
            previous = S(row["data"]["previous_status"])
            current = S(row["data"]["status"])
            illegal += int(states.get(sid, S.CREATED) != previous or current not in TRANSITIONS.get(previous, ()))
            states[sid] = current
            running.discard(sid)
            if current == S.RUNNING:
                running.add(sid)
            max_running = max(max_running, len(running))
        illegal += sum(states.get(row.session_id) != S(row.status) for row in sessions)

        missing = duplicates = unexpected = 0
        for stream in self.streams:
            expected = Counter(
                (row["event_id"], row["sequence"]) for row in events[stream.trace.session_id]
                if stream.end_sequence is None or row["sequence"] <= stream.end_sequence
            )
            received = Counter(stream.events)
            missing += (expected - received).total()
            duplicates += sum(max(0, n - 1) for n in received.values())
            unexpected += len(received.keys() - expected.keys())

        command_owners = {}
        command_mismatches = self.command_receipt_mismatches
        for job in self.jobs:
            try:
                persisted = self.manager.get_command(job.trace.command_id)
            except RuntimeErrorBase:
                command_mismatches += 1
                continue
            command_owners[persisted.command_id] = persisted.session_id
            mismatch = (
                owners.get(persisted.session_id) != job.trace.incident_id
                or persisted.processing_status != "applied"
                or requested[persisted.command_id] != 1
                or messages[persisted.command_id] != int(job.kind != "enqueue_manual")
            )
            command_mismatches += int(mismatch)

        correlation_mismatches = 0
        for row in self.observations.rows:
            if row.error:
                continue
            trace = row.trace
            mismatch = row.kind != "claim_idle" and (
                not trace.incident_id or owners.get(trace.session_id) != trace.incident_id
            )
            if row.kind == "retrieval_tool":
                mismatch |= not (trace.tool_call_id and trace.observation_id)
            if trace.tool_call_id or trace.observation_id:
                mismatch |= identities.get((trace.session_id, trace.tool_call_id)) != trace.observation_id
            if trace.command_id:
                # Setup commands and measured commands are both in the persistent stream.
                if trace.command_id not in command_owners:
                    command_owners[trace.command_id] = self.manager.get_command(trace.command_id).session_id
                mismatch |= command_owners[trace.command_id] != trace.session_id
            if trace.event_id:
                mismatch |= event_owners.get(trace.event_id) != trace.session_id
            correlation_mismatches += int(mismatch)

        first = self.streams[0].trace
        active_rejected = 0
        try:
            self.manager.enqueue_manual(first.incident_id, actor=ACTOR, command_id="m42-active-probe")
        except RuntimeErrorBase as error:
            if str(error) != "active_session_exists":
                raise
            active_rejected = 1

        return {
            "worker_sessions_expected": len(self.worker_cases),
            "worker_sessions_completed": len(self.completed) - incomplete,
            "worker_incomplete_sessions": len(self.worker_cases) - len(self.completed) + incomplete,
            "double_claims": double_claims,
            "max_running_workers": max_running,
            "successful_worker_owners": len(worker_owners),
            "fence_mismatches": fence_mismatches,
            "stale_fence_rejected": self.stale_fence_rejected,
            "illegal_transitions": illegal,
            "double_active_incidents": sum(n > 1 for n in Counter(
                row.incident_id for row in sessions if row.status in {s.value for s in TRANSITIONS}
            ).values()),
            "second_active_session_rejected": active_rejected,
            "command_mismatches": command_mismatches,
            "sse_reconnects": sum(stream.reconnects for stream in self.streams),
            "sse_events_delivered": sum(len(stream.events) for stream in self.streams),
            "sse_lost": missing,
            "sse_duplicates": duplicates,
            "sse_unexpected": unexpected,
            "correlation_mismatches": correlation_mismatches,
        }
