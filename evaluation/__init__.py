"""Offline diagnosis comparisons over the Incident Agent runtime."""

from dataclasses import dataclass

from prompts.agent_prompt import agent_prompt


LOGS_FIRST = "先请求告警窗口日志，再请求其他观测。"
_REPLAY_PROMPT = agent_prompt + (
    "\n评测为合成告警窗口回放。按结构声明根因或证据不足，"
    "以已持久化的观测字段支撑结论，Runbook 只作参考。"
)


@dataclass(frozen=True)
class Profile:
    name: str
    prompt: str
    model_name: str = "m41-offline-replay-v1"
    max_output_tokens: int = 4096


PROFILES = {
    "default": Profile("default", _REPLAY_PROMPT),
    "logs_first": Profile("logs_first", _REPLAY_PROMPT + "\n" + LOGS_FIRST),
}
