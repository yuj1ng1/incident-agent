"""Regression tests for session tool scope consistency across SDK, prompt, and ToolManager."""
from datetime import datetime, timezone
import asyncio
import gzip
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx2
from openai import OpenAI
import pytest

from agent.agent import Agent, _strip_source_tool_guidance
from alert_parser import INCIDENT_CONTEXT_PREFIX
from fingerprint import generate_alert_fingerprint
from incident_factory import create_incident_from_alert
from investigation.models import RuntimeLimits, SessionStatus
from investigation.state import RuntimeErrorBase
from investigation.worker import Worker
from model_client.token_counter import build_deepseek_input_token_counter
from models.incident import AlertEvent
from mysql_support import allow_isolated_mysql_sockets
from prompts.agent_prompt import agent_prompt
from runtime_support import SHA, call, create_runtime, response
from scripts import preflight_real_model
from services.registry import registry
import tools  # noqa: F401 - register read-only tools
from tools import code_changes
from tools.capabilities import get_service_capabilities
from tools.tool_manager import (
    LOCAL_READ_ONLY_TOOLS,
    NO_SOURCE_CAPABILITY_NOTE,
    SOURCE_TOOLS,
    ToolManager,
)
from tools.tool_registry import tool_registry


@pytest.fixture(autouse=True)
def offline():
    loop = asyncio.new_event_loop()
    forbidden = Mock(side_effect=AssertionError("non_database_network_forbidden"))
    try:
        with allow_isolated_mysql_sockets(forbidden):
            yield loop
    finally:
        if not loop.is_closed():
            loop.close()
    forbidden.assert_not_called()


def _gzip_response(data: dict) -> httpx2.Response:
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    return httpx2.Response(
        200,
        headers={"content-type": "application/json", "content-encoding": "gzip"},
        stream=httpx2.ByteStream(gzip.compress(raw)),
    )


def _model_payload(counter, body: dict, *, calls=(), answer: str = "") -> dict:
    data = response(calls=calls, answer=answer).model_dump(mode="json")
    data["model"] = body["model"]
    input_tokens = counter(body)
    data["usage"] = {
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 12,
        "output_tokens_details": {"reasoning_tokens": 4},
        "total_tokens": input_tokens + 12,
    }
    return data


def _extract_incident_metadata(body: dict) -> dict:
    content = body["input"][0]["content"]
    assert content.startswith(INCIDENT_CONTEXT_PREFIX)
    first_line = content[len(INCIDENT_CONTEXT_PREFIX):].split("\n", 1)[0]
    return json.loads(first_line)


def _extract_rebuilt_payload(body: dict) -> dict:
    content = body["input"][0]["content"]
    last_line = content.rsplit("\n", 1)[-1]
    return json.loads(last_line)


def _create_http5xx_session(manager):
    alert = AlertEvent(
        service="order-service",
        severity="critical",
        alertname="HighHttp5xxRate",
        signal_type="numeric",
        source="prometheus",
        state="firing",
        metric="http_5xx_rate",
        value=1.0,
        threshold=0.2,
        unit="ratio",
        direction="higher_is_worse",
        observed_at=datetime.now(timezone.utc),
    )
    fp = generate_alert_fingerprint(alert)
    incident = create_incident_from_alert(alert, fp)
    manager.incident_store.save_incident(fp, incident)
    return manager.enqueue(incident)


def _stub_runtime_and_runbook_tools(monkeypatch):
    monkeypatch.setitem(
        tool_registry["get_running_version"],
        "func",
        lambda service: {
            "status": "ok",
            "service": service,
            "commit_sha": SHA,
            "process_started_at": "2026-11-22T02:00:00Z",
            "runtime_flags": {"simulate_code_regression": False},
        },
    )
    monkeypatch.setitem(
        tool_registry["search_runbooks"],
        "func",
        lambda service, query, limit=5: {
            "status": "ok",
            "service": service,
            "query": query,
            "method": "hybrid_rrf",
            "evidence_type": "reference_runbook",
            "authoritative_for_current_state": False,
            "candidate_count": 1,
            "available": True,
            "hits": [
                {
                    "document_id": "order-service-high-http-5xx",
                    "version_id": "ver-fixture1",
                    "chunk_id": "chk-fixture1",
                    "service": service,
                    "title": "order-service HTTP 5xx 告警排查手册",
                    "heading_path": "快速分流 > 核对运行版本与回归开关",
                    "start_line": 11,
                    "end_line": 18,
                    "snippet": "先核对日志 error_type 与依赖健康。",
                    "score": 0.91,
                    "citation": "order-service-high-http-5xx@ver-fixture1#L11-L18",
                }
            ],
        },
    )


