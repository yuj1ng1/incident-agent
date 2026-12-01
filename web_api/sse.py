"""Controlled Server-Sent Events projection and streaming for persisted sessions."""
import asyncio
from datetime import datetime, timezone
import logging
import math
import time
from typing import Any, Callable

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from investigation.event_cursor import (
    DEFAULT_SETTLE_SECONDS,
    EventCursor,
    EventCursorCapacityError,
    advance_event_cursor,
    decode_event_cursor,
    encode_event_cursor,
)
from investigation.models import SessionStatus, utc_now
from investigation.state import RuntimeErrorBase, RuntimeIntegrityError
from investigation.store import RuntimeStore
from web_api.knowledge_views import extract_runbook_citations_from_records
from web_api.queries import public_text
from web_api.schemas import (
    HumanRequestView,
    SessionStreamError,
    SessionStreamEvent,
    SessionStreamHeartbeat,
    ToolResultSummaryView,
)

logger = logging.getLogger(__name__)

MAX_TOOL_SUMMARIES = 20
MAX_PENDING_HUMAN_REQUESTS = 10

_SAFE_METADATA_KEYS = frozenset(
    {
        "command_id",
        "request_id",
        "status",
        "previous_status",
        "result",
        "reason",
        "category",
        "tool",
        "attempt",
        "phase",
        "checkpoint_id",
        "previous_session_id",
        "new_session_id",
        "budget_group_id",
        "unfinished_phase",
    }
)

_HUMAN_REQUEST_EVENT_TYPES = frozenset(
    {
        "checkpoint_saved",
        "human_request_created",
        "human_request_answered",
        "human_request_expired",
        "human_request_cancelled",
        "human_message_applied",
        "investigation_cancelled",
    }
)

_EVENT_LABELS = {
    "session_created": "已创建调查 Session",
    "session_status_changed": "调查状态变更",
    "investigation_requested": "操作员已发起调查",
    "queued": "调查任务已入队等待执行",
    "worker_claimed": "Worker 已领取调查任务",
    "attempt_started": "已开始新一轮调查尝试",
    "checkpoint_saved": "已持久化调查检查点",
    "human_request_created": "已发起人工信息请求",
    "answer_requested": "人工回复已入队",
    "command_processed": "已处理人工命令",
    "human_request_answered": "已收到人工请求回复",
    "human_request_expired": "人工请求已超时",
    "human_request_cancelled": "人工请求已取消",
    "human_message_received": "已接收人工补充消息",
    "human_message_applied": "已将人工补充线索注入调查上下文",
    "paused": "调查已暂停",
    "resumed": "调查已恢复排队",
    "investigation_cancelled": "调查已取消",
    "tool_rejected": "工具调用被策略拒绝",
    "tool_cache_hit": "复用缓存中的工具证据",
    "tool_budget_rejected": "工具执行额度不足",
    "investigation_reopened": "已重新开启调查",
    "budget_reauthorized": "已重新授权调查预算",
    "worker_claim_lost": "Worker 租约已失效",
    "worker_shutdown_at_safe_point": "Worker 在安全点退出",
    "worker_recovered": "已从中断状态恢复任务",
}


def format_sse_frame(
    event_name: str,
    data_json: str,
    *,
    event_id: str | None = None,
) -> str:
    """Format one WHATWG Server-Sent Events frame without header/line injection."""
    if not event_name or "\r" in event_name or "\n" in event_name:
        raise ValueError("invalid_sse_event_name")
    lines: list[str] = []
    if event_id is not None:
        if "\r" in event_id or "\n" in event_id:
            raise ValueError("invalid_sse_event_id")
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_name}")
    for payload_line in data_json.split("\n"):
        lines.append(f"data: {payload_line}")
    return "\n".join(lines) + "\n\n"


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _sanitize_metadata(raw: Any) -> dict[str, str | int | float | bool | None]:
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, str | int | float | bool | None] = {}
    for key in sorted(_SAFE_METADATA_KEYS):
        if key not in raw:
            continue
        value = raw[key]
        if value is None or isinstance(value, bool):
            cleaned[key] = value
        elif isinstance(value, int):
            cleaned[key] = value
        elif isinstance(value, float):
            if math.isfinite(value):
                cleaned[key] = value
        elif isinstance(value, str):
            cleaned[key] = public_text(value, 200)
    return cleaned


