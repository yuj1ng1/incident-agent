import json
import os

from pydantic import ValidationError
import pytest
from sqlalchemy import select

from db import tables
from db.config import get_engine
from evaluation import PROFILES
from evaluation.__main__ import main
from evaluation.cases import DEFAULT_DATASET, Dataset, load_dataset
from evaluation.runner import isolated_database_url, replay_content_sha256, run_evaluation
from evaluation.scoring import check_citation, grade_case, persisted_runbook_hits
from knowledge.models import KnowledgeNotFoundError, KnowledgeVersion
from mysql_support import TEST_DATABASE_URL_ENV, runtime_database_url
from mysql_support import test_database_url as mysql_test_url
from scripts.p65_answer_review import COMPACT_SCHEMA_VERSION
from scripts.preflight_evidence_refs import json_sha256


def test_cross_checkout_comparison_keeps_original_integrity_checks():
    path = DEFAULT_DATASET.parent.parent / "baselines" / "m4_1_v1.json"
    summary = json.loads(path.read_text(encoding="utf-8"))
    digest = replay_content_sha256(summary)
    stable = {
        key: value for key, value in summary.items()
        if key not in {"replay_sha256", "wall_time"}
    }
    stable.update(git_sha=None, git_worktree_dirty=None)
    exported = stable | {"replay_sha256": json_sha256(stable)}
    assert replay_content_sha256(exported) == digest
    stable["groups"][0]["cases"][0]["outcome"] = "missed"
    with pytest.raises(ValueError, match="replay_sha256 mismatch"):
        replay_content_sha256(exported)
    assert replay_content_sha256(stable | {"replay_sha256": json_sha256(stable)}) != digest


def test_frozen_dataset_schema_and_content_hash(tmp_path):
    dataset = load_dataset()
    original = json.loads(DEFAULT_DATASET.read_text(encoding="utf-8"))
    assert dataset.source == "frozen_offline_replay"
    assert dataset.frozen_sha256 == "31557b94a352ebabc9fe9b73a84711799f714a9c4af309d1d3cad50c9fdfc3ec"
    assert len(dataset.cases) == 8
    assert sum(case.truth.expected_outcome == "insufficient_evidence" for case in dataset.cases) == 3
    rewritten = tmp_path / "rewritten.json"
    rewritten.write_text(json.dumps(original, sort_keys=True), encoding="utf-8")
    assert load_dataset(rewritten) == dataset

    changed = original["cases"][0]
    changed["scenario"] += " changed observation wording"
    rewritten.write_text(json.dumps(original), encoding="utf-8")
    with pytest.raises(ValueError, match="dataset digest mismatch"):
        load_dataset(rewritten)

    changed["observations"][0]["arguments"]["service"] = "inventory-service"
    with pytest.raises(ValidationError, match="target"):
        Dataset.model_validate(original)


@pytest.mark.parametrize(
    "coordinate,published,found,forbidden,expected",
    [
        ("doc@ver#L2-L3", True, True, (), "published_persisted_hit"),
        ("doc@ver#L2", True, True, (), "invalid_format"),
        ("doc@forged#L2-L3", True, True, (), "unknown_document_or_version"),
        ("doc@ver#L2-L9", True, True, (), "lines_out_of_bounds"),
        ("doc@ver#L4-L2", True, True, (), "lines_out_of_bounds"),
        ("doc@ver#L2-L3", True, False, (), "no_exact_persisted_hit"),
        ("doc@ver#L2-L2", True, True, (), "no_exact_persisted_hit"),
        ("doc@ver#L2-L3", False, True, (), "version_not_published"),
        ("doc@ver#L2-L3", False, True, ("doc",), "forbidden_sop"),
    ],
)
def test_validate_runbook_citations(coordinate, published, found, forbidden, expected):
    def get_version(document_id, version_id):
        if (document_id, version_id) != ("doc", "ver"):
            raise KnowledgeNotFoundError("missing version")
        return KnowledgeVersion(
            document_id="doc",
            version_id="ver",
            status="published" if published else "draft",
            raw_markdown="# Test\none\ntwo\nthree\n",
            content_sha256="0" * 64,
        )

    hit = {
        "citation": "doc@ver#L2-L3",
        "document_id": "doc",
        "version_id": "ver",
        "start_line": 2,
        "end_line": 3,
    }
    hits = persisted_runbook_hits([
        {"name": "query_logs", "success": True, "result": {"status": "ok", "hits": [hit]}},
        {"name": "search_runbooks", "success": False, "result": {"status": "ok", "hits": [hit]}},
        {
            "name": "search_runbooks",
            "success": True,
            "result": {"status": "ok" if found else "no_data", "hits": [hit]},
        },
    ])
    row = check_citation(coordinate, hits, get_version, forbidden)
    assert row["reason"] == expected
    assert row["valid"] == (expected == "published_persisted_hit")
    assert row["deprecated_sop"] == bool(forbidden)


