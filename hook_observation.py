"""Project transport-only Claude hook payloads into bounded observation facts.

Semantic input-control filtering stays in ``InputControlGuard``. This projection
runs for every valid tool event, including non-matches, so Hub state does not
depend on the security detector. Tool input, output and prompt text never enter
the resulting event.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from .agent_event import parse_agent_event

_HOOK_EVENTS = {
    "PreToolUse": "tool_use",
    "PreSkillShellCommand": "tool_use",
    "PostToolUse": "tool_result",
    "PostToolUseFailure": "tool_result",
}


def parse_hook_observation(
    payload: object,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> Any | None:
    """Return a validated memory-only event, or None for non-state payloads."""
    if not isinstance(payload, dict):
        return None
    hook_event = str(payload.get("hook_event_name") or "")
    event = _HOOK_EVENTS.get(hook_event)
    session = str(payload.get("session_id") or "")
    tool_use_id = str(payload.get("tool_use_id") or "")
    tool = str(payload.get("tool_name") or "")
    if event is None or not session or not tool_use_id or not tool:
        return None
    now = now_fn() if now_fn is not None else datetime.now(timezone.utc)
    timestamp = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    event_id = f"hook:{session}:{tool_use_id}:{event}"
    try:
        event = parse_agent_event({
            "schema_version": 1,
            "agent": "claude-code",
            "session": session,
            "event": event,
            "event_id": event_id,
            "timestamp": timestamp,
            "workspace": str(payload.get("cwd") or "")[:260] or None,
            "tool": tool,
            "tool_use_id": tool_use_id,
            "is_error": hook_event == "PostToolUseFailure",
        })
        return event.model_copy(update={
            "event_id": f"claude-code:hook:{session}:{tool_use_id}:{event.event}",
        })
    except (TypeError, ValueError):
        return None
