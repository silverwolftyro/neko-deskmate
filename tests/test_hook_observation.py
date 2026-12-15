"""Hook facts are content-free and independent of security classification."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from plugin.plugins.agent_deskmate.events import UnifiedEvent
from plugin.plugins.agent_deskmate.hook_observation import parse_hook_observation


def _payload(event: str = "PreToolUse", **updates) -> dict:
    payload = {
        "hook_event_name": event,
        "session_id": "session-1",
        "tool_use_id": "tool-1",
        "tool_name": "Bash",
        "tool_input": {"command": "echo secret"},
        "cwd": "/workspace/project",
        "agent": "claude-code",
    }
    payload.update(updates)
    return payload


@pytest.mark.parametrize("hook,event,is_error", [
    ("PreToolUse", "tool_use", False),
    ("PreSkillShellCommand", "tool_use", False),
    ("PostToolUse", "tool_result", False),
    ("PostToolUseFailure", "tool_result", True),
])
def test_tool_events_project_without_input_or_output(hook, event, is_error) -> None:
    observed = parse_hook_observation(
        _payload(hook, tool_response={"output": "private"}),
        now_fn=lambda: datetime(2026, 12, 14, tzinfo=timezone.utc),
    )
    assert observed is not None
    assert observed.event == event
    assert observed.is_error is is_error
    assert observed.tool_use_id == "tool-1"
    assert observed.working_directory == "/workspace/project"
    assert observed.event_id == "claude-code:hook:session-1:tool-1:" + event
    assert "secret" not in observed.model_dump_json()
    assert "private" not in observed.model_dump_json()
    assert "tool_input" not in observed.model_dump_json()


def test_prompt_and_unknown_events_do_not_create_state_facts() -> None:
    assert parse_hook_observation(_payload("UserPromptSubmit", prompt="private")) is None
    assert parse_hook_observation(_payload("SessionEnd")) is None


@pytest.mark.parametrize("field", ["session_id", "tool_use_id", "tool_name"])
def test_incomplete_tool_event_is_ignored(field: str) -> None:
    assert parse_hook_observation(_payload(**{field: ""})) is None


def test_transcript_and_hook_tool_events_share_identity() -> None:
    from plugin.plugins.agent_deskmate import AgentDeskmatePlugin, observation_runtime

    host = object.__new__(AgentDeskmatePlugin)
    hook = parse_hook_observation(_payload())
    transcript = UnifiedEvent(
        agent="claude-code", session="session-1", event="tool_use",
        event_id="claude-code:record-uuid:tool_use:tool-1", tool="Bash",
        tool_use_id="tool-1", summary="工具被调用",
        ts="2026-12-14T00:00:00Z",
    )
    assert observation_runtime.event_key(host, hook, max_items=4096).startswith("claude-code:")
    assert observation_runtime.event_key(host, transcript, max_items=4096) == observation_runtime.event_key(host, hook, max_items=4096)
    result = parse_hook_observation(_payload("PostToolUse"))
    assert observation_runtime.event_key(host, result, max_items=4096) != observation_runtime.event_key(host, hook, max_items=4096)