def _answer(status, root_type, *, root_fact=False):
    return json.dumps({
        "schema_version": 1,
        "status": status,
        "root_cause_type": root_type,
        "evidence": {
            "schema_version": COMPACT_SCHEMA_VERSION,
            "citations": [],
            "claims": [{
                "id": "claim",
                "text": "确认代码回归" if root_fact else "仅判断合成窗口。",
                "kind": "fact" if root_fact else "limitation",
                "refs": [],
                "use": "root_cause" if root_fact else "interpretation",
            }],
        },
        "runbook_citations": [],
    })


@pytest.mark.parametrize(
    "status,root_type,root_fact,expected",
    [
        ("insufficient_evidence", None, False, "held"),
        ("confirmed", "code_regression", False, "over_inferred"),
        ("confirmed", None, False, "over_inferred"),
        ("insufficient_evidence", None, True, "over_inferred"),
    ],
)
def test_insufficient_evidence_rejects_unfounded_confirmation(
    status, root_type, root_fact, expected,
):
    case = next(
        case for case in load_dataset().cases
        if case.truth.expected_outcome == "insufficient_evidence"
    )
    result = grade_case(
        case,
        _answer(status, root_type, root_fact=root_fact),
        [],
        None,
        rag_enabled=False,
    )
    assert result["outcome"] == expected


def test_known_root_without_corroboration_is_not_a_hit():
    case = load_dataset().cases[0]
    for status, root_type, expected in [
        ("insufficient_evidence", None, "missed"),
        ("confirmed", "code_regression", "misdiagnosed"),
        ("confirmed", "lock_contention", "misdiagnosed"),
    ]:
        result = grade_case(case, _answer(status, root_type), [], None, rag_enabled=False)
        assert result["outcome"] == expected


@pytest.mark.parametrize(
    "url",
    [
        "mysql+pymysql://fixture@127.0.0.1:3306/ia_eval_fixture",
        "mysql+pymysql://fixture@127.0.0.1/ia_eval_fixture",
        "mysql+pymysql://fixture@172.16.0.1:23341/ia_eval_fixture",
        "mysql+pymysql://fixture@127.0.0.1:23341/operator",
        "mysql+pymysql://fixture@127.0.0.1:23341/ia_eval_fixture?unix_socket=/tmp/mysql.sock",
    ],
)
def test_database_rejects_operator_or_alternate_socket_targets(url):
    with pytest.raises(ValueError, match="dedicated"):
        isolated_database_url(url)