@pytest.mark.parametrize("scope_mode", ["allowed_tools", "registry_filtered"])
def test_isolated_read_only_scope_aligns_sdk_tools_capabilities_and_instructions(
    tmp_path,
    monkeypatch,
    scope_mode,
):
    _stub_runtime_and_runbook_tools(monkeypatch)
    if scope_mode == "registry_filtered":
        for name in SOURCE_TOOLS:
            monkeypatch.delitem(tool_registry, name)
        allowed_tools = None
    else:
        allowed_tools = LOCAL_READ_ONLY_TOOLS

    manager = create_runtime(
        tmp_path,
        limits=RuntimeLimits(
            max_attempts=1,
            max_model_requests=7,
            max_tool_executions=13,
            max_resumes=0,
            max_human_requests=0,
            model_timeout_seconds=120,
            lease_seconds=180,
        ),
    )
    session = _create_http5xx_session(manager)
    counter = build_deepseek_input_token_counter()
    requests = []

    def receive(request):
        body = json.loads(request.read())
        requests.append(body)
        if len(requests) == 1:
            data = _model_payload(
                counter,
                body,
                calls=[call("get_service_capabilities", {"service": "order-service"}, "caps-1")],
            )
        else:
            data = _model_payload(
                counter,
                body,
                answer="【已确认事实】已完成只读排查，无源码取证能力。",
            )
        return _gzip_response(data)

    with OpenAI(
        api_key="OFFLINE_NON_CREDENTIAL",
        base_url="https://provider.invalid",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(receive)),
    ) as sdk:
        agent = Agent(
            sdk,
            agent_prompt,
            input_token_counter=counter,
            max_output_tokens=16384,
            reasoning={"effort": "low"},
            allowed_tools=allowed_tools,
        )
        completed = Worker(manager, agent, provider_verified=True).run_once()

    assert completed.status == SessionStatus.COMPLETED
    assert len(requests) == 2

    first = requests[0]
    assert {t["name"] for t in first["tools"]} == LOCAL_READ_ONLY_TOOLS
    assert first["max_output_tokens"] == 16384
    assert first["reasoning"] == {"effort": "low"}

    instructions = first["instructions"]
    assert "本次会话无源码取证能力" in instructions
    assert "search_runbooks" in instructions
    assert "document_id@version_id#Lstart-Lend" in instructions
    assert "query_logs" in instructions
    assert "剩余工具执行次数 12" in instructions
    assert "本轮仅允许调用当前请求工具列表中的工具" in instructions
    for forbidden_text in (
        "get_recent_code_changes",
        "get_commit_diff",
        "get_source_file",
        "source_paths",
        "GitHub",
        "【代码级因果证据】",
        "SIMULATE_CODE_REGRESSION",
        "可用 request_human_input 提问",
    ):
        assert forbidden_text not in instructions

    metadata = _extract_incident_metadata(first)
    caps = metadata["capabilities"]
    assert "source" not in caps["capabilities"]
    assert "source" not in caps["providers"]
    assert "source_paths" not in caps
    assert caps["missing_capabilities"] == []
    assert caps["session_disabled_capabilities"] == ["source"]
    assert caps["session_capability_note"] == NO_SOURCE_CAPABILITY_NOTE
    assert "suggested_runbook_query" in metadata
    hints = metadata["policy"]["investigation_hints"]
    assert all(" or code" not in hint for hint in hints)
    assert "本次会话无源码取证能力，请勿请求源码或代码仓库工具。" in hints

    # Round 2 returns the exact same session-scoped capability view from ToolManager.
    second = requests[1]
    assert second["input"][-1]["type"] == "function_call_output"
    tool_caps = json.loads(second["input"][-1]["output"])
    assert tool_caps == caps

    # Unscoped registry & underlying tool function retain full configured service capabilities.
    if scope_mode == "allowed_tools":
        full_registry = registry.describe("order-service")
        assert "source" in full_registry["capabilities"]
        assert full_registry["source_paths"] == ["app.py", "http_observability.py"]
        assert get_service_capabilities("order-service") == full_registry

        # Disabled source tools cannot be executed via ToolManager or Worker._validate_tool.
        with patch.object(code_changes, "github_client") as gh_mock:
            tm = ToolManager(allowed_tools=LOCAL_READ_ONLY_TOOLS)
            worker = Worker(manager, agent)
            for name, args in (
                ("get_recent_code_changes", {"service": "order-service"}),
                ("get_commit_diff", {"service": "order-service", "commit_sha": SHA}),
                ("get_source_file", {"service": "order-service", "path": "app.py", "ref": SHA}),
            ):
                item = SimpleNamespace(
                    name=name,
                    arguments=json.dumps(args),
                    call_id="blocked-" + name,
                )
                ok, _, res = tm.run_tool(item, session_id=session.session_id)
                assert ok is False and res["status"] == "tool_not_allowed"
                with pytest.raises(RuntimeErrorBase, match="tool_not_allowed"):
                    worker._validate_tool(name, args, "order-service")
            gh_mock.get_recent_commits.assert_not_called()
            gh_mock.get_commit.assert_not_called()
            gh_mock.get_file_content.assert_not_called()


