"""YUI phase 2: count-only task, plan and test facts."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from plugin.plugins.agent_deskmate.adapters.codex import _events_of_response_item
from plugin.plugins.agent_deskmate.events import UnifiedEvent, parse_transcript_line
from plugin.plugins.agent_deskmate.project_advisor import ProjectContextProvider
from plugin.plugins.agent_deskmate.project_facts import (
    facts_from_tool_use,
    plan_status_from_tool,
    task_summary_from_todos,
)
from plugin.plugins.agent_deskmate.project_facts import (
    test_framework_from_command as framework_of_command,
)
from plugin.plugins.agent_deskmate.tracker import ProgressTracker

NOW = 1_000.0


def test_todo_write_keeps_counts_but_not_titles() -> None:
    summary = task_summary_from_todos([
        {"content": "SECRET-TITLE-1", "status": "completed"},
        {"content": "SECRET-TITLE-2", "status": "in_progress"},
        {"content": "SECRET-TITLE-3", "status": "pending"},
    ], observed_at=NOW)
    assert summary is not None
    assert summary.model_dump() == {
        "total": 3, "pending": 1, "in_progress": 1,
        "completed": 1, "observed_at": NOW,
    }
    assert "SECRET" not in json.dumps(summary.model_dump())


@pytest.mark.parametrize("value", [None, {}, [{"status": "unknown"}], [{"status": "pending"}] * 1001])
def test_invalid_todo_snapshot_is_not_guessed(value) -> None:
    assert task_summary_from_todos(value, observed_at=NOW) is None


def test_codex_plan_keeps_state_and_step_count_only() -> None:
    plan = plan_status_from_tool("update_plan", {"plan": [
        {"step": "SECRET-STEP-1", "status": "completed"},
        {"step": "SECRET-STEP-2", "status": "in_progress"},
    ]}, observed_at=NOW)
    assert plan is not None
    assert plan.model_dump() == {
        "state": "in_progress", "step_count": 2, "observed_at": NOW,
    }
    assert "SECRET" not in json.dumps(plan.model_dump())


def test_claude_exit_plan_is_pending_without_reading_plan_text() -> None:
    plan = plan_status_from_tool(
        "ExitPlanMode", {"plan": "SECRET-PLAN"}, observed_at=NOW)
    assert plan is not None
    assert plan.state == "pending" and plan.step_count is None


@pytest.mark.parametrize(("command", "framework"), [
    ("python -m pytest -q", "pytest"),
    ("pytest tests", "pytest"),
    ("npm test", "npm"),
    ("pnpm run test", "npm"),
    ("npx vitest run", "vitest"),
    ("npx jest", "jest"),
    ("go test ./...", "go"),
    ("cargo test", "cargo"),
])
def test_test_framework_allowlist(command: str, framework: str) -> None:
    assert framework_of_command(command) == framework


@pytest.mark.parametrize("command", [
    "echo pytest", "cat package.json", "npm run build", "python script.py",
    "echo 'npm test'", "pytest --help | cat",
    "npm test && rm -rf build", "pytest -q; npm run build", "pytest --version",
])
def test_non_test_or_ambiguous_commands_are_not_test_facts(command: str) -> None:
    assert framework_of_command(command) is None


def test_claude_transcript_attaches_safe_facts_without_task_text() -> None:
    line = json.dumps({
        "type": "assistant", "sessionId": "s1", "timestamp": "1970-01-01T00:16:40Z",
        "message": {"content": [{"type": "tool_use", "id": "t1",
                                  "name": "TodoWrite", "input": {"todos": [
                                      {"content": "SECRET-TITLE", "status": "pending"},
                                  ]}}]},
    })
    event = parse_transcript_line(line)[0]
    assert event.summary == "更新任务清单"
    assert event.project_facts is not None
    assert event.project_facts.task_summary is not None
    assert "SECRET" not in json.dumps(event.project_facts.model_dump())


def test_codex_update_plan_arguments_are_parsed_without_leaking_steps() -> None:
    payload = {
        "type": "function_call", "call_id": "c1", "name": "update_plan",
        "arguments": json.dumps({"plan": [
            {"step": "SECRET-STEP", "status": "pending"},
        ]}),
    }
    event = _events_of_response_item(
        "response_item", "function_call", payload, "1970-01-01T00:16:40Z", None)[0]
    assert event.project_facts is not None
    assert event.project_facts.plan_status is not None
    assert "SECRET" not in json.dumps(event.project_facts.model_dump())


def test_tracker_pairs_recognized_test_start_and_result() -> None:
    tracker = ProgressTracker()
    start = facts_from_tool_use(
        "Bash", {"command": "python -m pytest -q"}, observed_at=NOW)
    tracker.observe_project_facts(UnifiedEvent(
        agent="claude-code", session="s1", event="tool_use", tool="Bash",
        tool_use_id="t1", ts="1970-01-01T00:16:40Z", project_facts=start,
    ))
    tracker.observe_project_facts(UnifiedEvent(
        agent="claude-code", session="s1", event="tool_result", tool=None,
        tool_use_id="t1", ts="1970-01-01T00:16:41Z", is_error=False,
        status_code=0,
    ))
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.project_test == {
        "framework": "pytest", "status": "passed", "exit_code": 0,
        "started_at": NOW, "finished_at": NOW + 1,
    }


def test_advisor_returns_safe_task_plan_and_test_facts() -> None:
    state = SimpleNamespace(
        agent="claude-code", session="s1", workspace=r"C:\work\alpha",
        light="running", last_event_at=NOW, last_activity_at=NOW,
        round_kinds={}, waiting_kind="", background_status="clear",
        background_tasks=0, background_crons=0, completion_summary_status="",
        completion_summary="", last_round=None, pending_failures={},
        project_tasks={"total": 2, "pending": 1, "in_progress": 0,
                       "completed": 1, "observed_at": NOW},
        project_plan={"state": "in_progress", "step_count": 2, "observed_at": NOW},
        project_test={"framework": "pytest", "status": "failed", "exit_code": 1,
                      "started_at": NOW - 2, "finished_at": NOW - 1},
    )
    tracker = SimpleNamespace(sessions=lambda: [state])
    approval = SimpleNamespace(advisor_pending_rows=lambda: [])
    result = ProjectContextProvider(tracker=tracker, approval=approval, now=lambda: NOW).snapshot(
        question="进展和测试如何", scope="next_steps")
    assert result["facts"]["tasks"]["total"] == 2
    assert result["facts"]["plan"] == {
        "state": "in_progress", "step_count": 2, "observed_at": NOW,
    }
    assert result["facts"]["tests"]["status"] == "failed"
    assert "SECRET" not in json.dumps(result, ensure_ascii=False)


def test_advisor_tests_scope_degrades_when_no_test_was_observed() -> None:
    state = SimpleNamespace(
        agent="claude-code", session="s1", workspace=r"C:\work\alpha",
        light="idle", last_event_at=NOW, last_activity_at=NOW,
        round_kinds={}, waiting_kind="", background_status="clear",
        background_tasks=0, background_crons=0, completion_summary_status="",
        completion_summary="", last_round=None, pending_failures={},
    )
    tracker = SimpleNamespace(sessions=lambda: [state])
    approval = SimpleNamespace(advisor_pending_rows=lambda: [])
    result = ProjectContextProvider(tracker=tracker, approval=approval, now=lambda: NOW).snapshot(
        question="测试结果如何", scope="tests")
    assert result["facts"] == {"tests": {"status": "unknown"}}
    assert any("尚未观察到可识别的测试结果" in item for item in result["limitations"])


def test_codex_failed_turn_is_an_error_not_a_normal_boundary() -> None:
    from plugin.plugins.agent_deskmate.adapters.codex_history import _turn_event

    row = {
        "row_id": 4, "thread_id": "s1", "turn_id": "t1",
        "rollout_ordinal": 1, "status": "failed",
        "started_at": 1_000_000, "completed_at": 1_001_000,
        "duration_ms": 1000,
    }
    event = _turn_event(row)
    assert event is not None
    assert event.event == "error"
    assert event.is_error is True


def test_codex_in_progress_turn_is_not_a_completion_boundary() -> None:
    from plugin.plugins.agent_deskmate.adapters.codex_history import _turn_event

    row = {
        "row_id": 4, "thread_id": "s1", "turn_id": "t1",
        "rollout_ordinal": 1, "status": "inProgress",
        "started_at": 1_000_000, "completed_at": 0,
        "duration_ms": 0,
    }
    assert _turn_event(row) is None
