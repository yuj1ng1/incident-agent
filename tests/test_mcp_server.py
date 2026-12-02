"""Exercise real MCP stdio sessions against local, deterministic backends."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import repeat
import json
from pathlib import Path
import subprocess
import sys
from threading import BoundedSemaphore, Event, Thread
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from mcp_server.server import MAX_RESULT_BYTES, HealthArguments, _execute


ROOT = Path(__file__).resolve().parents[1]
CLIENT_TIMEOUT_SECONDS = 30
METRIC = "query_metric_range"
HEALTH = "check_service_health"
WINDOW = {
    "service": "order-service",
    "metric": "http_5xx_rate",
    "start": "2025-01-01T00:00:00Z",
    "end": "2025-01-01T00:00:30+00:00",
    "step_seconds": 15,
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def demo_backend():
    backend = SimpleNamespace(
        requests=[],
        health_replies=repeat((0, {"health": "ok", "message": "正常"})),
        no_samples=False,
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            request = urlsplit(self.path)
            query = parse_qs(request.query)
            backend.requests.append((request.path, query))
            if request.path == "/health":
                delay, payload = next(backend.health_replies)
                time.sleep(delay)
            elif request.path == "/api/v1/query_range":
                expression = query["query"][0]
                start = datetime.fromisoformat(query["start"][0]).timestamp()
                sample = "1" if "pg_up" in expression else "0.25"
                payload = {
                    "status": "success",
                    "data": {
                        "resultType": "matrix",
                        "result": [] if backend.no_samples else [
                            {"metric": {}, "values": [[start, sample]]},
                        ],
                    },
                }
            else:
                self.send_error(404)
                return
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except ConnectionError:
                pass  # The timeout test may close the client first.

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        backend.url = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield backend
        finally:
            server.shutdown()
            thread.join()


@asynccontextmanager
async def mcp_session(backend, extra_env=None):
    env = {
        "INCIDENT_AGENT_ORDER_URL": backend.url,
        "INCIDENT_AGENT_ORDER_RECOVERY_URL": backend.url,
        "INCIDENT_AGENT_PROMETHEUS_URL": backend.url,
        "ORDER_DB_PASSWORD": "",
        "NO_PROXY": "127.0.0.1",
        **(extra_env or {}),
    }
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "mcp_server"],
        cwd=ROOT,
        env=env,
    )
    stream_errors = []

    async def handle_message(message):
        if isinstance(message, Exception):
            stream_errors.append(message)

    async with stdio_client(parameters) as (read, write):
        async with ClientSession(
            read,
            write,
            read_timeout_seconds=CLIENT_TIMEOUT_SECONDS,
            message_handler=handle_message,
        ) as session:
            initialized = await session.initialize()
            assert initialized.server_info.name == "incident-agent-readonly"
            yield session
    assert not stream_errors


def payload(result):
    encoded = result.model_dump_json(by_alias=True).encode("utf-8")
    assert len(encoded) <= MAX_RESULT_BYTES
    structured = result.structured_content
    assert json.loads(result.content[0].text) == structured
    assert result.is_error == (structured["status"] == "error")
    return structured


@pytest.mark.anyio
async def test_stdio_lists_only_strict_read_only_tools_and_calls_both(
    demo_backend,
    tmp_path,
):
    log = tmp_path / "operator.log"
    env = {"INCIDENT_AGENT_LOG_PATH": str(log)}
    async with mcp_session(demo_backend, env) as session:
        listed = await session.list_tools()
        tools = {item.name: item for item in listed.tools}
        assert len(listed.tools) == 2
        assert set(tools) == {METRIC, HEALTH}
        for name, fields in ((METRIC, set(WINDOW)), (HEALTH, {"service"})):
            tool = tools[name]
            assert tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
            assert tool.annotations.idempotent_hint is True
            assert tool.input_schema["additionalProperties"] is False
            assert set(tool.input_schema["properties"]) == fields
            assert set(tool.input_schema["required"]) == fields
        step = tools[METRIC].input_schema["properties"]["step_seconds"]
        assert (step["type"], step["minimum"], step["maximum"]) == ("integer", 15, 300)

        health = payload(await session.call_tool(HEALTH, {"service": "order-service"}))
        assert health == {
            "status": "ok",
            "service": "order-service",
            "health": "ok",
            "http_status": 200,
            "message": "正常",
        }
        for service, metric, value in (
            ("order-service", "http_5xx_rate", 0.25),
            ("order-db", "postgres_up", 1.0),
        ):
            observed = payload(await session.call_tool(
                METRIC, WINDOW | {"service": service, "metric": metric},
            ))
            assert observed["status"] == "ok"
            assert observed["service"] == service
            assert observed["sample_count"] == 1
            assert observed["samples"][0]["value"] == value
            assert observed["missing_point_count"] == 2
            assert observed["use_for_current_state"] is False
    assert not log.exists()


@pytest.mark.anyio
async def test_stdio_no_data_keeps_missing_observations(demo_backend):
    demo_backend.no_samples = True
    demo_backend.health_replies = repeat((0, []))
    async with mcp_session(demo_backend) as session:
        metric = payload(await session.call_tool(METRIC, WINDOW))
        assert metric["status"] == "no_data"
        assert metric["reason"] == "no_samples_in_metric_range"
        assert metric["samples"] == []
        for service, reason in (
            ("order-service", "invalid_health_response"),
            ("order-db", "database_credentials_not_configured"),
        ):
            health = payload(await session.call_tool(HEALTH, {"service": service}))
            assert health["status"] == "no_data"
            assert health["reason"] == reason
            assert "health" not in health


@pytest.mark.anyio
async def test_stdio_rejects_out_of_scope_services_and_invalid_arguments(demo_backend):
    async with mcp_session(demo_backend) as session:
        await session.list_tools()
        for service, code in (
            ("inventory-service", "service_not_allowed"),
            ("unknown-service", "unknown_service"),
            ("", "invalid_arguments"),
            (" ", "invalid_arguments"),
            ("order/service", "invalid_arguments"),
            (demo_backend.url, "invalid_arguments"),
        ):
            for tool, arguments in ((HEALTH, {}), (METRIC, WINDOW)):
                denied = payload(await session.call_tool(
                    tool, arguments | {"service": service},
                ))
                assert denied == {"status": "error", "code": code}

        for overrides, code, reason in (
            ({"metric": "up{}"}, "invalid_arguments", None),
            ({"metric": "postgres_up"}, "metric_not_supported_by_profile", None),
            ({"query": "up"}, "invalid_arguments", None),
            ({"start": "2025-01-01T00:00:00"}, "invalid_arguments",
             "invalid_metric_range_time_format"),
            ({"start": "2025-01-01T00:00:00-00:00"}, "invalid_arguments",
             "invalid_metric_range_time_format"),
            ({"end": "9999-01-01T00:00:00Z"}, "invalid_arguments",
             "metric_range_in_future"),
            ({"end": "2025-01-01T06:00:01Z"}, "invalid_arguments",
             "metric_range_exceeds_6_hours"),
            ({"end": "2025-01-01T00:30:00Z"}, "invalid_arguments",
             "metric_range_point_limit_exceeded"),
            ({"step_seconds": 14}, "invalid_arguments", None),
            ({"step_seconds": 301}, "invalid_arguments", None),
            ({"step_seconds": 15.0}, "invalid_arguments", None),
            ({"step_seconds": True}, "invalid_arguments", None),
        ):
            denied = payload(await session.call_tool(METRIC, WINDOW | overrides))
            assert denied["code"] == code
            assert denied.get("reason") == reason
        denied = payload(await session.call_tool(
            HEALTH, {"service": "order-service", "url": demo_backend.url},
        ))
        assert denied["code"] == "invalid_arguments"
        missing = payload(await session.call_tool("search_runbooks", {}))
        assert missing["code"] == "tool_not_found"
    assert not demo_backend.requests


@pytest.mark.anyio
@pytest.mark.parametrize("allowlist", ["order-db", ""])
async def test_stdio_allowlist_can_only_narrow(demo_backend, allowlist):
    async with mcp_session(
        demo_backend, {"INCIDENT_AGENT_MCP_ALLOWED_SERVICES": allowlist},
    ) as session:
        denied = payload(await session.call_tool(HEALTH, {"service": "order-service"}))
        assert denied["code"] == "service_not_allowed"
        database = payload(await session.call_tool(HEALTH, {"service": "order-db"}))
        assert database["status"] == ("no_data" if allowlist else "error")
    assert not demo_backend.requests


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("INCIDENT_AGENT_MCP_ALLOWED_SERVICES", "order-db,inventory-service"),
        ("INCIDENT_AGENT_MCP_TIMEOUT_SECONDS", "inf"),
    ],
)
def test_invalid_startup_config_fails_without_stdout(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    child = subprocess.run(
        [sys.executable, "-B", "-m", "mcp_server"],
        cwd=ROOT,
        input=b"",
        capture_output=True,
        timeout=CLIENT_TIMEOUT_SECONDS,
        check=False,
    )
    assert child.returncode == 1
    assert child.stdout == b""
    assert b"MCP server failed" in child.stderr


@pytest.mark.anyio
async def test_stdio_timeout_keeps_session_available(demo_backend):
    demo_backend.health_replies = iter([
        (1, {"health": "ok", "message": "late response"}),
        (0, {"health": "ok", "message": "next response"}),
    ])
    async with mcp_session(
        demo_backend, {"INCIDENT_AGENT_MCP_TIMEOUT_SECONDS": "0.3"},
    ) as session:
        arguments = {"service": "order-service"}
        slow = payload(await session.call_tool(HEALTH, arguments))
        assert slow == {"status": "error", "code": "timeout"}
        fast = payload(await session.call_tool(HEALTH, arguments))
        assert fast["status"] == "ok"
        assert fast["message"] == "next response"


@pytest.mark.anyio
async def test_stdio_redacts_and_limits_complete_utf8_result(demo_backend):
    demo_backend.health_replies = iter([
        (0, {
            "health": "ok",
            "message": {
                "api_key": "fixture-field-value",
                "fixture-hidden-password": "label value",
                "details": ["fixture-hidden-password", "Bearer fixture-bearer",
                            "postgresql://demo:fixture-uri@db/orders",
                            "ghp_fixtureToken0123"],
            },
        }),
        # The text fallback and structuredContent together exceed 32 KiB.
        (0, {"health": "ok", "message": "中" * 6_000}),
        (0, {"health": "ok", "message": "tiny"}),
    ])
    async with mcp_session(demo_backend, {
        "FIXTURE_PASSWORD": "fixture-hidden-password",
        "ORDER_DB_PASSWORD": "tiny",
    }) as session:
        arguments = {"service": "order-service"}
        published = await session.call_tool(HEALTH, arguments)
        result = payload(published)
        assert result["status"] == "ok"
        assert result["message"]["api_key"] == "[redacted]"
        encoded = published.model_dump_json(by_alias=True)
        for secret in (
            "fixture-field-value",
            "fixture-hidden-password",
            "fixture-bearer",
            "fixture-uri",
            "ghp_fixtureToken0123",
        ):
            assert secret not in encoded
        oversized = payload(await session.call_tool(HEALTH, arguments))
        assert oversized == {"status": "error", "code": "output_too_large"}
        small = payload(await session.call_tool(HEALTH, arguments))
        assert small["message"] == "[redacted]"


@pytest.mark.anyio
async def test_timed_out_worker_keeps_its_execution_slot():
    stop = Event()
    slots = BoundedSemaphore(1)
    arguments = HealthArguments(service="order-service")

    def slow_tool(service):
        stop.wait(5)
        return {"status": "ok", "service": service}

    try:
        timed_out = payload(await _execute(slow_tool, arguments, 0.02, slots))
        assert timed_out["code"] == "timeout"
        busy = payload(await _execute(slow_tool, arguments, 0.02, slots))
        assert busy["code"] == "tool_busy"
    finally:
        stop.set()

    async with asyncio.timeout(3):
        while not slots.acquire(blocking=False):
            await asyncio.sleep(0.01)
        slots.release()