def test_source_enabled_compatibility_preserves_full_tools_capabilities_and_defaults(
    tmp_path,
    monkeypatch,
):
    _stub_runtime_and_runbook_tools(monkeypatch)
    commits = [
        {
            "sha": SHA,
            "commit": {
                "message": "enable controlled regression flag",
                "author": {"name": "dev"},
                "committer": {"date": "2026-11-22T01:55:00Z"},
            },
        }
    ]
    manager = create_runtime(
        tmp_path,
        limits=RuntimeLimits(
            max_attempts=1,
            max_model_requests=7,
            max_tool_executions=13,
            max_resumes=0,
            max_human_requests=1,
        ),
    )
    _create_http5xx_session(manager)
    counter = build_deepseek_input_token_counter()
    requests = []

    def receive(request):
        body = json.loads(request.read())
        requests.append(body)
        if len(requests) == 1:
            data = _model_payload(
                counter,
                body,
                calls=[call("get_recent_code_changes", {"service": "order-service"}, "src-1")],
            )
        else:
            data = _model_payload(
                counter,
                body,
                answer="【代码级因果证据】已获取最近提交记录。",
            )
        return _gzip_response(data)

    with (
        patch.object(code_changes.github_client, "get_recent_commits", return_value=commits),
        OpenAI(
            api_key="OFFLINE_NON_CREDENTIAL",
            base_url="https://provider.invalid",
            max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(receive)),
        ) as sdk,
    ):
        agent = Agent(sdk, agent_prompt, input_token_counter=counter)
        completed = Worker(manager, agent, provider_verified=True).run_once()

    assert completed.status == SessionStatus.COMPLETED
    first = requests[0]
    assert {t["name"] for t in first["tools"]} == set(tool_registry) | {"request_human_input"}
    assert first["max_output_tokens"] == 8192
    assert "reasoning" not in first

    instructions = first["instructions"]
    assert "本次会话无源码取证能力" not in instructions
    assert agent_prompt in instructions
    assert "可用 request_human_input 提问" in instructions
    assert "【代码级因果证据】" in instructions

    metadata = _extract_incident_metadata(first)
    assert metadata["capabilities"] == registry.describe("order-service")
    assert "Follow registered dependencies or code only when evidence supports it." in (
        metadata["policy"]["investigation_hints"]
    )
    assert ToolManager().describe_service_capabilities("order-service") == registry.describe(
        "order-service"
    )
    second = requests[1]
    tool_output = json.loads(second["input"][-1]["output"])
    assert tool_output["status"] == "ok" and tool_output["changes"][0]["sha"] == SHA


