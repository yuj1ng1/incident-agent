"""Investigation writes against temporary MySQL schemas with a fixture Worker."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256
import json
from threading import Barrier

from fastapi.testclient import TestClient
import pytest

from config import RUNTIME_LIMITS
from incident_factory import create_incident_from_alert
from investigation.models import HumanCommand, RuntimeLimits, SessionStatus, utc_now
from investigation.state import transition
from investigation.worker import Worker
from models.incident import Alert
from runtime_support import FixtureAgent, call, create_runtime, response
from web_api.app import create_app
from web_api.auth import WebAuthorization


PERMISSIONS = ("investigate", "request", "approve", "execute", "knowledge_write")


def headers(permission="investigate"):
    return {"Authorization": f"Bearer {fixture_token(permission)}"}


def fixture_token(permission):
    return "test-operator-credential-for-" + permission


def auth():
    return WebAuthorization(json.dumps([
        {
            "actor": "fixture-" + permission,
            "token_sha256": sha256(fixture_token(permission).encode()).hexdigest(),
            "permissions": [permission],
        }
        for permission in PERMISSIONS
    ]))


@pytest.fixture
def web(tmp_path):
    manager = create_runtime(tmp_path, limits=RuntimeLimits(**RUNTIME_LIMITS))
    app = create_app(
        incident_url=manager.incident_store.database_url,
        runtime_url=manager.store.database_url,
        authorization=auth(),
    )
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        yield manager, client


def seed_incident(manager, fingerprint, *, active=True):
    alert = Alert(
        service="order-service", severity="critical", metric="http_5xx_rate",
        value=0.3, threshold=0.2, observed_at=utc_now(),
    )
    incident = create_incident_from_alert(alert, fingerprint)
    if not active:
        incident.status = "resolved"
        incident.alert_state = "cleared"
    manager.incident_store.save_incident(fingerprint, incident)
    return incident


def open_request(manager, incident):
    session = manager.enqueue(incident)
    question = call("request_human_input", {"question": "请确认是否切换过上游流量。"})
    worker = Worker(manager, FixtureAgent([response(answer="", calls=[question])]))
    assert worker.run_once().session_id == session.session_id
    return manager.store.get(session.session_id), manager.requests(session.session_id)[0]


def start_path(incident_id):
    return f"/api/incidents/{incident_id}/investigations"


def answer_path(session_id, request_id):
    return f"/api/sessions/{session_id}/human-requests/{request_id}/answer"


def test_investigation_permissions_are_independent_of_remediation_and_knowledge(web):
    manager, client = web
    incident = seed_incident(manager, "authorization")
    session, request = open_request(manager, incident)
    assertions = (
        (start_path(incident.incident_id), {"command_id": "start"}),
        (answer_path(session.session_id, request.request_id), {"command_id": "reply", "text": "线索"}),
    )
    for path, body in assertions:
        assert client.post(path, json=body).status_code == 401
        for permission in PERMISSIONS[1:]:
            denied = client.post(path, headers=headers(permission), json=body)
            assert (denied.status_code, denied.json()["detail"]) == (403, "operator_permission_denied")
    identity = client.get("/api/operator", headers=headers()).json()
    assert identity == {"actor": "fixture-investigate", "permissions": ["investigate"]}

    body = {"command_id": "write", "proposal_digest": "a" * 64}
    for action in ("compensation-requests", "approve", "execute"):
        candidate = body | {"reason": "fixture"} if action == "compensation-requests" else body
        denied = client.post(f"/api/remediations/missing/{action}", headers=headers(), json=candidate)
        assert (denied.status_code, denied.json()["detail"]) == (403, "operator_permission_denied")
    for path in ("/api/knowledge/documents", "/api/knowledge/documents/missing/versions"):
        denied = client.post(path, headers=headers(), json={})
        assert (denied.status_code, denied.json()["detail"]) == (403, "operator_permission_denied")
    assert len(manager.store.list_sessions()) == 1
    assert not manager.store.pending_commands()


def test_start_is_audited_idempotent_and_does_not_grant_new_budget(web):
    manager, client = web
    incident = seed_incident(manager, "first")
    other = seed_incident(manager, "other")
    path = start_path(incident.incident_id)
    body = {"command_id": "web-first"}
    started = client.post(path, headers=headers(), json=body)
    replay = client.post(path, headers=headers(), json=body)
    assert started.status_code == replay.status_code == 201
    assert replay.json() == started.json()
    session_id = started.json()["session_id"]
    assert started.json() == body | {"incident_id": incident.incident_id, "session_id": session_id}
    session = manager.store.get(session_id)
    assert session.status == SessionStatus.QUEUED
    assert session.budget_group_id is None
    audit = [event for event in manager.store.events(session_id) if event["event_type"] == "investigation_requested"]
    assert len(audit) == 1
    assert audit[0]["actor"] == "fixture-investigate"
    assert audit[0]["data"]["command_id"] == body["command_id"]
    assert manager.get_command(body["command_id"]).result == session_id
    with manager.store.read() as db:
        assert manager.store.command_count(db, session_id) == 0

    for target, command_id, code in (
        (incident.incident_id, "another-id", "active_session_exists"),
        (other.incident_id, body["command_id"], "command_id_conflict"),
    ):
        rejected = client.post(start_path(target), headers=headers(), json={"command_id": command_id})
        assert (rejected.status_code, rejected.json()["detail"]) == (409, code)
    assert client.post(answer_path(session_id, "missing"), headers=headers(), json=body | {"text": "线索"}).json() == {
        "detail": "command_id_conflict",
    }
    assert len(manager.store.list_sessions()) == 1


@pytest.mark.parametrize("same_command", [True, False])
def test_concurrent_start_admits_only_one_session(web, same_command):
    manager, client = web
    incident = seed_incident(manager, "concurrent")
    barrier = Barrier(2)

    def post(command_id):
        barrier.wait(timeout=5)
        return client.post(start_path(incident.incident_id), headers=headers(), json={"command_id": command_id})

    with ThreadPoolExecutor(max_workers=2) as threads:
        responses = list(threads.map(post, ["first-writer", "first-writer" if same_command else "second-writer"]))
    assert sorted(item.status_code for item in responses) == ([201, 201] if same_command else [201, 409])
    if same_command:
        assert responses[0].json() == responses[1].json()
    else:
        assert next(item for item in responses if item.status_code == 409).json() == {"detail": "active_session_exists"}
    assert len(manager.store.list_sessions()) == 1


def test_concurrent_command_id_cannot_start_two_different_incidents(web):
    manager, client = web
    incidents = [seed_incident(manager, fingerprint) for fingerprint in ("cross-first", "cross-second")]
    barrier = Barrier(2)

    def post(incident):
        barrier.wait(timeout=5)
        return client.post(start_path(incident.incident_id), headers=headers(), json={"command_id": "shared"})

    with ThreadPoolExecutor(max_workers=2) as threads:
        responses = list(threads.map(post, incidents))
    assert sorted(item.status_code for item in responses) == [201, 409]
    assert next(item for item in responses if item.status_code == 409).json() == {"detail": "command_id_conflict"}
    assert len(manager.store.list_sessions()) == 1


def test_monitor_and_web_share_active_session_admission(web):
    manager, client = web
    incident = seed_incident(manager, "monitor-race")
    barrier = Barrier(2)

    def monitor_enqueue():
        barrier.wait(timeout=5)
        return manager.enqueue(incident, reinvestigate=True)

    with ThreadPoolExecutor(max_workers=2) as threads:
        monitor = threads.submit(monitor_enqueue)
        barrier.wait(timeout=5)
        result = client.post(start_path(incident.incident_id), headers=headers(), json={"command_id": "web-race"})
        admitted = monitor.result(timeout=10)
    assert len(manager.store.list_sessions()) == 1
    if result.status_code == 201:
        assert result.json()["session_id"] == admitted.session_id
    else:
        assert (result.status_code, result.json()["detail"]) == (409, "active_session_exists")


def test_start_rejects_missing_inactive_and_exhausted_incident(web):
    manager, client = web
    resolved = seed_incident(manager, "resolved", active=False)
    superseded = seed_incident(manager, "superseded")
    seed_incident(manager, "superseded")
    incident = seed_incident(manager, "budget")
    manager.enqueue(incident)
    running = manager.store.claim("fixture", manager.limits)
    with manager.store.transaction() as db:
        transition(running, SessionStatus.COMPLETED)
        running.completed_at = utc_now()
        running.total_model_requests = manager.limits.max_model_requests
        running.owner_token = None
        running.lease_until = None
        checkpoint = manager.store.load_checkpoint(running, db)
        checkpoint["projected"] = True
        manager.store.checkpoint(running, checkpoint, db, acknowledge=True)
        manager.store.save(running, db)

    for target, status, code in (
        ("missing", 404, "incident_not_found"),
        (resolved.incident_id, 409, "incident_not_active"),
        (superseded.incident_id, 409, "incident_not_active"),
        (incident.incident_id, 409, "incident_model_budget_exhausted"),
    ):
        result = client.post(start_path(target), headers=headers(), json={"command_id": "try-" + target})
        assert (result.status_code, result.json()["detail"]) == (status, code)
    assert len(manager.store.list_sessions()) == 1


def test_answer_is_durable_before_worker_and_consumed_once_even_after_replay(web):
    manager, client = web
    session, request = open_request(manager, seed_incident(manager, "answer"))
    path = answer_path(session.session_id, request.request_id)
    body = {"command_id": "answer-once", "text": "token=fixture-sensitive-one", "expected_version": session.state_version}
    first = client.post(path, headers=headers(), json=body)
    assert first.status_code == 202
    assert first.json() == {"command_id": "answer-once", "session_id": session.session_id, "request_id": request.request_id}
    assert manager.get_command("answer-once").processing_status == "pending"
    assert manager.requests(session.session_id)[0].status == "pending"
    assert client.post(path, headers=headers(), json=body).json() == first.json()
    for changed in ({"text": "token=fixture-sensitive-two"}, {"expected_version": 0}):
        other = client.post(path, headers=headers(), json=body | changed)
        assert (other.status_code, other.json()["detail"]) == (409, "command_id_conflict")
    other = client.post(path, headers=headers(), json=body | {"command_id": "different-command"})
    assert (other.status_code, other.json()["detail"]) == (409, "human_request_answer_pending")

    agent = FixtureAgent([response(answer="已检查人工补充线索。")])
    completed = Worker(manager, agent).run_once()
    assert completed.status == SessionStatus.COMPLETED
    assert manager.requests(session.session_id)[0].status == "consumed"
    checkpoint = manager.store.load_checkpoint(completed)
    messages = [message for message in checkpoint["messages"] if message["kind"] == "human_provided_unverified_context"]
    assert len(messages) == 1
    assert messages[0]["text"] == "token=[redacted]"
    assert agent.request_durable_response.call_count == 1
    replay = client.post(path, headers=headers(), json=body)
    assert (replay.status_code, replay.json()) == (202, first.json())
    events = manager.store.events(session.session_id)
    assert sum(event["event_type"] == "human_message_applied" for event in events) == 1
    assert "fixture-sensitive" not in json.dumps(events, default=str)


def test_answer_rejects_wrong_owner_version_expiry_terminal_and_missing_ids(web):
    manager, client = web
    session, request = open_request(manager, seed_incident(manager, "answer-conflicts"))
    other = manager.enqueue(seed_incident(manager, "wrong-session"))
    body = {"text": "合成线索", "command_id": "reply-rejected"}
    path = answer_path(session.session_id, request.request_id)
    for endpoint, payload, status, code in (
        (answer_path("missing", request.request_id), body, 404, "session_not_found"),
        (answer_path(session.session_id, "missing"), body, 404, "human_request_not_found"),
        (answer_path(other.session_id, request.request_id), body, 409, "human_request_session_mismatch"),
        (path, body | {"expected_version": 0}, 409, "command_state_version_conflict"),
    ):
        result = client.post(endpoint, headers=headers(), json=payload)
        assert (result.status_code, result.json()["detail"]) == (status, code)

    request.expires_at = utc_now() - timedelta(seconds=1)
    with manager.store.transaction() as db:
        manager.store.put_request(db, request)
    expired = client.post(path, headers=headers(), json=body)
    assert (expired.status_code, expired.json()["detail"]) == (409, "human_request_expired")
    manager.submit(HumanCommand(session_id=session.session_id, actor="test", command_type="cancel"))
    terminal = client.post(path, headers=headers(), json=body)
    assert (terminal.status_code, terminal.json()["detail"]) == (409, "session_terminal")
    assert not manager.store.pending_commands()


def test_answer_while_paused_does_not_resume_until_existing_resume_command(web):
    manager, client = web
    session, request = open_request(manager, seed_incident(manager, "paused"))
    for kind in ("pause", "resume"):
        if kind == "resume":
            answer = client.post(answer_path(session.session_id, request.request_id), headers=headers(), json={
                "command_id": "paused-reply", "text": "已检查流量记录。",
            })
            assert answer.status_code == 202
            manager.recover()
            assert manager.store.get(session.session_id).status == SessionStatus.PAUSED
            assert manager.requests(session.session_id)[0].status == "answered"
        manager.submit(HumanCommand(session_id=session.session_id, actor="test", command_type=kind))
    assert Worker(manager, FixtureAgent()).run_once().status == SessionStatus.COMPLETED
    assert manager.requests(session.session_id)[0].status == "consumed"


def test_write_validation_errors_are_redacted_and_unauthorized_writes_stay_off():
    marker = "fixture-sensitive-do-not-echo"
    start = start_path("missing")
    answer = answer_path("missing", "missing")
    with TestClient(create_app(authorization=auth()), base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        for path, body in (
            (start, {"command_id": "invalid " + marker}),
            (start, {"command_id": "x" * 121, "actor": marker}),
            (answer, {"command_id": "valid", "text": " \t\n", "extra": marker}),
            (answer, {"command_id": "valid", "text": marker * 400}),
            (answer, {"command_id": "valid", "text": marker, "expected_version": True}),
        ):
            result = client.post(path, headers=headers(), json=body)
            assert (result.status_code, result.json()) == (422, {"detail": "invalid_request"})
            assert marker not in result.text

    with TestClient(create_app(authorization=WebAuthorization("")), base_url="http://localhost") as client:
        result = client.post(start, headers=headers(), json={"command_id": "disabled"})
        assert (result.status_code, result.json()) == (503, {"detail": "write_auth_not_configured"})
        preflight = client.options("/api/operator", headers={
            "Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        })
        assert preflight.status_code == 200