def _summarize_tool_record(record: dict[str, Any]) -> ToolResultSummaryView | None:
    obs_id = record.get("observation_id")
    tool_name = record.get("name")
    if not isinstance(obs_id, str) or not obs_id.strip():
        return None
    if not isinstance(tool_name, str) or not tool_name.strip():
        return None
    result = record.get("result")
    result_dict = result if isinstance(result, dict) else {}
    raw_status = result_dict.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        raw_status = "ok" if record.get("success") else "error"

    service = (
        public_text(result_dict.get("service"), 200)
        if isinstance(result_dict.get("service"), str)
        else None
    )
    metric = (
        public_text(result_dict.get("metric"), 200)
        if isinstance(result_dict.get("metric"), str)
        else None
    )

    detail_text: str
    if tool_name == "query_metrics" and "value" in result_dict:
        detail_text = f"{metric or 'metric'}={result_dict['value']}"
    elif tool_name == "query_logs" and isinstance(result_dict.get("logs"), list):
        detail_text = f"日志返回 {len(result_dict['logs'])} 条"
    elif tool_name == "search_runbooks" and isinstance(result_dict.get("hits"), list):
        detail_text = f"检索命中 {len(result_dict['hits'])} 条手册切片"
    elif isinstance(result_dict.get("reason"), str) and result_dict["reason"].strip():
        detail_text = f"{raw_status}: {result_dict['reason']}"
    elif isinstance(result_dict.get("message"), str) and result_dict["message"].strip():
        detail_text = result_dict["message"]
    else:
        detail_text = raw_status

    observed_at = _parse_datetime(
        record.get("collected_at") or result_dict.get("evaluated_at")
    )
    return ToolResultSummaryView(
        observation_id=public_text(obs_id.strip(), 120),
        tool_name=public_text(tool_name.strip(), 120),
        status=public_text(raw_status.strip(), 64),
        service=service,
        metric=metric,
        summary=public_text(detail_text, 400),
        observed_at=observed_at,
    )


def _project_event_summary(
    event_type: str,
    metadata: dict[str, str | int | float | bool | None],
    tool_summaries: list[ToolResultSummaryView],
) -> str:
    base = _EVENT_LABELS.get(event_type, event_type)
    parts = [base]
    phase = metadata.get("phase")
    if isinstance(phase, str) and phase:
        parts.append(f"阶段={phase}")
    tool = metadata.get("tool")
    if isinstance(tool, str) and tool:
        parts.append(f"工具={tool}")
    reason = metadata.get("reason")
    if isinstance(reason, str) and reason:
        parts.append(f"原因={reason}")
    if tool_summaries:
        parts.append(f"记录观测={len(tool_summaries)}")
    return public_text(" · ".join(parts), 400)


def _project_pending_human_requests(requests: list[Any]) -> list[HumanRequestView]:
    views: list[HumanRequestView] = []
    for item in requests:
        status = getattr(item, "status", None)
        if status != "pending":
            continue
        views.append(
            HumanRequestView(
                request_id=public_text(item.request_id, 120),
                status="pending",
                question=public_text(item.question, 2000),
                created_at=item.created_at,
                expires_at=item.expires_at,
            )
        )
        if len(views) >= MAX_PENDING_HUMAN_REQUESTS:
            break
    return views


def _classify_stream_error(exc: Exception) -> SessionStreamError:
    unavailable = isinstance(exc, (OSError, OperationalError)) or (
        isinstance(exc, RuntimeIntegrityError)
        and str(exc) in {"runtime_schema_not_migrated", "runtime_database_unavailable"}
    )
    detail = "store_unavailable" if unavailable else "store_read_failed"
    return SessionStreamError(detail=detail)


