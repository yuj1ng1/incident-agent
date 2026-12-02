"""Validate, execute and publish the two read-only MCP tools."""

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from datetime import datetime, timezone
import json
import logging
import os
from threading import BoundedSemaphore, Thread

from mcp.server import Server, ServerRequestContext
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
    ToolAnnotations,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from clients.prometheus_client import (
    MAX_RANGE_POINTS,
    MAX_RANGE_SECONDS,
    MAX_RANGE_STEP_SECONDS,
    MIN_RANGE_STEP_SECONDS,
    parse_metric_range,
)
from investigation.checkpoint import MAX_TEXT, protect
from services.metric_profiles import METRIC_PROFILES
from services.registry import registry
from tools.health import check_service_health
from tools.metrics import query_metric_range
from web_api.queries import public_text


DEMO_SERVICES = frozenset({"order-service", "order-db"})
MAX_RESULT_BYTES = 32_768
MAX_CONCURRENT_PROBES = 4
LOGGER = logging.getLogger(__name__)


class HealthArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    service: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,62}$", max_length=63)


class MetricRangeArguments(HealthArguments):
    metric: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$", max_length=64)
    start: str = Field(max_length=35, json_schema_extra={"format": "date-time"})
    end: str = Field(max_length=35, json_schema_extra={"format": "date-time"})
    step_seconds: int = Field(ge=MIN_RANGE_STEP_SECONDS, le=MAX_RANGE_STEP_SECONDS)


def _result(payload: dict) -> CallToolResult:
    # Keep the JSON text fallback for clients that only render content blocks.
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=payload,
        is_error=payload["status"] == "error",
    )


def _error(code: str, *, reason: str | None = None) -> CallToolResult:
    payload = {"status": "error", "code": code}
    if reason is not None:
        payload["reason"] = reason
    return _result(payload)


def _public_values(value, short_password: str):
    if isinstance(value, dict):
        return {
            _public_values(key, short_password): _public_values(item, short_password)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_public_values(item, short_password) for item in value]
    if isinstance(value, str):
        # The shared redactor skips matching short environment values.
        if short_password and value == short_password:
            return "[redacted]"
        return public_text(value, limit=MAX_TEXT)
    return value


def _publish(observation: dict) -> CallToolResult:
    if not isinstance(observation, dict) or observation.get("status") not in (
        "ok",
        "no_data",
    ):
        return _error("invalid_backend_result")
    password = os.getenv("ORDER_DB_PASSWORD", "")
    short_password = password if len(password) < 6 else ""
    payload = _public_values(protect(observation), short_password)
    payload["status"] = observation["status"]
    result = _result(payload)
    encoded = result.model_dump_json(by_alias=True).encode("utf-8")
    if len(encoded) > MAX_RESULT_BYTES:
        return _error("output_too_large")
    return result


async def _execute(
    tool: Callable[..., dict],
    arguments: HealthArguments,
    timeout: float,
    slots: BoundedSemaphore,
) -> CallToolResult:
    if not slots.acquire(blocking=False):
        return _error("tool_busy")
    future: Future[CallToolResult] = Future()
    future.set_running_or_notify_cancel()

    def invoke() -> None:
        try:
            result = _publish(tool(**arguments.model_dump()))
        except Exception:
            LOGGER.warning("MCP tool failed: %s", tool.__name__)
            result = _error("tool_failed")
        finally:
            slots.release()
        future.set_result(result)

    # Providers are synchronous. A timed-out call retains its slot until the
    # probe returns. Daemon workers allow the stdio process to exit on EOF.
    try:
        Thread(target=invoke, daemon=True).start()
    except RuntimeError:
        slots.release()
        LOGGER.warning("MCP tool worker could not start")
        return _error("tool_unavailable")
    try:
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout)
    except TimeoutError:
        return _error("timeout")


def _allowed_services() -> frozenset[str]:
    configured = os.getenv("INCIDENT_AGENT_MCP_ALLOWED_SERVICES")
    if configured is None:
        return DEMO_SERVICES
    if not configured.strip():
        return frozenset()
    services = frozenset(part.strip() for part in configured.split(","))
    if not services <= DEMO_SERVICES:
        raise ValueError("invalid MCP service allowlist")
    return services


def _tool_timeout() -> float:
    timeout = float(os.getenv("INCIDENT_AGENT_MCP_TIMEOUT_SECONDS", "10"))
    if not 0.001 <= timeout <= 10:
        raise ValueError("invalid MCP tool timeout")
    return timeout


def create_server() -> Server:
    allowed = _allowed_services()
    timeout = _tool_timeout()
    slots = BoundedSemaphore(MAX_CONCURRENT_PROBES)
    read_only = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
    )
    schemas = {
        "query_metric_range": Tool(
            name="query_metric_range",
            description=(
                "Read one service profile metric over a historical time window. "
                f"Use timezone-aware RFC3339 times, at most {MAX_RANGE_SECONDS // 3600} "
                f"hours and {MAX_RANGE_POINTS} points. Missing samples are not zero."
            ),
            input_schema=MetricRangeArguments.model_json_schema(),
            annotations=read_only,
        ),
        "check_service_health": Tool(
            name="check_service_health",
            description="Read the configured health probe for a Demo service.",
            input_schema=HealthArguments.model_json_schema(),
            annotations=read_only,
        ),
    }

    async def list_tools(
        _context: ServerRequestContext,
        _params: PaginatedRequestParams | None,
    ) -> ListToolsResult:
        return ListToolsResult(tools=list(schemas.values()))

    async def call_tool(
        _context: ServerRequestContext,
        params: CallToolRequestParams,
    ) -> CallToolResult:
        if params.name not in schemas:
            return _error("tool_not_found")
        model = (
            MetricRangeArguments
            if params.name == "query_metric_range"
            else HealthArguments
        )
        try:
            arguments = model.model_validate(params.arguments or {})
        except ValidationError:
            return _error("invalid_arguments")
        service = arguments.service
        profile = registry.get(service)
        if profile is None:
            return _error("unknown_service")
        if service not in allowed:
            return _error("service_not_allowed")
        if isinstance(arguments, MetricRangeArguments):
            if profile.metrics is None:
                return _result({
                    "status": "no_data",
                    "service": service,
                    "reason": "metrics_capability_not_configured",
                })
            if arguments.metric not in METRIC_PROFILES[profile.metrics.profile]:
                return _error("metric_not_supported_by_profile")
            try:
                parse_metric_range(
                    arguments.start,
                    arguments.end,
                    arguments.step_seconds,
                    datetime.now(timezone.utc),
                )
            except ValueError as exc:
                return _error("invalid_arguments", reason=str(exc))
            return await _execute(query_metric_range, arguments, timeout, slots)
        return await _execute(check_service_health, arguments, timeout, slots)

    return Server(
        "incident-agent-readonly",
        version="0.1.0",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
