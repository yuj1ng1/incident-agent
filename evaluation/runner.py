"""Run controlled comparisons through the existing MySQL-backed runtime."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
import re
import socket
import subprocess
from threading import Lock
from time import perf_counter
from unittest.mock import patch

from sqlalchemy import select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from agent.agent import Agent
from db import tables
from db.config import REQUIRED_DRIVER, get_engine
from evaluation import PROFILES, Profile
from evaluation.cases import DEFAULT_DATASET, ROOT, SOURCE, Case, Dataset, load_dataset
from evaluation.replay import RUNBOOK_TOOL, ReplaySDK, replay_observations
from evaluation.scoring import grade_case, group_metrics, percentile
from fingerprint import generate_alert_fingerprint
from incident_factory import create_incident_from_alert
from incident_store import IncidentStore
from investigation.manager import InvestigationManager
from investigation.models import Checkpoint, SessionStatus
from investigation.result_trust import project_result_trust
from investigation.store import RuntimeStore
from investigation.worker import Worker
from knowledge.embeddings import OfflineHashEmbeddingProvider
from knowledge.evaluator import import_corpus_into_store, load_corpus_documents
from knowledge.models import KnowledgeNotFoundError
from knowledge.retriever import KnowledgeRetriever
from knowledge.store import KnowledgeStore
from scripts.p61_readonly_integration import BoundaryViolation
from scripts.preflight_evidence_refs import json_sha256
from services.registry import registry
from tools import runbooks


CORPUS_DIR = ROOT / "knowledge" / "corpus"
RAG_MODES = ("no_rag", "with_rag")
_PROCESS_REPLAY_LOCK = Lock()
LIMITATIONS = (
    "diagnosis_decisions_are_scripted_replay_not_model_quality_estimates",
    "observations_and_ground_truth_are_synthetic_and_time_window_scoped",
    "declaration_and_field_checks_do_not_review_arbitrary_claim_prose",
    "runbook_references_are_procedural_guidance_not_root_cause_evidence",
    "measured_wall_time_varies_with_local_storage_and_host_load",
    "model_usage_and_cost_are_not_applicable_offline",
)


def isolated_database_url(value: str) -> URL:
    """Validate the evaluation destination before constructing an engine."""
    try:
        url = make_url(value)
    except ArgumentError:
        raise ValueError("invalid isolated evaluation database URL") from None
    if (
        url.drivername != REQUIRED_DRIVER
        or url.host != "127.0.0.1"
        or url.port in {None, 3306}
        or not 1 <= url.port <= 65535
        or not url.username
        or not re.fullmatch(r"ia_(?:eval|test)_[a-z0-9_]{1,40}", url.database or "")
        or dict(url.query) not in ({}, {"charset": "utf8mb4"})
    ):
        raise ValueError(
            "evaluation requires a dedicated ia_eval_* or ia_test_* MySQL "
            "schema on 127.0.0.1 with an explicit non-3306 port"
        )
    return url


@contextmanager
def _mysql_only_sockets(url, *, loopback_http_port=None):
    """Allow the disposable MySQL and, for the load suite, its own HTTP listener."""
    targets = {(url.host, url.port)}
    if loopback_http_port is not None:
        targets.add(("127.0.0.1", loopback_http_port))

    def guarded(original):
        def call(first, *args, **kwargs):
            address = args[0] if isinstance(first, socket.socket) else first
            if address not in targets:
                raise BoundaryViolation("evaluation attempted an outbound socket connection")
            return original(first, *args, **kwargs)

        return call

    getaddrinfo = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if (host, port) not in targets:
            raise BoundaryViolation("evaluation attempted outbound address resolution")
        return getaddrinfo(host, port, *args, **kwargs)

    def reject_datagram(*args, **kwargs):
        raise BoundaryViolation("evaluation attempted network datagrams")

    with ExitStack() as stack:
        for owner, attribute in (
            (socket.socket, "connect"),
            (socket.socket, "connect_ex"),
            (socket, "create_connection"),
        ):
            stack.enter_context(patch.object(owner, attribute, guarded(getattr(owner, attribute))))
        stack.enter_context(patch.object(socket, "getaddrinfo", resolve))
        stack.enter_context(patch.object(socket.socket, "sendto", reject_datagram))
        yield


@contextmanager
def _empty_schema(url):
    """Prevent two evaluators from sharing the same Worker claim queue."""
    engine = get_engine(url, pooled=False)
    lease = "diagnosis_evaluation:" + json_sha256(url.database)[:32]
    try:
        with engine.connect() as connection:
            if connection.scalar(text("SELECT GET_LOCK(:key, 0)"), {"key": lease}) != 1:
                raise RuntimeError("evaluation schema already in use")
            for table in (
                tables.incidents, tables.investigation_sessions, tables.knowledge_documents,
            ):
                if connection.execute(select(1).select_from(table).limit(1)).first():
                    raise RuntimeError(
                        "evaluation requires an empty migrated schema for each run"
                    )
            version, ngram_size = connection.execute(
                text("SELECT VERSION(), @@ngram_token_size")
            ).one()
            if not version.startswith("8.4."):
                raise RuntimeError("evaluation requires MySQL 8.4")
            yield {"backend": "mysql", "server_version": version, "ngram_token_size": ngram_size}
    finally:
        # A direct, unpooled connection retains the named lock until it closes.
        engine.dispose()


def _check_inputs(dataset, corpus):
    by_id = {document["document_id"]: document for document in corpus}
    deprecated = {
        doc_id for doc_id, document in by_id.items() if document["status"] == "deprecated"
    }
    if len(corpus) != len(by_id):
        raise ValueError("duplicate corpus document ID")
    for case in dataset.cases:
        service = case.alert.service
        profile = registry.get(service)
        if profile is None or set(registry.dependencies(service)) != set(case.dependencies):
            raise ValueError(f"{case.case_id}: frozen dependencies differ from ServiceRegistry")
        probes = [fixture for fixture in case.observations if fixture.automatic]
        expected_probe = bool(profile.runtime and "get_running_version" in dataset.base_tools)
        if len(probes) != int(expected_probe):
            raise ValueError(f"{case.case_id}: frozen automatic probe differs from Runtime")
        if deprecated != set(case.forbidden_sops):
            raise ValueError(f"{case.case_id}: forbidden SOP list differs from corpus")
        for span in case.expected_runbook_hits:
            doc = by_id.get(span.document_id)
            if (
                doc is None or doc["service"] != service
                or span.end_line > len(doc["raw_markdown"].splitlines())
            ):
                raise ValueError(f"{case.case_id}: expected Runbook span outside scoped corpus")
        query = case.runbook_query.casefold()
        for document_id in case.draft_only_document_ids:
            doc = by_id[document_id]
            if doc["service"] != service or query not in doc["raw_markdown"].casefold():
                raise ValueError(f"{case.case_id}: draft-only query absent from the declared SOP")
        if case.draft_only_document_ids and any(
            doc["service"] == service and doc["status"] != "deprecated"
            and query in doc["raw_markdown"].casefold()
            for doc in corpus
        ):
            raise ValueError(f"{case.case_id}: draft-only query also occurs in a published Runbook")
    return by_id


def _run_case(
    case: Case,
    group_id: str,
    profile: Profile,
    manager: InvestigationManager,
    dataset: Dataset,
    get_version,
    *,
    rag_enabled: bool,
) -> tuple[dict, float]:
    allowed = set(dataset.base_tools)
    if rag_enabled:
        allowed.add(RUNBOOK_TOOL)
    sdk = ReplaySDK(case)
    agent = Agent(
        sdk,
        profile.prompt,
        allowed_tools=allowed,
        model_name=profile.model_name,
        max_output_tokens=profile.max_output_tokens,
        # This SDK cannot send a request. Its mock count is never reported as usage.
        input_token_counter=lambda body: 0,
    )
    worker = Worker(manager, agent)
    fingerprint = "eval:" + json_sha256([
        group_id, case.case_id, generate_alert_fingerprint(case.alert),
    ])
    incident = create_incident_from_alert(case.alert, fingerprint)
    store = manager.store

    started = perf_counter()
    with replay_observations(case, dataset.base_tools):
        manager.incident_store.save_incident(fingerprint, incident)
        queued = manager.enqueue(incident)
        if queued is None or queued.status != SessionStatus.QUEUED:
            raise RuntimeError(f"{group_id}/{case.case_id}: investigation was not queued")
        completed = worker.run_once()
        if completed is None or completed.session_id != queued.session_id:
            raise RuntimeError(f"{group_id}/{case.case_id}: Worker claimed the wrong Session")
        session = store.get(queued.session_id)
        checkpoint = Checkpoint.model_validate(store.load_checkpoint(session))
        events = store.events(session.session_id, limit=1000)
    elapsed_ms = round((perf_counter() - started) * 1000, 3)

    records = [record.model_dump(mode="json") for record in checkpoint.records]
    rejected = sum(
        event["event_type"] in {"tool_rejected", "tool_budget_rejected"} for event in events
    )
    targets = {case.alert.service, *case.dependencies}
    recorded_tools = {record["name"] for record in records}
    if (
        session.status != SessionStatus.COMPLETED
        or not checkpoint.projected
        or checkpoint.execution_limits != dataset.runtime_limits
        or session.total_tool_executions != len(records)
        or session.total_model_requests != len(sdk.requests)
        or rejected
        or recorded_tools - allowed
        or any(
            record["arguments"].get("service", record["arguments"].get("dependency"))
            not in targets
            for record in records
        )
        or (RUNBOOK_TOOL in recorded_tools) != rag_enabled
        or any(set(request["advertised_tools"]) - allowed for request in sdk.requests)
        or session.human_request_count
    ):
        detail = session.last_error_category or session.status.value
        raise RuntimeError(f"{group_id}/{case.case_id}: replay runtime invariant failed ({detail})")

    trust = project_result_trust(checkpoint.result)
    if trust.trusted or trust.semantic_status != "pending_review":
        raise RuntimeError(f"{group_id}/{case.case_id}: unexpected ResultTrust from runtime")
    grading = grade_case(
        case, checkpoint.result["answer"], records, get_version, rag_enabled=rag_enabled,
    )
    forbidden_hits = sum(
        hit["document_id"] in case.forbidden_sops
        for record in records if record["name"] == RUNBOOK_TOOL
        for hit in record["result"].get("hits", ())
    )
    row = {
        "case_id": case.case_id,
        "status": session.status.value,
        "tool_executions": session.total_tool_executions,
        "tool_cache_hits": session.cache_hits,
        "tool_rejections": rejected,
        "model_rounds": session.total_model_requests,
        "model_requests": sdk.requests,
        "model_tool_selections": sdk.selections,
        "observations": [
            {
                "tool": record["name"],
                "target": record["arguments"].get("service", record["arguments"].get("dependency")),
                "status": record["result"]["status"],
                "source": (
                    "published_runbook_search" if record["name"] == RUNBOOK_TOOL
                    else record["result"]["source"]
                ),
            }
            for record in records
        ],
        "forbidden_sop_hits": forbidden_hits,
        "result_trust": trust.model_dump(mode="json"),
        **grading,
    }
    return row, elapsed_ms


def _git_identity():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()

    return {
        "git_sha": git("rev-parse", "HEAD"),
        "git_worktree_dirty": bool(git("status", "--porcelain")),
    }


def replay_content_sha256(summary: dict) -> str:
    """Verify the v1 digest first, then compare across different checkouts."""
    stable = {
        key: value for key, value in summary.items()
        if key not in {"wall_time", "replay_sha256"}
    }
    if json_sha256(stable) != summary["replay_sha256"]:
        raise ValueError("replay_sha256 mismatch")
    del stable["git_sha"], stable["git_worktree_dirty"]
    return json_sha256(stable)


def run_evaluation(
    database_url: str,
    *,
    profiles: tuple[Profile, ...] = (PROFILES["default"],),
    dataset_path: Path = DEFAULT_DATASET,
) -> dict:
    """Persist one independent Session per case and comparison arm, sequentially."""
    url = isolated_database_url(database_url)
    dataset = load_dataset(dataset_path)
    if not profiles or len({profile.name for profile in profiles}) != len(profiles):
        raise ValueError("comparison profiles must be nonempty and unique")
    corpus = load_corpus_documents(CORPUS_DIR)
    catalog = _check_inputs(dataset, corpus)
    # Exports and the agent image have no VCS metadata. Keep this explicit
    # instead of inheriting the baseline's identity or a parent repository.
    provenance = _git_identity() if (ROOT / ".git").exists() else {
        "git_sha": None,
        "git_worktree_dirty": None,
    }
    groups = []
    durations = []

    with _PROCESS_REPLAY_LOCK, _mysql_only_sockets(url), _empty_schema(url) as storage:
        db_url = url.render_as_string(hide_password=False)
        runtime = RuntimeStore(db_url)
        manager = InvestigationManager(
            runtime, IncidentStore(db_url), limits=dataset.runtime_limits,
        )
        knowledge = KnowledgeStore(db_url)
        embeddings = OfflineHashEmbeddingProvider()
        corpus_counts = import_corpus_into_store(
            knowledge, CORPUS_DIR, embedding_provider=embeddings, publish_deprecated=False,
        )
        knowledge_reader = KnowledgeStore(db_url, read_only=True)
        for document in corpus:
            if document["status"] != "deprecated":
                continue
            versions = knowledge_reader.list_versions(
                service=document["service"], document_id=document["document_id"],
            )
            if not versions or any(version.status != "draft" for version in versions):
                raise RuntimeError("deprecated Runbook was not stored exclusively as draft")
        retriever = KnowledgeRetriever(knowledge_reader, embedding_provider=embeddings)

        def get_version(document_id, version_id):
            document = catalog.get(document_id)
            if document is None:
                raise KnowledgeNotFoundError("document_not_found")
            return knowledge_reader.get_version(
                service=document["service"], document_id=document_id, version_id=version_id,
            )

        # Inject the isolated store and local embeddings at the existing
        # construction seam. The registered search tool runs unchanged.
        with patch.object(runbooks, "_build_retriever", return_value=retriever):
            for profile in profiles:
                for mode in RAG_MODES:
                    group_id = f"{profile.name}/{mode}"
                    rag_enabled = mode == "with_rag"
                    rows = []
                    samples = []
                    for case in dataset.cases:
                        row, elapsed_ms = _run_case(
                            case, group_id, profile, manager, dataset, get_version,
                            rag_enabled=rag_enabled,
                        )
                        rows.append(row)
                        samples.append(elapsed_ms)
                    groups.append({
                        "group_id": group_id,
                        "prompt_variant": profile.name,
                        "prompt_sha256": json_sha256(profile.prompt),
                        "model_config": {
                            "model_name": profile.model_name,
                            "max_output_tokens": profile.max_output_tokens,
                        },
                        "rag_mode": mode,
                        "retrieval_method": (
                            runbooks.DEFAULT_RETRIEVAL_METHOD if rag_enabled else None
                        ),
                        "allowed_tools": sorted([
                            *dataset.base_tools, *([RUNBOOK_TOOL] if rag_enabled else []),
                        ]),
                        "metrics": group_metrics(rows),
                        "cases": rows,
                    })
                    durations.append({
                        "group_id": group_id,
                        "sample_count": len(samples),
                        "p50_ms": percentile(samples, 0.5),
                        "p95_ms": percentile(samples, 0.95),
                        "cases": [
                            {"case_id": case.case_id, "elapsed_ms": duration}
                            for case, duration in zip(dataset.cases, samples)
                        ],
                    })

    summary = {
        "schema_version": 1,
        **provenance,
        "model_mode": "offline_replay",
        "real_model_requests": 0,
        "token_usage": {"status": "not_applicable_offline", "input": None, "output": None},
        "cost": {"status": "not_applicable_offline", "amount": None, "currency": None},
        "dataset": {
            "schema_version": dataset.schema_version,
            "dataset_version": dataset.dataset_version,
            "source": SOURCE,
            "sha256": dataset.frozen_sha256,
            "case_count": len(dataset.cases),
        },
        "corpus": {
            "sha256": json_sha256(corpus),
            **corpus_counts,
            "embedding": embeddings.model_name,
        },
        "runtime_limits": dataset.runtime_limits.model_dump(mode="json"),
        "storage": storage,
        "groups": groups,
        "known_limitations": LIMITATIONS,
    }
    return summary | {
        "replay_sha256": json_sha256(summary),
        "wall_time": {
            "unit": "milliseconds",
            "percentile_method": "nearest_rank",
            "scope": "incident_persist_through_worker_and_checkpoint_read",
            "groups": durations,
        },
    }
