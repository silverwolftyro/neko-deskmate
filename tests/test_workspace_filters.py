"""Release staging directories must never become user-visible Agent sessions."""
from __future__ import annotations

import json
from pathlib import Path

from plugin.plugins.agent_deskmate import AgentDeskmatePlugin
from plugin.plugins.agent_deskmate.adapters.claude_code import ClaudeCodeAdapter
from plugin.plugins.agent_deskmate.adapters.sessions import glance_transcript_sessions
from plugin.plugins.agent_deskmate.events import UnifiedEvent
from plugin.plugins.agent_deskmate.hook_relay import _stop_observation_body
from plugin.plugins.agent_deskmate.observation_policy import (
    is_release_staging_name,
    is_release_staging_path,
    should_observe_workspace,
)
from plugin.plugins.agent_deskmate.tracker import ProgressTracker


def test_release_staging_paths_are_recognized_on_windows_and_posix() -> None:
    assert is_release_staging_path(r"D:\work\plugin\agent_deskmate_release_231")
    assert is_release_staging_path("D:/work/plugin/agent_deskmate_release_232_clean")
    assert is_release_staging_path("/work/plugin/agent_deskmate_release_999")
    assert not is_release_staging_path("D:/work/real-project")
    assert not is_release_staging_path("")


def test_claude_encoded_project_name_is_recognized() -> None:
    assert is_release_staging_name("D--work-plugin-agent-deskmate-release-231")
    assert is_release_staging_name("staging-0.6.231")
    assert not is_release_staging_name("D--work-real-project")


def test_adapter_drops_release_staging_events(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(tmp_path)
    record = {
        "type": "assistant",
        "sessionId": "staging-session",
        "cwd": str(tmp_path / "agent_deskmate_release_231"),
        "timestamp": "2026-12-13T10:00:00Z",
        "message": {
            "role": "assistant",
            "stop_reason": "tool_use",
            "content": [{"type": "tool_use", "id": "t", "name": "Bash",
                         "input": {"command": "ls"}}],
        },
    }
    target = tmp_path / "staging.jsonl"
    target.write_text(json.dumps(record) + "\n", encoding="utf-8")
    batch = adapter.poll_batch()
    assert batch.events == []
    batch.commit()


def test_session_glance_skips_encoded_release_project(tmp_path: Path) -> None:
    project = tmp_path / "D--work-plugin-agent-deskmate-release-231"
    project.mkdir()
    (project / "s.jsonl").write_text("{}\n", encoding="utf-8")
    assert glance_transcript_sessions(tmp_path) == []


def test_stop_relay_preserves_cwd_for_real_session() -> None:
    body = _stop_observation_body(json.dumps({
        "session_id": "s1", "hook_event_name": "Stop",
        "cwd": r"D:\work\agent_deskmate_release_239",
        "background_tasks": [{"prompt": "must not be forwarded"}],
    }).encode("utf-8"))
    assert body is not None
    payload = json.loads(body)
    assert payload["cwd"] == r"D:\work\agent_deskmate_release_239"
    assert payload["background_tasks"] == [{}]


def test_tracker_feed_drops_staging_events_before_creating_state() -> None:
    host = AgentDeskmatePlugin.__new__(AgentDeskmatePlugin)
    host._tracker = ProgressTracker()
    event = UnifiedEvent(
        agent="claude-code", session="staging-session", event="turn_start",
        event_id="staging-1", ts="2026-12-14T00:00:00Z",
        working_directory=r"D:\work\agent_deskmate_release_239",
    )
    assert host._feed_tracker(event) == []
    assert host._tracker.sessions() == []


def test_real_hook_lifecycle_uses_one_workspace_policy() -> None:
    staging = r"D:\work\agent_deskmate_release_250"
    assert not should_observe_workspace(staging, event_id="claude-code:transcript:1")
    assert should_observe_workspace(staging, event_id="claude-code:hook:s1:t1:tool_use")
    assert should_observe_workspace(staging, real_hook=True)
    assert should_observe_workspace(r"D:\work\real-project")


def test_workspace_filters_compatibility_module_is_removed() -> None:
    from plugin.plugins.agent_deskmate import observation_policy

    assert not (Path(observation_policy.__file__).parent / "workspace_filters.py").exists()
