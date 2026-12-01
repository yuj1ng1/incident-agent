"""Tests for concurrency-safe event cursors, SSE projection, auth, and reconnect."""
import asyncio
from contextlib import aclosing, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import OperationalError

from db import tables
from db.config import dispose_engines
from investigation.checkpoint import valid_chain
from investigation.event_cursor import (
    MAX_CURSOR_BYTES,
    MAX_TRACKED_SEEN,
    EventCursor,
    EventCursorCapacityError,
    advance_event_cursor,
    decode_event_cursor,
    encode_event_cursor,
)
from investigation.models import HumanRequest, InvestigationSession, SessionStatus as S
from investigation.state import RuntimeErrorBase, RuntimeIntegrityError
from runtime_support import SHA, create_runtime, create_session
from web_api.app import create_app
from web_api.auth import WebAuthorization
from web_api.sse import SessionStreamManager, format_sse_frame


def test_sse_frame_keeps_unicode_separators_inside_json_strings():
    payload = json.dumps({"summary": "工具\u2028摘要\u2029已保存"}, ensure_ascii=False)
    wire = format_sse_frame("session_event", payload, event_id="v1:0:1")
    assert wire.split("\n") == ["id: v1:0:1", "event: session_event", f"data: {payload}", "", ""]


def _parse_sse_frames(body: str) -> list[dict]:
    frames: list[dict] = []
    for block in body.strip().split("\n\n"):
        if not block.strip():
            continue
        frame: dict[str, object] = {"id": None, "event": None, "data": None}
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("id: "):
                frame["id"] = line[4:]
            elif line.startswith("event: "):
                frame["event"] = line[7:]
            elif line.startswith("data: "):
                data_lines.append(line[6:])
        if data_lines:
            frame["data"] = json.loads("\n".join(data_lines))
        frames.append(frame)
    return frames


class _FakeRuntimeStore:
    """In-memory RuntimeStore double supporting out-of-order event commits."""

    def __init__(self, session_id: str = "ses-fake-1", service: str = "order-service"):
        now = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)
        self.sessions = {
            session_id: InvestigationSession(
                session_id=session_id,
                incident_id="inc-fake-1",
                alert_fingerprint="fp-fake-1",
                service=service,
                status=S.RUNNING,
                created_at=now,
                updated_at=now,
                queued_at=now,
            )
        }
        self._events: list[dict] = []
        self.checkpoints: dict[str, dict] = {}
        self.human_requests: dict[str, list[HumanRequest]] = {}
        self.fail_on_poll: Exception | None = None
        self.open_reads = 0

    def add_event(
        self,
        *,
        sequence: int,
        session_id: str,
        event_type: str,
        timestamp: datetime,
        actor: str = "worker",
        data: dict | None = None,
    ) -> None:
        self._events.append(
            {
                "sequence": sequence,
                "event_id": f"evt-{sequence}",
                "session_id": session_id,
                "event_type": event_type,
                "timestamp": timestamp.astimezone(timezone.utc).isoformat(),
                "actor": actor,
                "data": dict(data or {}),
            }
        )

    @contextmanager
    def read(self):
        self.open_reads += 1
        try:
            yield self
        finally:
            self.open_reads -= 1

    def get(self, session_id: str, db=None):
        if self.fail_on_poll is not None:
            raise self.fail_on_poll
        session = self.sessions.get(session_id)
        if session is None:
            raise RuntimeIntegrityError("session_not_found")
        return session

    def events_after(
        self,
        session_id: str,
        *,
        cursor: EventCursor | None = None,
        limit: int = 50,
        db=None,
    ) -> list[dict]:
        if not 1 <= limit <= 100:
            raise RuntimeErrorBase("event_limit_invalid")
        if self.fail_on_poll is not None:
            raise self.fail_on_poll
        self.get(session_id, db)
        active = cursor or EventCursor()
        seen = set(active.seen)
        matching = [
            row
            for row in self._events
            if row["session_id"] == session_id
            and row["sequence"] > active.floor_seq
            and row["sequence"] not in seen
        ]
        matching.sort(key=lambda row: row["sequence"])
        return matching[:limit]

    def event_timestamps(self, session_id, sequences, db):
        return {
            row["sequence"]: row["timestamp"]
            for row in self._events
            if row["session_id"] == session_id and row["sequence"] in sequences
        }

    def load_checkpoint(self, session: InvestigationSession, db=None) -> dict:
        return self.checkpoints.get(
            session.session_id,
            {"schema_version": 1, "phase": "ready", "records": [], "messages": [], "trace": []},
        )

    def requests(self, db=None, session_id: str | None = None) -> list[HumanRequest]:
        if session_id is not None:
            return list(self.human_requests.get(session_id, []))
        return [req for items in self.human_requests.values() for req in items]