class SessionStreamManager:
    """Manages short-lived read polls and resource cleanup for session SSE streams."""

    def __init__(
        self,
        runtime_url: str | None = None,
        *,
        include_runtime: bool = True,
        poll_interval: float = 0.5,
        heartbeat_interval: float = 15.0,
        settle_seconds: float = DEFAULT_SETTLE_SECONDS,
        max_heartbeats: int | None = None,
        store_factory: Callable[[], Any] | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.runtime_url = runtime_url
        self.include_runtime = include_runtime
        self.poll_interval = max(0.01, float(poll_interval))
        self.heartbeat_interval = max(0.05, float(heartbeat_interval))
        self.settle_seconds = max(0.0, float(settle_seconds))
        self.max_heartbeats = max_heartbeats
        self.store_factory = store_factory
        self.clock = clock
        self._active_count = 0

    @property
    def active_count(self) -> int:
        return self._active_count

    def _open_store(self):
        if self.store_factory is not None:
            return self.store_factory()
        return RuntimeStore(self.runtime_url, read_only=True, pooled=False)

    def _preflight(
        self,
        session_id: str,
        raw_cursor: str | None,
    ) -> tuple[Any, EventCursor, dict[int, datetime]]:
        if not self.include_runtime:
            raise HTTPException(status_code=404, detail="session_not_found")
        try:
            cursor = decode_event_cursor(raw_cursor) if raw_cursor is not None else EventCursor()
        except RuntimeErrorBase:
            raise HTTPException(status_code=422, detail="invalid_event_cursor") from None

        store = self._open_store()
        seen_timestamps = {}
        try:
            with store.read() as db:
                store.get(session_id, db)
                if cursor.seen:
                    seen_timestamps = store.event_timestamps(
                        session_id, cursor.seen, db
                    )
        except RuntimeIntegrityError as exc:
            if str(exc) == "session_not_found":
                raise HTTPException(status_code=404, detail="session_not_found") from None
            raise
        cursor = EventCursor(cursor.floor_seq, tuple(sorted(seen_timestamps)))
        return store, cursor, seen_timestamps

    def _read_snapshot_batch(
        self,
        store,
        session_id: str,
        cursor: EventCursor,
        limit: int,
    ) -> tuple[SessionStatus, str, list[dict], dict | None, list[Any]]:
        with store.read() as db:
            session = store.get(session_id, db)
            rows = store.events_after(
                session_id,
                cursor=cursor,
                limit=limit,
                db=db,
            )
            checkpoint = store.load_checkpoint(session, db) if rows else None
            requests = store.requests(db, session_id) if rows else []
            return session.status, session.service, rows, checkpoint, requests

    def _project_event(
        self,
        row: dict,
        *,
        cursor_token: str,
        session_status: SessionStatus,
        session_service: str,
        checkpoint: dict | None,
        pending_requests: list[HumanRequestView],
    ) -> SessionStreamEvent:
        raw_data = row.get("data") if isinstance(row.get("data"), dict) else {}
        metadata = _sanitize_metadata(raw_data)
        event_type = public_text(str(row.get("event_type", "")), 80) or "event"
        phase = (
            metadata["phase"]
            if isinstance(metadata.get("phase"), str)
            else None
        )

        tool_summaries: list[ToolResultSummaryView] = []
        runbook_citations = []
        if event_type == "checkpoint_saved" and isinstance(checkpoint, dict):
            records = checkpoint.get("records")
            raw_obs = raw_data.get("observations")
            obs_ids = (
                {item for item in raw_obs if isinstance(item, str) and item}
                if isinstance(raw_obs, list)
                else set()
            )
            if isinstance(records, list) and obs_ids:
                for record in records:
                    if not isinstance(record, dict):
                        continue
                    if record.get("observation_id") not in obs_ids:
                        continue
                    summary = _summarize_tool_record(record)
                    if summary is not None:
                        tool_summaries.append(summary)
                        if len(tool_summaries) >= MAX_TOOL_SUMMARIES:
                            break
                runbook_citations = extract_runbook_citations_from_records(
                    records,
                    default_service=session_service,
                    observation_ids=obs_ids,
                )

        attached_requests = (
            pending_requests
            if event_type in _HUMAN_REQUEST_EVENT_TYPES
            else []
        )
        timestamp = _parse_datetime(row.get("timestamp")) or self.clock()
        return SessionStreamEvent(
            event_id=public_text(str(row["event_id"]), 120),
            sequence=int(row["sequence"]),
            cursor=cursor_token,
            session_id=public_text(str(row["session_id"]), 120),
            event_type=event_type,
            timestamp=timestamp,
            actor=public_text(str(row.get("actor", "runtime")), 120) or "runtime",
            summary=_project_event_summary(event_type, metadata, tool_summaries),
            session_status=session_status,
            phase=phase,
            tool_summaries=tool_summaries,
            runbook_citations=runbook_citations,
            pending_human_requests=attached_requests,
            metadata=metadata,
        )

    async def stream_response(
        self,
        *,
        request: Request,
        session_id: str,
        raw_cursor: str | None,
        limit: int,
    ) -> StreamingResponse:
        store, initial_cursor, initial_seen_timestamps = await run_in_threadpool(
            self._preflight,
            session_id,
            raw_cursor,
        )

        async def event_generator():
            cursor = initial_cursor
            seen_timestamps = initial_seen_timestamps
            last_sent_cursor = initial_cursor
            last_heartbeat_at = time.monotonic()
            heartbeats_sent = 0
            last_status: SessionStatus = SessionStatus.QUEUED

            self._active_count += 1
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    polled_at = self.clock()
                    try:
                        (
                            session_status,
                            session_service,
                            rows,
                            checkpoint,
                            requests_list,
                        ) = await run_in_threadpool(
                            self._read_snapshot_batch,
                            store,
                            session_id,
                            cursor,
                            limit,
                        )
                        last_status = session_status
                    except (
                        OSError,
                        SQLAlchemyError,
                        RuntimeErrorBase,
                        ValidationError,
                        ValueError,
                    ) as exc:
                        logger.error(
                            "SSE stream read failed category=%s",
                            type(exc).__name__,
                        )
                        err = _classify_stream_error(exc)
                        yield format_sse_frame("stream_error", err.model_dump_json())
                        break

                    if rows:
                        pending_views = _project_pending_human_requests(requests_list)
                        capacity_reached = False
                        for row in rows:
                            if await request.is_disconnected():
                                return
                            try:
                                cursor, seen_timestamps = advance_event_cursor(
                                    cursor,
                                    [row],
                                    now=polled_at,
                                    settle_seconds=self.settle_seconds,
                                    seen_timestamps=seen_timestamps,
                                    settle_through=row["sequence"],
                                )
                            except EventCursorCapacityError:
                                # Poll again once there is room to acknowledge this event.
                                capacity_reached = True
                                break
                            cursor_token = encode_event_cursor(cursor)
                            projected = self._project_event(
                                row,
                                cursor_token=cursor_token,
                                session_status=session_status,
                                session_service=session_service,
                                checkpoint=checkpoint,
                                pending_requests=pending_views,
                            )
                            last_sent_cursor = cursor
                            yield format_sse_frame(
                                "session_event",
                                projected.model_dump_json(),
                                event_id=cursor_token,
                            )
                            last_heartbeat_at = time.monotonic()
                        if len(rows) >= limit and not capacity_reached:
                            continue
                    elif cursor.seen:
                        # This snapshot has no visible event waiting ahead of the floor.
                        cursor, seen_timestamps = advance_event_cursor(
                            cursor,
                            [],
                            now=polled_at,
                            settle_seconds=self.settle_seconds,
                            seen_timestamps=seen_timestamps,
                        )

                    now_mono = time.monotonic()
                    if now_mono - last_heartbeat_at >= self.heartbeat_interval:
                        if await request.is_disconnected():
                            break
                        cursor_token = (
                            encode_event_cursor(cursor)
                            if cursor.floor_seq > 0 or cursor.seen
                            else None
                        )
                        heartbeat = SessionStreamHeartbeat(
                            server_time=self.clock(),
                            cursor=cursor_token,
                            session_status=last_status,
                        )
                        yield format_sse_frame(
                            "heartbeat",
                            heartbeat.model_dump_json(),
                            event_id=cursor_token if cursor != last_sent_cursor else None,
                        )
                        last_sent_cursor = cursor
                        last_heartbeat_at = now_mono
                        heartbeats_sent += 1
                        if (
                            self.max_heartbeats is not None
                            and heartbeats_sent >= self.max_heartbeats
                        ):
                            break

                    remaining = max(
                        0.0,
                        self.heartbeat_interval - (time.monotonic() - last_heartbeat_at),
                    )
                    sleep_for = min(self.poll_interval, remaining) if remaining > 0 else self.poll_interval
                    await asyncio.sleep(sleep_for)
            except (asyncio.CancelledError, GeneratorExit):
                return
            finally:
                self._active_count = max(0, self._active_count - 1)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
