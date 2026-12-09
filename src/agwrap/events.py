"""Normalized event model emitted by agwrap agent transports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SessionInitEvent:
    session_id: str
    model: str | None = None
    permission_mode: str | None = None
    tools: list[str] = field(default_factory=list)
    slash_commands: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TextDeltaEvent:
    text: str


@dataclass(frozen=True)
class AssistantMessageEvent:
    text: str


@dataclass(frozen=True)
class ToolCallEvent:
    tool_id: str
    name: str
    summary: str
    is_edit: bool = False


@dataclass(frozen=True)
class ToolResultEvent:
    tool_id: str
    name: str
    output_preview: str = ""
    is_error: bool = False


@dataclass(frozen=True)
class TurnResultEvent:
    status: str
    duration_s: float | None = None
    num_turns: int | None = None
    cost_usd: float | None = None
    total_tokens: int | None = None
    error: str | None = None
    fallback_text: str | None = None


@dataclass(frozen=True)
class PermissionRequestEvent:
    request_id: str
    tool_name: str
    summary: str
    raw_input: dict[str, Any]
    suggestions: list[Any] = field(default_factory=list)
    reason: str | None = None


@dataclass(frozen=True)
class ThinkingDeltaEvent:
    text: str


@dataclass(frozen=True)
class ThinkingBlockEvent:
    text: str


@dataclass(frozen=True)
class ActivityEvent:
    state: str
    detail: str = ""


@dataclass(frozen=True)
class NoticeEvent:
    text: str
    is_error: bool = False


@dataclass(frozen=True)
class RawLineEvent:
    text: str


AgentEvent = (
    SessionInitEvent
    | TextDeltaEvent
    | AssistantMessageEvent
    | ThinkingDeltaEvent
    | ThinkingBlockEvent
    | ActivityEvent
    | ToolCallEvent
    | ToolResultEvent
    | TurnResultEvent
    | PermissionRequestEvent
    | NoticeEvent
    | RawLineEvent
)
