from copy import deepcopy
import json
import re
import time

from agent_logger.logger_config import logger
from services.registry import registry
from tools.tool_registry import tool_registry

SOURCE_TOOLS = frozenset({
    "get_recent_code_changes",
    "get_commit_diff",
    "get_source_file",
})
LOCAL_READ_ONLY_TOOLS = frozenset({
    "query_logs",
    "query_metrics",
    "query_metric_range",
    "query_metrics_aligned",
    "check_scrape_target",
    "check_service_health",
    "get_service_dependencies",
    "check_dependency_health",
    "get_running_version",
    "get_service_capabilities",
    "search_runbooks",
})
CAPABILITY_TOOLS = {
    "health": frozenset({"check_service_health"}),
    "logs": frozenset({"query_logs"}),
    "metrics": frozenset({
        "query_metrics",
        "query_metric_range",
        "query_metrics_aligned",
        "check_scrape_target",
    }),
    "dependencies": frozenset({
        "get_service_dependencies",
        "check_dependency_health",
    }),
    "runtime": frozenset({"get_running_version"}),
    "source": SOURCE_TOOLS,
}
NO_SOURCE_CAPABILITY_NOTE = (
    "本次会话无源码取证能力（当前会话未开放源码取证工具；"
    "服务配置含义保持不变，严禁调用源码工具）"
)


