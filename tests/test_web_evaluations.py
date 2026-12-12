"""HTTP behavior and the reviewed archive boundary, without operator storage."""
from hashlib import sha256
import json

from fastapi.testclient import TestClient
import pytest

from web_api import evaluation_views as views
from web_api.app import create_app


@pytest.fixture
def client():
    with TestClient(create_app(), base_url="http://127.0.0.1") as test_client:
        yield test_client


def test_read_only_index_and_scope_match_details(client, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("archive reads must not start any workload or connect to a store")

    monkeypatch.setattr("sqlalchemy.engine.Engine.connect", forbidden)
    monkeypatch.setattr("evaluation.runner.run_evaluation", forbidden)
    monkeypatch.setattr("evaluation.load_test.run_load_suite", forbidden)
    monkeypatch.setattr("openai.OpenAI.__init__", forbidden)
    response = client.get("/api/evaluations")
    assert response.status_code == 200
    items = response.json()["items"]
    assert [(item["kind"], item["sample_count"]) for item in items] == [
        ("diagnosis", 8), ("load", 4868), ("retrieval", 30),
    ]
    for item in items:
        record_id = item["evaluation_id"]
        path = f"/api/evaluations/{record_id}"
        record = client.get(path).json()
        assert {key: record[key] for key in item} == item
        assert record["real_model_requests"] == 0
        assert record["validation_scope"] == {
            "mock": item["kind"] != "retrieval",
            "real_local_services": True,
            "real_model": False,
            "human_approval": False,
        }
        assert record["verified_scopes"] == [
            key for key, tested in record["validation_scope"].items() if tested
        ]
        raw = (views.BASELINES / f"{record_id}.json").read_bytes()
        assert record["sha256"] == sha256(raw).hexdigest()
        assert (views.ROOT / "docs" / record["source_report"]).is_file()
        assert record["known_limitations"] and record["methodology"]
        for table in [*record["tables"], record["samples"]]:
            assert table["rows"]
            assert all(len(row) == len(table["columns"]) for row in table["rows"])
        assert client.post(path).status_code == 405
    assert client.post("/api/evaluations").status_code == 405


def test_scoring_denominators_load_and_retrieval(client):
    diagnosis = client.get("/api/evaluations/m4_1_v1").json()
    control, rag = diagnosis["tables"][0]["rows"]
    assert control[:5] == ["no_rag", "5/5", "3/3", "不适用（0/0）", 0]
    assert rag[:5] == ["with_rag", "5/5", "3/3", "6/6", 0]
    assert len(diagnosis["samples"]["rows"]) == 16
    load = client.get("/api/evaluations/m4_2_load_v1").json()
    runs = load["tables"][0]["rows"]
    assert [row[2] for row in runs] == [3, 4, 11, 0, 0, 0]
    assert runs[2][4] == "11/12"
    assert all(row[-2:] == [0, 0] for row in runs)
    assert sum(row[5] for row in runs[3:]) == 1003
    assert len(load["samples"]["rows"]) == 6
    retrieval = client.get("/api/evaluations/stage2_retrieval_v1").json()
    rows = retrieval["tables"][0]["rows"]
    assert len(rows) == 12
    assert rows[2] == [
        "all", "hybrid_rrf", "25 / 5", "1.000", "0.940", "1.000", "0.000", 20.87, 22.47, 0,
    ]


@pytest.mark.parametrize("record_id", [
    "unknown", "m4_1_v1.json", "..%5C.env", "%2e%2e%2f.env", "%252e%252e%252f.env",
    "C%3A%5Cprivate", "m4_1_v1%00", "M4_1_V1",
])
def test_id_must_be_allowlisted(client, record_id):
    response = client.get(f"/api/evaluations/{record_id}")
    assert response.status_code == 404
    assert "private" not in response.text and ".env" not in response.text


@pytest.mark.parametrize("content", [None, b"{", b"{}", b"\xff", b'{"secret":"test-only"}'])
def test_missing_or_damaged_archive_is_not_empty_success(
    client, tmp_path, monkeypatch, content,
):
    monkeypatch.setattr(views, "BASELINES", tmp_path)
    if content is not None:
        (tmp_path / "m4_1_v1.json").write_bytes(content)
    for path in ("/api/evaluations", "/api/evaluations/m4_1_v1"):
        response = client.get(path)
        assert response.status_code == (404 if content is None else 503)
        assert response.json() == {
            "detail": "evaluation_not_found" if content is None else "evaluation_snapshot_invalid"
        }


def test_redaction_in_nested_cells_and_unknown_fields(client, tmp_path, monkeypatch):
    key = "m4_1_v1"
    source = json.loads((views.BASELINES / f"{key}.json").read_bytes())
    source["extra"] = "not-public"
    cases = source["groups"][0]["cases"]
    cases[0]["case_id"] = "password=hidden-value"
    cases[1]["case_id"] = "C:\\Users\\private folder\\archive"
    cases[2]["case_id"] = "/srv/private/file"
    raw = json.dumps(source).encode()
    (tmp_path / f"{key}.json").write_bytes(raw)
    monkeypatch.setattr(views, "BASELINES", tmp_path)
    monkeypatch.setitem(views._ARCHIVES, key, (sha256(raw).hexdigest(), views._diagnosis))
    response = client.get(f"/api/evaluations/{key}")
    assert response.status_code == 200
    assert "[redacted]" in response.text
    for value in ("hidden-value", "private", "not-public"):
        assert value not in response.text
