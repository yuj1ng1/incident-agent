"""Deterministic Responses fixtures and the frozen observation boundary."""

from contextlib import ExitStack, contextmanager
import json
from unittest.mock import patch

from evaluation import LOGS_FIRST
from evaluation.cases import Case, SOURCE, request_key
from scripts.p61_readonly_integration import BoundaryViolation, _call, _response
from scripts.p65_answer_review import COMPACT_SCHEMA_VERSION, select
from tools.tool_registry import tool_registry


RUNBOOK_TOOL = "search_runbooks"


@contextmanager
def replay_observations(case: Case, tool_names):
    """Replace only observation I/O; Worker and ToolManager still dispatch it."""
    observations = {
        request_key(item.tool, item.arguments): item
        for item in case.observations
    }

    def replay_tool(name):
        def run(**arguments):
            item = observations.get(request_key(name, arguments))
            if item is None:
                raise BoundaryViolation("tool call did not match a frozen observation")
            return item.result | {
                "source": SOURCE,
                "evidence_scope": "time_window",
                "use_for_current_state": False,
                "event_window": case.window.model_dump(mode="json"),
            }

        return run

    with ExitStack() as stack:
        for name in tool_names:
            stack.enter_context(patch.dict(tool_registry[name], {"func": replay_tool(name)}))
        yield


def _cause(observed, prior_version):
    """Script fixture decisions from delivered fields, independently of the labels."""
    metrics = {
        row["metric"]: row["value"]
        for row in observed.values()
        if row.get("status") == "ok" and "metric" in row and "value" in row
    }

    def exceeds(metric, threshold):
        value = metrics.get(metric)
        return type(value) in (int, float) and value > threshold

    logs = observed.get("logs", {}).get("logs", [])
    log_event = logs[0]["labels"].get("event") if logs else None
    db = observed.get("dependency_health", {}).get("reachable")
    healthy = observed.get("health", {}).get("reachable")
    if exceeds("http_5xx_rate", 0.2):
        if log_event == "versioned_regression_comparison" and db is True:
            if prior_version.get("commit_sha") and prior_version.get("runtime_flags", {}).get(
                "simulate_code_regression"
            ) is True:
                return "code_regression"
        if log_event == "database_connection_refused" and db is False:
            return "dependency_unavailable"
    if (
        exceeds("http_latency_p95_seconds", 0.5)
        and log_event == "slow_handler_observed"
        and db is True
    ):
        return "slow_request_handler"
    if healthy is True and exceeds("postgres_connection_usage", 0.9):
        return "connection_saturation"
    if healthy is True and exceeds("postgres_lock_waits", 4):
        return "lock_contention"
    return None


def _claim_field(result):
    if result["status"] == "ok":
        if result.get("logs"):
            return ["logs", 0, "labels", "event"]
        if "metric" in result and "value" in result:
            return ["value"]
        if "reachable" in result:
            return ["reachable"]
    return ["status"]


class ReplaySDK:
    """A Responses client with no network transport and no access to grading labels."""

    def __init__(self, case: Case):
        self.service = case.alert.service
        self.query = case.runbook_query
        self.planned = {
            item.id: (item.tool, dict(item.arguments))
            for item in case.observations if not item.automatic
        }
        self.responses = self
        self.requests = []
        self.selections = []
        self.observed = {}
        self.version = {}
        self.hits = []

    def with_options(self, *, max_retries, timeout):
        if max_retries != 0 or timeout <= 0:
            raise BoundaryViolation("replay request must be bounded with retries disabled")
        return self

    def _observe_context(self, items):
        # Worker uses its existing evidence rebuild mode for unverified providers.
        context = json.loads(items[-1]["content"].rsplit("\n", 1)[-1])
        for item in context["historical_observations"]:
            if item["name"] == "get_running_version" and item["target"] == self.service:
                self.version = item["result"]
        for item in context["recent_function_call_results"]:
            result = item["result"]
            if item["name"] == RUNBOOK_TOOL:
                self.hits = result.get("hits", [])
            elif item["call_id"].startswith("m41-") and item["observation_id"]:
                self.observed[item["call_id"].removeprefix("m41-")] = result

    def _answer(self):
        citations = []
        claims = []
        for name, (tool, arguments) in self.planned.items():
            if name in self.observed:
                result = self.observed[name]
                path = _claim_field(result)
                citations.append({
                    "id": name,
                    "type": "tool_call",
                    "call_id": f"m41-{name}",
                    "tool": tool,
                    "arguments": arguments,
                })
                claims.append({
                    "id": name,
                    "text": f"记录冻结窗口内的 {tool} 字段。",
                    "kind": "fact",
                    "refs": [name],
                    "use": "field_value",
                    "field_path": path,
                    "value": select(result, path),
                })
        root = _cause(self.observed, self.version)
        claims.append({
            "id": "scope",
            "text": (
                "结论仅适用于合成告警窗口。"
                if root else "证据不足，保留待核实结论。"
            ),
            "kind": "limitation",
            "refs": [],
            "use": "interpretation",
        })
        return json.dumps({
            "schema_version": 1,
            "status": "confirmed" if root else "insufficient_evidence",
            "root_cause_type": root,
            "evidence": {
                "schema_version": COMPACT_SCHEMA_VERSION,
                "citations": citations,
                "claims": claims,
            },
            "runbook_citations": [self.hits[0]["citation"]] if self.hits else [],
        }, ensure_ascii=False, sort_keys=True, allow_nan=False)

    def create(
        self,
        *,
        model,
        input,
        instructions,
        tools,
        max_output_tokens,
    ):
        self._observe_context(input)
        advertised = sorted(item["name"] for item in tools)
        self.requests.append({
            "model": model,
            "max_output_tokens": max_output_tokens,
            "logs_first": LOGS_FIRST in instructions,
            "advertised_tools": advertised,
        })
        round_number = len(self.requests)
        selections = []
        if round_number == 1:
            items = list(self.planned.items())
            if LOGS_FIRST in instructions:
                items.sort(key=lambda item: item[1][0] != "query_logs")
            selections = [(tool, arguments, key) for key, (tool, arguments) in items]
        elif round_number == 2 and RUNBOOK_TOOL in advertised:
            selections = [(RUNBOOK_TOOL, {"service": self.service, "query": self.query}, "runbooks")]

        if any(tool not in advertised for tool, _, _ in selections):
            raise BoundaryViolation("scripted selection fell outside the advertised tool scope")
        self.selections.extend(tool for tool, _, _ in selections)
        if selections:
            calls = [
                _call(tool, arguments, f"m41-{key}")
                for tool, arguments, key in selections
            ]
            response = _response(calls)
        else:
            response = _response(answer=self._answer())
        return response.model_copy(update={"id": f"resp-m41-{round_number}", "model": model})
