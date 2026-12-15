"""Validated local observation events from external Agent harness plugins.

The intake is deliberately narrower than Claude/Codex hooks: no command, summary,
plan text, tool output or transcript body fields are accepted. A bounded official
``session_title`` may be carried as display-only metadata; it never enters Signal,
model prompts, logs or serialized event output.
"""
from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .events import UnifiedEvent, to_iso_utc
from .project_facts import ProjectFacts

_AGENT = re.compile(r"^[a-z][a-z0-9._-]{0,31}$")
_EVENT_ID = re.compile(r"^[A-Za-z0-9._:-]{1,160}$")
_TOOL = re.compile(r"^[A-Za-z0-9._:-]{0,64}$")


class AgentEventPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = Field(ge=1, le=1)
    agent: str = Field(pattern=_AGENT)
    session: str = Field(min_length=1, max_length=128)
    event: str = Field(pattern="^(tool_use|tool_result|turn_start|turn_end|error|waiting|session_title)$")
    event_id: str = Field(pattern=_EVENT_ID)
    timestamp: str = Field(min_length=1, max_length=64)
    workspace: str | None = Field(default=None, max_length=260)
    session_title: str | None = Field(default=None, max_length=120)
    tool: str | None = Field(default=None, max_length=64)
    tool_use_id: str | None = Field(default=None, max_length=128)
    is_error: bool | None = None
    status_code: int | None = None
    sidechain: bool = False
    subagent_id: str | None = Field(default=None, max_length=64)
    waiting_kind: str | None = Field(default=None, max_length=32)
    project_facts: ProjectFacts | None = None


def parse_agent_event(payload: object) -> UnifiedEvent:
    """Validate an external sidecar event and project it into memory-only form."""
    data = AgentEventPayload.model_validate(payload)
    if data.event in {"tool_use", "tool_result"} and not data.tool_use_id:
        raise ValueError("tool events require tool_use_id")
    if data.event == "session_title" and not data.session_title:
        raise ValueError("session_title events require session_title")
    if data.session_title is not None and any(
            ord(char) < 32 or ord(char) == 127 for char in data.session_title):
        raise ValueError("session_title contains control characters")
    if data.tool is not None and not _TOOL.fullmatch(data.tool):
        raise ValueError("invalid tool name")
    summary = {
        "tool_use": "工具被调用",
        "tool_result": "工具执行完成",
        "turn_start": "用户发起新任务",
        "turn_end": "一轮结束",
        "error": "观测到错误",
        "waiting": "等待用户",
        "session_title": "会话标题已更新",
    }[data.event]
    return UnifiedEvent(
        agent=data.agent,
        session=data.session,
        event=data.event,
        event_id=f"agent-event:{data.agent}:{data.event_id}",
        tool=data.tool,
        summary=summary,
        ts=to_iso_utc(data.timestamp),
        working_directory=data.workspace,
        session_title=data.session_title or "",
        tool_use_id=data.tool_use_id,
        is_error=data.is_error,
        status_code=data.status_code,
        sidechain=data.sidechain,
        subagent_id=data.subagent_id or "",
        source_type=f"agent_event/{data.agent}",
        executor=data.agent,
        project_facts=data.project_facts,
    )


def validation_error_type(exc: ValidationError) -> str:
    """Stable reason code for logs; never includes rejected values."""
    return "invalid_agent_event"
