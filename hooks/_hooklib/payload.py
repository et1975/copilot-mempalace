"""Normalize host event names without conflating the two payload dialects."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Literal


MAX_INPUT = 1024 * 1024
_EVENTS = {
    "pre_tool": ("PreToolUse", "preToolUse"),
    "post_tool": ("PostToolUse", "postToolUse"),
    "post_tool_failure": ("PostToolUseFailure", "postToolUseFailure"),
    "user_prompt": ("UserPromptSubmit", "userPromptSubmitted"),
    "session_start": ("SessionStart", "sessionStart"),
    "session_end": ("SessionEnd", "sessionEnd"),
    "agent_stop": ("Stop", "agentStop"),
    "pre_compact": ("PreCompact", "preCompact"),
}
_NAMES = {name: event for event, names in _EVENTS.items() for name in names}


def normalize_event(name: str) -> str:
    return _NAMES[name]


def parse_json(raw: bytes | str) -> dict:
    def pairs(items: list[tuple[str, object]]) -> dict:
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def invalid_constant(_: str) -> None:
        raise ValueError("non-finite JSON number")

    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid_constant)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


@dataclass(frozen=True)
class Payload:
    session_id: str | None
    cwd: str | None
    tool_name: str
    tool_args: dict
    prompt: str | None
    dialect: Literal["claude", "camel"]
    event: str = ""
    # Retain result, agent and transcript fields for the legacy adapters.
    data: dict = field(repr=False, compare=False, default_factory=dict)

    @classmethod
    def parse(cls, raw: bytes, event: str) -> Payload:
        if len(raw) > MAX_INPUT:
            raise ValueError("host input exceeds budget")
        data = parse_json(raw)
        if any(data.get(k) is not None and not isinstance(data[k], str) for k in ("cwd", "prompt")):
            raise ValueError("invalid host cwd or prompt")
        return cls.from_dict(data, event)

    @classmethod
    def from_dict(cls, data: dict, event: str) -> Payload:
        canonical = event if event in _EVENTS else normalize_event(event)
        if "hook_event_name" in data and data["hook_event_name"] not in _EVENTS[canonical]:
            raise ValueError("host event mismatch")
        snake = any(k in data for k in ("session_id", "tool_name", "tool_input", "tool_result"))
        camel = any(k in data for k in ("sessionId", "toolName", "toolArgs", "toolResult"))
        if snake and camel:
            raise ValueError("mixed host dialect")
        if not snake and not camel:
            snake = "hook_event_name" in data or event == _EVENTS[canonical][0]
        session = data.get("session_id" if snake else "sessionId")
        if session is not None and (not isinstance(session, str) or not session.strip()
                                    or len(session.encode()) > 512):
            raise ValueError("host session identity unavailable")
        tool = data.get("tool_name" if snake else "toolName", "")
        args = data.get("tool_input" if snake else "toolArgs", {})
        if isinstance(args, str):
            args = parse_json(args)
        if not isinstance(tool, str) or not isinstance(args, dict):
            raise ValueError("invalid host tool fields")
        return cls(session, data.get("cwd"), tool, args, data.get("prompt"),
                   "claude" if snake else "camel", canonical, data)