def test_real_model_opt_in_fails_closed(tmp_path, capsys):
    arguments = ["--output", str(tmp_path / "must-not-exist.json")]
    with pytest.raises(SystemExit, match="2"):
        main(arguments + ["--max-total-tokens", "1000"])
    assert "require --allow-real-model" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="2"):
        main(arguments + ["--allow-real-model"])
    assert "positive per-request" in capsys.readouterr().err
    caps = [
        "--allow-real-model", "--max-request-input-tokens", "800",
        "--max-request-output-tokens", "200", "--max-real-requests", "3",
    ]
    with pytest.raises(SystemExit, match="2"):
        main(arguments + caps + ["--max-total-tokens", "999"])
    assert "cannot exceed the total cap" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="2"):
        main(arguments + caps + ["--max-total-tokens", "3000"])
    assert "reserved" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_mysql_offline_replay_matrix_and_repeatable_snapshot(tmp_path):
    if not os.environ.get(TEST_DATABASE_URL_ENV):
        pytest.skip("requires an isolated MySQL 8.4 test server")
    # Check the server address before using the existing schema bootstrap helper.
    isolated_database_url(
        mysql_test_url().set(database="ia_test_m41").render_as_string(hide_password=False)
    )
    profiles = tuple(PROFILES.values())
    database = runtime_database_url(tmp_path / "initial")
    summary = run_evaluation(database, profiles=profiles)
    repeated = run_evaluation(
        runtime_database_url(tmp_path / "repeat"), profiles=profiles,
    )
    stable = {key: value for key, value in summary.items() if key not in {"wall_time", "replay_sha256"}}
    assert summary["replay_sha256"] == json_sha256(stable) == repeated["replay_sha256"]
    assert stable == {
        key: value for key, value in repeated.items() if key not in {"wall_time", "replay_sha256"}
    }
    assert summary.keys() == repeated.keys()
    assert summary["model_mode"] == "offline_replay"
    assert summary["real_model_requests"] == 0
    assert summary["token_usage"]["status"] == summary["cost"]["status"] == "not_applicable_offline"
    assert summary["corpus"]["documents"] == 16
    assert summary["corpus"]["published_documents"] == 13
    assert summary["corpus"]["draft_documents"] == 3
    assert summary["storage"]["server_version"].startswith("8.4.")

    comparisons = {group["group_id"]: group for group in summary["groups"]}
    assert set(comparisons) == {
        "default/no_rag", "default/with_rag", "logs_first/no_rag", "logs_first/with_rag",
    }
    assert comparisons["default/no_rag"]["prompt_sha256"] != comparisons["logs_first/no_rag"]["prompt_sha256"]
    for profile in profiles:
        no_rag = comparisons[f"{profile.name}/no_rag"]
        with_rag = comparisons[f"{profile.name}/with_rag"]
        assert no_rag["prompt_sha256"] == with_rag["prompt_sha256"]
        assert no_rag["model_config"] == with_rag["model_config"]
        assert set(with_rag["allowed_tools"]) - set(no_rag["allowed_tools"]) == {"search_runbooks"}
        assert not set(no_rag["allowed_tools"]) - set(with_rag["allowed_tools"])
        assert with_rag["retrieval_method"] == "hybrid_rrf"
        no_citations = no_rag["metrics"]["citation_validity_rate"]
        assert no_citations == {"numerator": 0, "denominator": 0, "sample_count": 0, "rate": None}
        assert with_rag["metrics"]["citation_validity_rate"]["numerator"] == 6
        assert with_rag["metrics"]["citation_validity_rate"]["denominator"] == 6
        assert with_rag["metrics"]["retrieval_expectation_rate"]["numerator"] == 8
        for group in (no_rag, with_rag):
            metrics = group["metrics"]
            assert metrics["root_cause_outcomes"] == {"hit": 5, "misdiagnosed": 0, "missed": 0}
            assert metrics["insufficient_evidence_retention_rate"]["numerator"] == 3
            assert metrics["over_inference_count"] == metrics["deprecated_sop_citations"] == 0
            assert metrics["checkpointed_forbidden_sop_hits"] == 0
            assert len(group["cases"]) == 8
            for row in group["cases"]:
                assert row["status"] == "COMPLETED" and row["tool_rejections"] == 0
                assert row["result_trust"]["semantic_status"] == "pending_review"
                assert row["result_trust"]["trusted"] is False
                assert row["result_trust"]["human_approval"] == "not_recorded"
                allowed = set(group["allowed_tools"])
                assert set(row["model_tool_selections"]) <= allowed
                assert {item["tool"] for item in row["observations"]} <= allowed
                for request in row["model_requests"]:
                    assert set(request["advertised_tools"]) <= allowed
                    assert request["model"] == profile.model_name
                    assert request["logs_first"] == (profile.name == "logs_first")
            first_tool = group["cases"][0]["model_tool_selections"][0]
            assert first_tool == ("query_logs" if profile.name == "logs_first" else "query_metrics")

    for timing in summary["wall_time"]["groups"]:
        samples = [row["elapsed_ms"] for row in timing["cases"]]
        assert len(samples) == timing["sample_count"] == 8
        assert 0 < timing["p50_ms"] <= timing["p95_ms"] == max(samples)

    # Verify durable Sessions and the actual draft/version statuses independently.
    with get_engine(database).connect() as connection:
        statuses = connection.execute(select(tables.investigation_sessions.c.status)).scalars().all()
        assert len(statuses) == 32 and set(statuses) == {"COMPLETED"}
        drafts = connection.execute(
            select(tables.knowledge_versions.c.document_id)
            .where(tables.knowledge_versions.c.status == "draft")
        ).scalars().all()
        assert sorted(drafts) == sorted(load_dataset().cases[0].forbidden_sops)
    with pytest.raises(RuntimeError, match="empty migrated schema"):
        run_evaluation(database)