def test_event_cursor_encode_decode_ranges_and_integer_compat():
    empty = EventCursor()
    assert encode_event_cursor(empty) == "v1:0:"
    assert decode_event_cursor("v1:0:") == empty
    assert decode_event_cursor("42") == EventCursor(floor_seq=42, seen=())

    cursor = EventCursor(floor_seq=10, seen=(11, 12, 13, 15, 20, 21))
    token = encode_event_cursor(cursor)
    assert token == "v1:10:11-13,15,20-21"
    assert decode_event_cursor(token) == cursor


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "v2:0:",
        "v1:-1:",
        "v1:0:5,3",
        "v1:10:10",
        "v1:10:9",
        "v1:0:5-5",
        "v1:0:6-4",
        "v1:0:1,,2",
        "v1:0:abc",
        "v1:0:1\n2",
        "v1:0:1-513",
        "v1:0:中文",
        "v1:0:" + "1," * 1100 + "9999",
    ],
)
def test_event_cursor_rejects_invalid_inputs(raw):
    with pytest.raises(RuntimeErrorBase, match="invalid_event_cursor"):
        decode_event_cursor(raw)


def test_event_cursor_settlement_window_preserves_unsettled_gaps_and_bounds_seen():
    t0 = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)
    cursor = EventCursor()
    ts_map = {}

    # Event 11 arrives inside the 30s settle window; floor_seq stays 0.
    cursor, ts_map = advance_event_cursor(
        cursor,
        [{"sequence": 11, "timestamp": t0 - timedelta(seconds=5)}],
        now=t0,
        settle_seconds=30.0,
        seen_timestamps=ts_map,
    )
    assert cursor == EventCursor(floor_seq=0, seen=(11,))

    # Out-of-order late commit seq=10 arrives 40s after t0 -> wait, simulate older ts.
    cursor, ts_map = advance_event_cursor(
        cursor,
        [{"sequence": 10, "timestamp": t0 - timedelta(seconds=45)}],
        now=t0,
        settle_seconds=30.0,
        seen_timestamps=ts_map,
    )
    # 10 is settled while 11 stays in seen.
    assert cursor == EventCursor(floor_seq=10, seen=(11,))

    # Once clock moves past 11's settle window, 11 folds into floor_seq cleanly.
    cursor, ts_map = advance_event_cursor(
        cursor,
        [],
        now=t0 + timedelta(seconds=40),
        settle_seconds=30.0,
        seen_timestamps=ts_map,
    )
    assert cursor == EventCursor(floor_seq=11, seen=())

    # Gap with older item after newer item: 12 is fresh, 13 is older -> stops at 12.
    cursor, ts_map = advance_event_cursor(
        EventCursor(floor_seq=11),
        [
            {"sequence": 12, "timestamp": t0},
            {"sequence": 13, "timestamp": t0 - timedelta(seconds=40)},
        ],
        now=t0,
        settle_seconds=30.0,
    )
    assert cursor == EventCursor(floor_seq=11, seen=(12, 13))

    # A full unsettled cursor can still be resumed. Overflow must keep its floor.
    flood = [
        {"sequence": idx, "timestamp": t0}
        for idx in range(1, MAX_TRACKED_SEEN + 2)
    ]
    bounded_cursor, timestamps = advance_event_cursor(
        EventCursor(),
        flood[:-1],
        now=t0,
        settle_seconds=30.0,
    )
    assert bounded_cursor.floor_seq == 0
    assert len(bounded_cursor.seen) == MAX_TRACKED_SEEN
    assert len(encode_event_cursor(bounded_cursor).encode("utf-8")) <= MAX_CURSOR_BYTES
    with pytest.raises(EventCursorCapacityError):
        advance_event_cursor(
            bounded_cursor,
            flood[-1:],
            now=t0,
            seen_timestamps=timestamps,
        )

    # Sparse, large sequences can exhaust the wire limit before the entry cap.
    sparse = [
        {"sequence": 10**18 + 2 * offset, "timestamp": t0}
        for offset in range(MAX_CURSOR_BYTES // 20 + 1)
    ]
    with pytest.raises(EventCursorCapacityError):
        advance_event_cursor(EventCursor(), sparse, now=t0)

    # With a nearly full token, folding part of a range can increase its byte size.
    large = 10**18
    nearly_full = EventCursor(seen=(
        large, large + 1, large + 2,
        *(large + 4 + 2 * offset for offset in range(100)),
    ))
    postponed, _ = advance_event_cursor(
        nearly_full,
        [],
        now=t0,
        seen_timestamps={large: t0 - timedelta(seconds=40)},
    )
    assert postponed == nearly_full

    # Earlier delivery is still in progress below the previously seen sequence.
    partial, _ = advance_event_cursor(
        EventCursor(seen=(14,)),
        [{"sequence": 10, "timestamp": t0}],
        now=t0 + timedelta(seconds=45),
        seen_timestamps={14: t0},
        settle_through=10,
    )
    assert partial == EventCursor(floor_seq=10, seen=(14,))


def test_sse_endpoint_errors_404_422_and_include_runtime_false():
    fake = _FakeRuntimeStore("ses-1")
    app = create_app(sse_store_factory=lambda: fake, sse_heartbeat_interval=0.05, sse_max_heartbeats=1)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/sessions/missing/events").status_code == 404
        assert client.get("/api/sessions/ses-1/events?cursor=bad_cursor").status_code == 422
        assert (
            client.get(
                "/api/sessions/ses-1/events",
                headers={"Last-Event-ID": "v2:0:"},
            ).status_code
            == 422
        )
        assert client.get("/api/sessions/ses-1/events?limit=0").status_code == 422
        assert client.get("/api/sessions/ses-1/events?limit=101").status_code == 422

    disabled_app = create_app(include_runtime=False, sse_store_factory=lambda: fake)
    with TestClient(disabled_app, base_url="http://127.0.0.1") as disabled_client:
        assert disabled_client.get("/api/sessions/ses-1/events").status_code == 404


def test_sse_authorization_and_cors_headers():
    token = "stage3-sse-valid-local-token-0123456789"
    digest = hashlib.sha256(token.encode()).hexdigest()
    auth = WebAuthorization(
        json.dumps([{"actor": "alice", "token_sha256": digest, "permissions": ["approve"]}])
    )
    fake = _FakeRuntimeStore("ses-auth")
    app = create_app(
        authorization=auth,
        sse_store_factory=lambda: fake,
        sse_poll_interval=0.01,
        sse_heartbeat_interval=0.05,
        sse_max_heartbeats=1,
    )
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        # Read-only policy without auth header remains open.
        assert client.get("/api/sessions/ses-auth/events").status_code == 200
        # Valid bearer token from trusted local origin succeeds.
        ok = client.get(
            "/api/sessions/ses-auth/events",
            headers={
                "Origin": "http://127.0.0.1:5173",
                "Authorization": f"Bearer {token}",
            },
        )
        assert ok.status_code == 200
        assert ok.headers["content-type"].startswith("text/event-stream")
        # Bad token rejected with 401.
        bad = client.get(
            "/api/sessions/ses-auth/events",
            headers={"Authorization": "Bearer wrong-token-value-1234567890123456"},
        )
        assert bad.status_code == 401
        # Untrusted origin with bearer header rejected with 403.
        evil = client.get(
            "/api/sessions/ses-auth/events",
            headers={
                "Origin": "https://evil.example",
                "Authorization": f"Bearer {token}",
            },
        )
        assert evil.status_code == 403
        # CORS preflight permits Last-Event-ID.
        preflight = client.options(
            "/api/sessions/ses-auth/events",
            headers={
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization,last-event-id",
            },
        )
        assert preflight.status_code == 200
        assert "Last-Event-ID" in preflight.headers.get("access-control-allow-headers", "")


def test_sse_projects_tool_summaries_citations_pending_requests_and_redacts_secrets():
    now = datetime.now(timezone.utc)
    fake = _FakeRuntimeStore("ses-proj")
    fake.checkpoints["ses-proj"] = {
        "schema_version": 1,
        "phase": "investigating",
        "records": [
            {
                "observation_id": "obs-metrics",
                "name": "query_metrics",
                "success": True,
                "collected_at": now.isoformat(),
                "result": {
                    "status": "ok",
                    "service": "order-service",
                    "metric": "http_5xx_rate",
                    "value": 0.95,
                    "secret_note": "sk-proj1234567890secret",
                },
            },
            {
                "observation_id": "obs-runbook",
                "name": "search_runbooks",
                "success": True,
                "collected_at": now.isoformat(),
                "result": {
                    "status": "ok",
                    "service": "order-service",
                    "hits": [
                        {
                            "document_id": "order-service-high-http-5xx",
                            "version_id": "ver-123",
                            "chunk_id": "chk-1",
                            "service": "order-service",
                            "title": "订单服务 5xx 排查",
                            "heading_path": "# 根因排查",
                            "start_line": 10,
                            "end_line": 22,
                            "citation": "order-service-high-http-5xx@ver-123#L10-L22",
                            "snippet": "检查 password=dbsecret_plain_value 环境变量",
                            "score": 0.91,
                        }
                    ],
                },
            },
        ],
        "messages": [],
        "trace": [],
    }
    fake.human_requests["ses-proj"] = [
        HumanRequest(
            request_id="req-1",
            session_id="ses-proj",
            question="请确认是否发布过 token=secret_token_999",
            created_at=now,
            expires_at=now + timedelta(minutes=10),
        )
    ]
    fake.add_event(
        sequence=1,
        session_id="ses-proj",
        event_type="checkpoint_saved",
        timestamp=now,
        actor="worker-1",
        data={
            "phase": "investigating",
            "checkpoint_id": "cp-1",
            "observations": ["obs-metrics", "obs-runbook"],
            "reason": "Bearer topsecret_bearer_token_abc",
            "raw_prompt_dump": "MUST_NOT_LEAK_UNALLOWLISTED_FIELD",
        },
    )
    fake.add_event(
        sequence=2,
        session_id="ses-proj",
        event_type="human_request_created",
        timestamp=now + timedelta(seconds=1),
        data={"request_id": "req-1"},
    )

    app = create_app(
        sse_store_factory=lambda: fake,
        sse_poll_interval=0.01,
        sse_heartbeat_interval=0.05,
        sse_max_heartbeats=1,
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.get("/api/sessions/ses-proj/events")

    assert response.status_code == 200
    frames = _parse_sse_frames(response.text)
    events = [f for f in frames if f["event"] == "session_event"]
    heartbeats = [f for f in frames if f["event"] == "heartbeat"]
    assert len(events) == 2
    assert len(heartbeats) == 1

    first = events[0]["data"]
    assert events[0]["id"] == first["cursor"]
    assert first["sequence"] == 1
    assert [t["tool_name"] for t in first["tool_summaries"]] == ["query_metrics", "search_runbooks"]
    assert first["runbook_citations"][0]["citation"] == "order-service-high-http-5xx@ver-123#L10-L22"
    assert "raw_prompt_dump" not in first["metadata"]
    assert len(first["pending_human_requests"]) == 1
    for leaked in (
        "sk-proj1234567890secret",
        "dbsecret_plain_value",
        "secret_token_999",
        "topsecret_bearer_token_abc",
        "MUST_NOT_LEAK_UNALLOWLISTED_FIELD",
    ):
        assert leaked not in response.text
    assert fake.open_reads == 0
    assert app.state.sse_streams.active_count == 0


def test_sse_reconnect_with_last_event_id_recovers_out_of_order_commit_without_duplicates():
    now = datetime.now(timezone.utc)
    fake = _FakeRuntimeStore("ses-ooo")
    # Sequence 2 commits before sequence 1 commits.
    fake.add_event(
        sequence=2,
        session_id="ses-ooo",
        event_type="queued",
        timestamp=now,
        data={},
    )
    app = create_app(
        sse_store_factory=lambda: fake,
        sse_poll_interval=0.01,
        sse_heartbeat_interval=0.04,
        sse_max_heartbeats=1,
    )
    with TestClient(app, base_url="http://127.0.0.1") as client:
        resp1 = client.get("/api/sessions/ses-ooo/events")
        frames1 = [f for f in _parse_sse_frames(resp1.text) if f["event"] == "session_event"]
        assert [f["data"]["sequence"] for f in frames1] == [2]
        last_id = frames1[-1]["id"]

        # Sequence 1 finally commits (smaller ID) together with sequence 3.
        fake.add_event(
            sequence=1,
            session_id="ses-ooo",
            event_type="session_created",
            timestamp=now - timedelta(seconds=2),
            data={},
        )
        fake.add_event(
            sequence=3,
            session_id="ses-ooo",
            event_type="worker_claimed",
            timestamp=now + timedelta(seconds=1),
            data={},
        )

        resp2 = client.get(
            "/api/sessions/ses-ooo/events",
            headers={"Last-Event-ID": str(last_id)},
        )
        frames2 = [f for f in _parse_sse_frames(resp2.text) if f["event"] == "session_event"]
        assert [f["data"]["sequence"] for f in frames2] == [1, 3]
        assert app.state.sse_streams.active_count == 0


def test_sse_disconnect_and_store_error_release_resources_cleanly():
    now = datetime.now(timezone.utc)
    fake = _FakeRuntimeStore("ses-release")
    fake.add_event(sequence=1, session_id="ses-release", event_type="queued", timestamp=now)
    manager = SessionStreamManager(
        poll_interval=0.2,
        heartbeat_interval=10.0,
        store_factory=lambda: fake,
    )

    async def _exercise():
        disconnect_flags = [False, False, True]

        async def _is_disconnected():
            return disconnect_flags.pop(0) if disconnect_flags else True

        request = SimpleNamespace(is_disconnected=_is_disconnected)
        response = await manager.stream_response(
            request=request,
            session_id="ses-release",
            raw_cursor=None,
            limit=50,
        )
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk)
        assert len(chunks) == 1
        assert manager.active_count == 0
        assert fake.open_reads == 0

    asyncio.run(_exercise())

    # Simulate polling DB error with secret-bearing message -> controlled stream_error only.
    fake.fail_on_poll = OperationalError("SELECT 1", {}, Exception("password=db_secret_leak"))
    app = create_app(
        sse_store_factory=lambda: fake,
        sse_poll_interval=0.01,
        sse_heartbeat_interval=0.05,
        sse_max_heartbeats=1,
    )
    # Bypass preflight failure by failing only after preflight succeeds.
    calls = {"n": 0}
    orig_get = fake.get

    def _fail_second_get(session_id, db=None):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise OperationalError("SELECT 1", {}, Exception("password=db_secret_leak"))
        fake.fail_on_poll = None
        return orig_get(session_id, db)

    fake.fail_on_poll = None
    fake.get = _fail_second_get
    with TestClient(app, base_url="http://127.0.0.1") as client:
        err_resp = client.get("/api/sessions/ses-release/events")
    assert err_resp.status_code == 200
    err_frames = _parse_sse_frames(err_resp.text)
    assert err_frames == [
        {"id": None, "event": "stream_error", "data": {"detail": "store_unavailable"}}
    ]
    assert "db_secret_leak" not in err_resp.text
    assert app.state.sse_streams.active_count == 0


class TestMySQLConcurrentEventCursor:
    """Real MySQL 8.4 concurrency tests for out-of-order InnoDB commits and SSE reconnect."""

    def test_mysql_late_committed_smaller_sequence_is_recovered_without_duplicates(self, tmp_path):
        base_time = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)
        manager = create_runtime(tmp_path, clock=lambda: base_time - timedelta(minutes=1))
        session = create_session(manager)
        store = manager.store
        seed = store.events_after(session.session_id)
        start_cursor = EventCursor(floor_seq=seed[-1]["sequence"])

        # Open two independent MySQL connections so Tx1 inserts first (getting s1)
        # while Tx2 inserts second (getting s2 > s1) and commits BEFORE Tx1 commits.
        conn1 = store.engine.connect()
        conn2 = store.engine.connect()
        try:
            tx1 = conn1.begin()
            tx2 = conn2.begin()

            conn1.execute(
                tables.investigation_events.insert().values(
                    event_id="evt-tx1-early-seq",
                    session_id=session.session_id,
                    event_type="attempt_started",
                    timestamp=(base_time - timedelta(seconds=5)).replace(tzinfo=None),
                    actor="worker-1",
                    data=json.dumps({"attempt": 1}),
                )
            )
            seq1 = conn1.execute(
                tables.investigation_events.select()
                .with_only_columns(tables.investigation_events.c.sequence)
                .where(tables.investigation_events.c.event_id == "evt-tx1-early-seq")
            ).scalar_one()

            conn2.execute(
                tables.investigation_events.insert().values(
                    event_id="evt-tx2-late-seq",
                    session_id=session.session_id,
                    event_type="checkpoint_saved",
                    timestamp=base_time.replace(tzinfo=None),
                    actor="worker-2",
                    data=json.dumps({"phase": "investigating"}),
                )
            )
            seq2 = conn2.execute(
                tables.investigation_events.select()
                .with_only_columns(tables.investigation_events.c.sequence)
                .where(tables.investigation_events.c.event_id == "evt-tx2-late-seq")
            ).scalar_one()
            assert seq1 < seq2

            # Tx2 commits while Tx1 is still uncommitted.
            tx2.commit()

            first_batch = store.events_after(session.session_id, cursor=start_cursor)
            assert [row["event_id"] for row in first_batch] == ["evt-tx2-late-seq"]

            cursor, ts_map = advance_event_cursor(
                start_cursor,
                first_batch,
                now=base_time + timedelta(seconds=1),
                settle_seconds=30.0,
            )
            assert cursor == EventCursor(floor_seq=start_cursor.floor_seq, seen=(seq2,))
            encoded = encode_event_cursor(cursor)

            # Now Tx1 commits its smaller sequence number.
            tx1.commit()

            # Reconnect using decoded cursor -> recovers evt-tx1-early-seq, zero duplicate seq2!
            resumed_cursor = decode_event_cursor(encoded)
            second_batch = store.events_after(session.session_id, cursor=resumed_cursor, limit=50)
            assert [row["event_id"] for row in second_batch] == ["evt-tx1-early-seq"]

            # After settle window passes, floor_seq advances past seq2 and clears seen.
            settled_cursor, _ = advance_event_cursor(
                cursor,
                second_batch,
                now=base_time + timedelta(seconds=45),
                settle_seconds=30.0,
                seen_timestamps=ts_map,
            )
            assert settled_cursor == EventCursor(floor_seq=seq2)
            assert store.events_after(session.session_id, cursor=settled_cursor) == []
        finally:
            conn1.close()
            conn2.close()

    def test_mysql_cross_session_interleaved_sequences_and_sse_reconnect(self, tmp_path):
        manager = create_runtime(tmp_path)
        s1 = create_session(manager)
        with manager.store.transaction() as db:
            # Create a second session on another incident to interleave sequence IDs.
            second = InvestigationSession(
                session_id="ses-mysql-other",
                incident_id="inc-mysql-other",
                alert_fingerprint="fp-mysql-other",
                service="order-service",
                status=S.QUEUED,
                created_at=manager.store.clock(),
                updated_at=manager.store.clock(),
                queued_at=manager.store.clock(),
            )
            manager.store.insert(second, db)
            manager.store.event(db, s1.session_id, "paused", "alice", reason="manual")
            manager.store.event(db, second.session_id, "queued", "monitor")
            manager.store.event(db, s1.session_id, "resumed", "alice")
        expected_first = manager.store.events_after(s1.session_id)
        assert expected_first[-1]["sequence"] > expected_first[-2]["sequence"] + 1

        app = create_app(
            incident_url=manager.incident_store.database_url,
            runtime_url=manager.store.database_url,
            sse_poll_interval=0.02,
            sse_heartbeat_interval=0.05,
            sse_max_heartbeats=1,
        )
        with TestClient(app, base_url="http://127.0.0.1") as client:
            first_resp = client.get(f"/api/sessions/{s1.session_id}/events?limit=2")
            first_resp.raise_for_status()
            first_events = [
                f for f in _parse_sse_frames(first_resp.text) if f["event"] == "session_event"
            ]
            assert [f["data"]["event_id"] for f in first_events] == [
                row["event_id"] for row in expected_first
            ]
            assert all(f["data"]["session_id"] == s1.session_id for f in first_events)
            last_id = first_events[1]["id"]

            with manager.store.transaction() as db:
                manager.store.event(db, s1.session_id, "attempt_started", "worker", attempt=1)

            second_resp = client.get(
                f"/api/sessions/{s1.session_id}/events",
                headers={"Last-Event-ID": str(last_id)},
            )
            second_resp.raise_for_status()
            second_events = [
                f for f in _parse_sse_frames(second_resp.text) if f["event"] == "session_event"
            ]
            expected_tail = manager.store.events_after(s1.session_id)[2:]
            assert [f["data"]["event_id"] for f in second_events] == [
                row["event_id"] for row in expected_tail
            ]
            assert second_events[-1]["data"]["event_type"] == "attempt_started"
            seen_ids = {f["data"]["event_id"] for f in first_events[:2]}
            assert seen_ids.isdisjoint({f["data"]["event_id"] for f in second_events})

    def test_mysql_burst_keeps_uncommitted_event_reachable(self, tmp_path):
        now = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)
        runtime = create_runtime(tmp_path, clock=lambda: now)
        session = create_session(runtime)
        store = runtime.store
        seed_seq = store.events_after(session.session_id)[-1]["sequence"]
        app = create_app(
            runtime_url=store.database_url,
            sse_poll_interval=0.01,
            sse_heartbeat_interval=0.05,
            sse_max_heartbeats=1,
        )
        app.state.sse_streams.clock = lambda: now
        path = f"/api/sessions/{session.session_id}/events"

        with store.engine.begin() as pending:
            store.event(pending, session.session_id, "paused")
            with store.transaction() as committed:
                for _ in range(MAX_TRACKED_SEEN + 1):
                    store.event(committed, session.session_id, "resumed")
            with TestClient(app, base_url="http://127.0.0.1") as client:
                response = client.get(path, params={"cursor": seed_seq, "limit": 100})
                response.raise_for_status()
            first = [
                frame for frame in _parse_sse_frames(response.text)
                if frame["event"] == "session_event"
            ]
            assert len(first) == MAX_TRACKED_SEEN
            last_id = first[-1]["id"]
            assert decode_event_cursor(last_id).floor_seq == seed_seq

        now += timedelta(seconds=45)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            response = client.get(path, headers={"Last-Event-ID": last_id})
            response.raise_for_status()
        frames = _parse_sse_frames(response.text)
        resumed = [frame["data"] for frame in frames if frame["event"] == "session_event"]
        assert [event["event_type"] for event in resumed] == ["paused", "resumed"]
        first_ids = {frame["data"]["event_id"] for frame in first}
        assert len(first_ids) == MAX_TRACKED_SEEN
        assert first_ids.isdisjoint(event["event_id"] for event in resumed)
        assert decode_event_cursor(frames[-1]["data"]["cursor"]) == EventCursor(
            floor_seq=resumed[-1]["sequence"]
        )

    def test_mysql_stream_closes_connections_between_polls_and_on_disconnect(self, tmp_path):
        runtime = create_runtime(tmp_path)
        session = create_session(runtime)
        dispose_engines()
        manager = SessionStreamManager(
            runtime_url=runtime.store.database_url,
            poll_interval=0.01,
            heartbeat_interval=0.05,
        )

        def assert_no_stream_connection():
            with runtime.store.engine.connect() as observer:
                assert observer.exec_driver_sql(
                    "SELECT COUNT(*) FROM information_schema.PROCESSLIST "
                    "WHERE DB = DATABASE() AND ID <> CONNECTION_ID()"
                ).scalar_one() == 0

        async def exercise():
            async def connected():
                return False

            response = await manager.stream_response(
                request=SimpleNamespace(is_disconnected=connected),
                session_id=session.session_id,
                raw_cursor=None,
                limit=1,
            )
            async with aclosing(response.body_iterator) as stream:
                async for chunk in stream:
                    if _parse_sse_frames(chunk)[0]["event"] == "heartbeat":
                        break
                assert manager.active_count == 1
                assert_no_stream_connection()
            assert manager.active_count == 0
            assert_no_stream_connection()

        asyncio.run(exercise())