@pytest.mark.parametrize("mode", ["budget_exhausted", "final_round"])
def test_no_tool_final_or_exhausted_round_withholds_tools_and_keeps_runbook_citations(
    tmp_path,
    monkeypatch,
    mode,
):
    _stub_runtime_and_runbook_tools(monkeypatch)
    # Trigger evidence_rebuild after round 1 via a time-window query_logs call.
    monkeypatch.setitem(
        tool_registry["query_logs"],
        "func",
        lambda service, start=None, end=None: {
            "status": "ok",
            "service": service,
            "evidence_scope": "time_window",
            "query_range": {"start": start, "end": end},
            "log_count": 1,
            "logs": [
                {
                    "timestamp_utc": "2026-11-22T02:01:00Z",
                    "line": "ERROR /order status=500 error_type=application_error",
                }
            ],
        },
    )
    limits = (
        RuntimeLimits(
            max_attempts=1,
            max_model_requests=5,
            max_tool_executions=3,
            max_resumes=0,
            max_human_requests=0,
        )
        if mode == "budget_exhausted"
        else RuntimeLimits(
            max_attempts=1,
            max_model_requests=2,
            max_tool_executions=10,
            max_resumes=0,
            max_human_requests=0,
        )
    )
    manager = create_runtime(tmp_path, limits=limits)
    _create_http5xx_session(manager)
    counter = build_deepseek_input_token_counter()
    requests = []

    def receive(request):
        body = json.loads(request.read())
        requests.append(body)
        if len(requests) == 1:
            data = _model_payload(
                counter,
                body,
                calls=[
                    call("search_runbooks", {"service": "order-service", "query": "5xx"}, "rb-1"),
                    call(
                        "query_logs",
                        {
                            "service": "order-service",
                            "start": "2026-11-22T02:00:00Z",
                            "end": "2026-11-22T02:05:00Z",
                        },
                        "log-1",
                    ),
                ],
            )
        else:
            data = _model_payload(
                counter,
                body,
                answer=(
                    "【已确认事实】日志确认 application_error；"
                    "参考手册 order-service-high-http-5xx@ver-fixture1#L11-L18。"
                ),
            )
        return _gzip_response(data)

    with OpenAI(
        api_key="OFFLINE_NON_CREDENTIAL",
        base_url="https://provider.invalid",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(receive)),
    ) as sdk:
        agent = Agent(
            sdk,
            agent_prompt,
            input_token_counter=counter,
            max_output_tokens=16384,
            reasoning={"effort": "low"},
            allowed_tools=LOCAL_READ_ONLY_TOOLS,
        )
        completed = Worker(manager, agent, provider_verified=True).run_once()

    assert completed.status == SessionStatus.COMPLETED
    assert len(requests) == 2

    final_req = requests[1]
    assert final_req["tools"] == []
    instructions = final_req["instructions"]
    assert "严禁发起任何工具调用" in instructions
    assert "不可再调用 search_runbooks" in instructions
    assert "document_id@version_id#Lstart-Lend" in instructions
    assert "可用 request_human_input 提问" not in instructions
    if mode == "budget_exhausted":
        assert "剩余工具执行次数 0" in instructions
        assert "剩余工具执行次数为 0" in instructions
    else:
        assert "剩余工具执行次数 7" in instructions
        assert "当前为最后一次模型响应轮" in instructions
        assert "剩余工具执行次数为 0" not in instructions

    rebuilt = _extract_rebuilt_payload(final_req)
    rb_results = [
        item for item in rebuilt["recent_function_call_results"]
        if item["name"] == "search_runbooks"
    ]
    assert len(rb_results) == 1
    hit = rb_results[0]["result"]["hits"][0]
    assert hit["citation"] == "order-service-high-http-5xx@ver-fixture1#L11-L18"
    assert (hit["document_id"], hit["version_id"], hit["chunk_id"], hit["start_line"], hit["end_line"]) == (
        "order-service-high-http-5xx",
        "ver-fixture1",
        "chk-fixture1",
        11,
        18,
    )
    checkpoint = manager.store.load_checkpoint(completed)
    assert "order-service-high-http-5xx@ver-fixture1#L11-L18" in checkpoint["result"]["answer"]