class ToolManager:
    def __init__(self, *, allowed_tools=None):
        """Manage advertised schemas, session scope, and tool execution."""
        if allowed_tools is None:
            self._allowed_tools = None
            return
        if isinstance(allowed_tools, (str, bytes)):
            raise ValueError("invalid_allowed_tools")
        items = list(allowed_tools)
        if any(not isinstance(name, str) or not name.strip() for name in items):
            raise ValueError("invalid_allowed_tools")
        allowed = frozenset(items)
        unknown = allowed - frozenset(tool_registry)
        if unknown:
            raise ValueError(f"unknown_allowed_tools:{','.join(sorted(unknown))}")
        self._allowed_tools = allowed

    @property
    def has_explicit_scope(self) -> bool:
        return self._allowed_tools is not None

    def is_tool_allowed(self, name: str) -> bool:
        return name in tool_registry and (
            self._allowed_tools is None or name in self._allowed_tools
        )

    def get_tool_schemas(self):
        return [
            info["schema"]
            for name, info in tool_registry.items()
            if self.is_tool_allowed(name)
        ]

    def available_tool_names(self) -> frozenset[str]:
        return frozenset(
            schema["name"]
            for schema in self.get_tool_schemas()
            if isinstance(schema, dict) and isinstance(schema.get("name"), str)
        )

    def enabled_source_tools(self) -> frozenset[str]:
        return self.available_tool_names() & SOURCE_TOOLS

    def has_source_tools(self) -> bool:
        return bool(self.enabled_source_tools())

    def session_capability_tools(self) -> frozenset[str]:
        """Effective tool set used when projecting service capabilities."""
        advertised = self.available_tool_names()
        if self._allowed_tools is not None or advertised:
            return advertised
        # Preserve non-source capabilities when a legacy offline fixture
        # stubs get_tool_schemas() to [] without setting allowed_tools.
        return frozenset(tool_registry) - SOURCE_TOOLS

    def scope_capabilities(self, description: dict) -> dict:
        """Project configured service capabilities onto the session tool scope."""
        if not isinstance(description, dict) or description.get("status") != "ok":
            return deepcopy(description)
        scoped_tools = self.session_capability_tools()
        configured_caps = list(description.get("capabilities", []))
        disabled_caps = [
            cap
            for cap in configured_caps
            if cap in CAPABILITY_TOOLS and not (CAPABILITY_TOOLS[cap] & scoped_tools)
        ]
        source_enabled = bool(SOURCE_TOOLS & scoped_tools)
        if not disabled_caps and source_enabled:
            return deepcopy(description)
        scoped = deepcopy(description)
        scoped["capabilities"] = [
            cap for cap in configured_caps if cap not in disabled_caps
        ]
        scoped["session_disabled_capabilities"] = disabled_caps
        if isinstance(scoped.get("providers"), dict):
            for cap in disabled_caps:
                scoped["providers"].pop(cap, None)
        if "source" not in scoped["capabilities"] or not source_enabled:
            scoped.pop("source_paths", None)
        if "metrics" in disabled_caps:
            scoped.pop("metric_profile", None)
            scoped.pop("supported_metrics", None)
        if not source_enabled:
            scoped["session_capability_note"] = NO_SOURCE_CAPABILITY_NOTE
        return scoped

    def describe_service_capabilities(self, service: str) -> dict:
        return self.scope_capabilities(registry.describe(service))
    
    @staticmethod
    def log_result(name, service, status, reason=None, duration=0, *, executed=False, cached=False, session_id=None):
        def safe(value):
            return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", value) else "-"
        level = 40 if status == "tool_error" else (30 if not executed and not cached else 20)
        logger.log(level,
                   "工具结果 session=%s name=%s service=%s status=%s reason=%s duration=%.3fs executed=%s cached=%s",
                   safe(session_id), safe(name), safe(service), safe(status), safe(reason), duration, executed, cached)

    def run_tool(self,item, *, session_id=None):
        """The boolean reports Python execution; result.status decides evidence validity."""
        tool_info=tool_registry.get(item.name)
        if tool_info is None:
            result={
                "status":"tool_not_found",
                "message":f"没有找到工具：{item.name}"
            }
            output_item=self.build_output_item(item=item,result=result)
            self.log_result(item.name, None, result["status"], executed=False, session_id=session_id)
            return False,output_item,result
        if not self.is_tool_allowed(item.name):
            result = {
                "status": "tool_not_allowed",
                "reason": "tool_disabled_in_session",
                "message": f"本次会话未开放工具：{item.name}",
            }
            output_item = self.build_output_item(item=item, result=result)
            self.log_result(
                item.name,
                None,
                result["status"],
                result["reason"],
                executed=False,
                session_id=session_id,
            )
            return False, output_item, result
        try:
            arguments=json.loads(item.arguments)
            if not isinstance(arguments, dict):
                raise ValueError("arguments_must_be_object")
        except (ValueError, TypeError):
                
            result={
                "status":"invalid_arguments",
                "message":f"工具{item.name}的参数格式错误"
            }
            output_item=self.build_output_item(item=item,result=result)
            self.log_result(item.name, None, result["status"], executed=False, session_id=session_id)
            return False,output_item,result
        tool_func=tool_info["func"]
        start_time=time.perf_counter()
        try:
            result=tool_func(**arguments)
        except Exception as e:
            cost_time=time.perf_counter()-start_time
            result={
                "status":"tool_error",
                "reason":type(e).__name__,
            }
            self.log_result(item.name, arguments.get("service", arguments.get("dependency")), result["status"],
                            result["reason"], cost_time, executed=True, session_id=session_id)

            output_item=self.build_output_item(item=item,result=result)
            return False,output_item,result
        if item.name == "get_service_capabilities" and isinstance(result, dict):
            result = self.scope_capabilities(result)
        output_item=self.build_output_item(item=item,result=result)
        cost_time=time.perf_counter()-start_time
        self.log_result(item.name, arguments.get("service", arguments.get("dependency")),
                        result.get("status", "invalid_tool_result") if isinstance(result, dict) else "invalid_tool_result",
                        result.get("reason") if isinstance(result, dict) else None,
                        cost_time, executed=True, session_id=session_id)
        return True,output_item,result

    def build_output_item(self,item,result):
        if isinstance(result,(dict,list)):
            output=json.dumps(
                result,
                ensure_ascii=False
            )
        else:
            output=str(result)
        return {
            "type":"function_call_output",
            "call_id":item.call_id,
            "output":output
        }