def test_agent_prompt_file_unmodified_and_task_suffix_preserved():
    combined = agent_prompt + preflight_real_model.TASK
    stripped = _strip_source_tool_guidance(combined)
    assert stripped.endswith(preflight_real_model.TASK)
    for forbidden_text in (
        "get_recent_code_changes",
        "get_commit_diff",
        "get_source_file",
        "source_paths",
        "GitHub",
        "【代码级因果证据】",
        "SIMULATE_CODE_REGRESSION",
    ):
        assert forbidden_text not in stripped

    rule_52 = "52.工具调用次数、剩余预算和剩余轮数属于运行时状态。"
    boundary_sample = (
        "50. 若确认故障原因涉及 GitHub 仓库最新提交，则说明该缺陷。\n"
        f"{rule_52}\n"
    )
    boundary_stripped = _strip_source_tool_guidance(boundary_sample)
    assert "GitHub" not in boundary_stripped
    assert rule_52 in boundary_stripped


def test_partial_source_tools_and_invalid_allowed_tools(monkeypatch):
    for bad in ("query_metrics", ["unknown_tool"], [""], [123]):
        with pytest.raises(ValueError):
            ToolManager(allowed_tools=bad)

    partial = LOCAL_READ_ONLY_TOOLS | {"get_source_file"}
    agent = Agent(Mock(), agent_prompt, allowed_tools=partial)
    agent.model_client.call_once = Mock(return_value=response())
    agent.request_durable_response([], 1, 0, [], 30)
    instructions = agent.model_client.call_once.call_args.args[1]
    assert "本次会话仅开放部分源码工具：get_source_file" in instructions
    assert "get_commit_diff, get_recent_code_changes" in instructions
    assert "本次会话无源码取证能力" not in instructions

    # When search_runbooks is excluded from the session, omit all runbook instructions.
    no_runbooks = Agent(Mock(), agent_prompt, allowed_tools=LOCAL_READ_ONLY_TOOLS - {"search_runbooks"})
    no_runbooks.model_client.call_once = Mock(return_value=response())
    no_runbooks.request_durable_response([], 1, 0, [], 30)
    no_rb_instructions = no_runbooks.model_client.call_once.call_args.args[1]
    assert "search_runbooks" not in no_rb_instructions


def test_custom_unscoped_prompt_without_runbooks_preserves_legacy_budget_contract(monkeypatch):
    from scripts import p65_model_boundary

    legacy_tools = ("query_metrics", "query_logs", "get_running_version")
    for name in list(tool_registry):
        if name not in legacy_tools:
            monkeypatch.delitem(tool_registry, name)

    legacy_agent = Agent(Mock(), p65_model_boundary.TASK)
    legacy_agent.model_client.call_once = Mock(return_value=response())
    legacy_agent.request_durable_response(
        [],
        1,
        1,
        [],
        30,
        remaining_tools=4,
        remaining_rounds=3,
    )
    legacy_instructions = legacy_agent.model_client.call_once.call_args.args[1]
    assert legacy_instructions == p65_model_boundary.budget_instructions(4, 3)

    scoped_agent = Agent(Mock(), p65_model_boundary.TASK, allowed_tools=legacy_tools)
    scoped_agent.model_client.call_once = Mock(return_value=response())
    scoped_agent.request_durable_response(
        [],
        1,
        1,
        [],
        30,
        remaining_tools=4,
        remaining_rounds=3,
    )
    scoped_instructions = scoped_agent.model_client.call_once.call_args.args[1]
    assert "本次会话无源码取证能力" in scoped_instructions
    assert "可用 request_human_input 提问" not in scoped_instructions
