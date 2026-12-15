"""YUI project advisor phase 0/1: contract, isolation, privacy, no side effects."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from plugin.plugins.agent_deskmate import AgentDeskmatePlugin
from plugin.plugins.agent_deskmate import approval as approval_module
from plugin.plugins.agent_deskmate.approval import ApprovalGateway
from plugin.plugins.agent_deskmate.project_advisor import (
    TOOL_DESCRIPTION,
    TOOL_NAME,
    TOOL_PARAMETERS,
    ProjectContextProvider,
    validate_advisor_request,
)

NOW = 1_000.0


class _Logger:
    def __init__(self) -> None:
        self.warnings: list[str] = []

    def warning(self, message: str, *args: object) -> None:
        self.warnings.append(message.format(*args))


def _state(
    session: str = "s1",
    *,
    agent: str = "claude-code",
    workspace: str | None = r"C:\work\alpha",
    light: str = "running",
    age: float = 10.0,
    kinds: dict[str, int] | None = None,
    waiting_kind: str = "",
    background_status: str = "clear",
    background_tasks: int = 0,
    background_crons: int = 0,
    completion_status: str = "",
    completion_summary: str = "",
    last_round: tuple | None = None,
    pending_failures: dict | None = None,
):
    return SimpleNamespace(
        agent=agent,
        session=session,
        workspace=workspace,
        light=light,
        last_event_at=NOW - age,
        last_activity_at=NOW - age,
        round_kinds=dict(kinds or {}),
        waiting_kind=waiting_kind,
        background_status=background_status,
        background_tasks=background_tasks,
        background_crons=background_crons,
        completion_summary_status=completion_status,
        completion_summary=completion_summary,
        last_round=last_round,
        pending_failures=dict(pending_failures or {}),
    )


class _Tracker:
    def __init__(self, states) -> None:
        self._states = list(states)
        self.calls = 0

    def sessions(self):
        self.calls += 1
        return list(self._states)


class _Approval:
    def __init__(self, rows=(), *, error: Exception | None = None) -> None:
        self._rows = list(rows)
        self._error = error
        self.calls = 0

    def advisor_pending_rows(self):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return list(self._rows)


def _provider(states, approvals=(), *, now=NOW, stale_after=900.0):
    tracker = _Tracker(states)
    approval = _Approval(approvals)
    return ProjectContextProvider(
        tracker=tracker,
        approval=approval,
        now=lambda: now,
        stale_after=stale_after,
    ), tracker, approval


def _snapshot(states, approvals=(), **kwargs):
    provider, _, _ = _provider(states, approvals, **kwargs)
    return provider.snapshot(question="进展如何？")


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


# ── 1. Contract / registration ────────────────────────────────────────────


def test_tool_contract_is_narrow_and_requires_a_question() -> None:
    assert TOOL_NAME == "ask_project_advisor"
    assert TOOL_PARAMETERS["required"] == ["question"]
    assert TOOL_PARAMETERS["additionalProperties"] is False
    assert TOOL_PARAMETERS["properties"]["question"]["minLength"] == 1
    assert set(TOOL_PARAMETERS["properties"]["scope"]["enum"]) == {
        "status", "progress", "risks", "tests", "next_steps",
    }
    assert "闲聊" in TOOL_DESCRIPTION
    assert "审批确认" in TOOL_DESCRIPTION
    assert "不执行" in TOOL_DESCRIPTION
    assert "不审批" in TOOL_DESCRIPTION
    assert "任务清单" in TOOL_DESCRIPTION
    assert "测试结果" in TOOL_DESCRIPTION


def test_tool_registers_only_as_an_llm_tool() -> None:
    meta = getattr(AgentDeskmatePlugin.ask_project_advisor,
                   "__neko_llm_tool_meta__", None)
    assert meta is not None
    assert meta.name == TOOL_NAME
    assert meta.role is None
    assert getattr(AgentDeskmatePlugin.ask_project_advisor,
                   "__neko_event_meta__", None) is None


@pytest.mark.parametrize("question", ["", "   \n\t", None, 3, "x" * 501])
def test_question_validation_rejects_empty_or_invalid_values(question) -> None:
    with pytest.raises(ValueError):
        validate_advisor_request(question=question)


def test_request_validation_rejects_path_shaped_project() -> None:
    with pytest.raises(ValueError):
        validate_advisor_request(question="进展如何", project=r"C:\work\alpha")
    with pytest.raises(ValueError):
        validate_advisor_request(question="进展如何", project=r"\\server\share")
    with pytest.raises(ValueError):
        validate_advisor_request(question="进展如何", project="work/alpha")


# ── 2. Project / session isolation ───────────────────────────────────────


def test_single_project_is_selected_without_a_selector() -> None:
    result = _snapshot([_state("s1"), _state("s2", light="idle")])
    assert result["target"] == {"kind": "project"}
    assert result["facts"]["status"] == "running"


def test_multiple_projects_require_disambiguation_before_approval_read() -> None:
    provider, tracker, approval = _provider([
        _state("s1", workspace=r"C:\work\alpha"),
        _state("s2", workspace=r"C:\work\beta"),
    ])
    result = provider.snapshot(question="进展如何")
    assert result["target"] == {"kind": "ambiguous", "project_count": 2}
    assert result["facts"] == {}
    assert tracker.calls == 1
    assert approval.calls == 0
    assert "多个项目" in " ".join(result["limitations"])


def test_project_name_selects_only_the_matching_workspace() -> None:
    provider, _, approval = _provider([
        _state("s1", workspace=r"C:\work\alpha"),
        _state("s2", workspace=r"C:\work\beta"),
    ], [{"agent": "claude-code", "session_id": "s2",
         "risk": "high", "action_class": "delete"}])
    result = provider.snapshot(question="alpha 进展如何", project="alpha")
    assert result["target"] == {"kind": "project"}
    assert result["facts"]["approvals"]["pending"] == 0
    assert approval.calls == 1


def test_same_basename_in_different_roots_is_ambiguous() -> None:
    result = _snapshot([
        _state("s1", workspace=r"C:\one\alpha"),
        _state("s2", workspace=r"D:\two\alpha"),
    ])
    assert result["target"] == {"kind": "ambiguous", "project_count": 2}


def test_exact_session_selects_one_session() -> None:
    provider, _, _ = _provider([
        _state("s1", workspace=r"C:\work\alpha"),
        _state("s2", workspace=r"C:\work\alpha"),
    ])
    result = provider.snapshot(question="s1 进展如何", session="s1")
    assert result["target"] == {"kind": "session"}
    assert result["facts"]["status"] == "running"


def test_same_session_across_agents_is_ambiguous() -> None:
    result = _snapshot([
        _state("same", agent="claude-code", workspace=r"C:\work\alpha"),
        _state("same", agent="codex", workspace=r"C:\work\beta"),
    ])
    provider, _, _ = _provider([
        _state("same", agent="claude-code", workspace=r"C:\work\alpha"),
        _state("same", agent="codex", workspace=r"C:\work\beta"),
    ])
    result = provider.snapshot(question="这个会话进展如何", session="same")
    assert result["target"] == {"kind": "ambiguous", "project_count": 2}
    assert result["facts"] == {}


def test_project_and_session_conflict_returns_no_facts() -> None:
    provider, _, approval = _provider([
        _state("s1", workspace=r"C:\work\alpha"),
        _state("s2", workspace=r"C:\work\beta"),
    ])
    result = provider.snapshot(question="进展如何", project="alpha", session="s2")
    assert result["target"] == {"kind": "none"}
    assert result["facts"] == {}
    assert approval.calls == 0


def test_missing_workspaces_are_not_merged() -> None:
    result = _snapshot([
        _state("s1", workspace=None),
        _state("s2", workspace=None),
    ])
    assert result["target"] == {"kind": "ambiguous", "project_count": 2}


def test_workspace_normalization_is_lexical_and_case_insensitive() -> None:
    result = _snapshot([
        _state("s1", workspace=r"C:\Work\Alpha"),
        _state("s2", workspace="c:/work/alpha/"),
    ])
    assert result["target"] == {"kind": "project"}
    assert result["facts"]["status"] == "running"


def test_privacy_canaries_never_leave_the_provider() -> None:
    session_id = "123e4567-e89b-12d3-a456-426614174000"
    result = _snapshot(
        [_state(session_id, workspace=r"C:\Users\demo\secret-project")],
        [{"agent": "claude-code", "session_id": session_id,
          "risk": "high", "action_class": "delete",
          "request_id": "CANARY-REQUEST", "tool_summary": "CANARY-COMMAND"}],
    )
    serialized = _json(result)
    for canary in (
        "CANARY-REQUEST", "CANARY-COMMAND", session_id,
        r"C:\Users\demo\secret-project", "secret-project",
    ):
        assert canary not in serialized


# ── 3. Safe facts ────────────────────────────────────────────────────────


def test_status_and_current_step_use_fixed_safe_categories() -> None:
    result = _snapshot([
        _state("s1", light="error", kinds={"Edit": 4, "Bash": 1}),
        _state("s2", light="running", kinds={"Bash": 9}),
    ])
    assert result["facts"]["status"] == "error"
    assert result["facts"]["current_step"] == "修改文件"
    assert "Bash" not in _json(result)


def test_unknown_tool_kind_is_safely_downgraded() -> None:
    result = _snapshot([_state(kinds={"SecretInternalToolName": 3})])
    assert result["facts"]["current_step"] == "其他工具"
    assert "SecretInternalToolName" not in _json(result)


def test_completion_summary_is_redacted_and_uuid_is_removed() -> None:
    summary = (
        "已完成 C:\\Users\\demo\\alpha 的修改，联系 demo@example.com，"
        "会话 123e4567-e89b-12d3-a456-426614174000，TOKEN=sk-live-abc123"
    )
    result = _snapshot([_state(
        completion_status="ready", completion_summary=summary,
    )])
    text = result["facts"]["completion_summary"]["text"]
    assert "demo@example.com" not in text
    assert "123e4567-e89b-12d3-a456-426614174000" not in text
    assert "sk-live-abc123" not in text
    assert r"C:\Users\demo\alpha" not in text


def test_command_like_completion_summary_is_omitted() -> None:
    result = _snapshot([_state(
        completion_status="ready",
        completion_summary="$ rm -rf C:\\Users\\demo\\alpha",
    )])
    assert "text" not in result["facts"]["completion_summary"]
    assert any("完成摘要" in item for item in result["limitations"])


def test_relative_file_path_in_completion_summary_is_omitted() -> None:
    result = _snapshot([_state(
        completion_status="ready",
        completion_summary="已修改 src/agent_deskmate/project_advisor.py 并补充测试。",
    )])
    assert "text" not in result["facts"]["completion_summary"]
    assert any("完成摘要" in item for item in result["limitations"])


def test_failures_report_category_count_and_time_only() -> None:
    result = _snapshot([_state(pending_failures={
        ("Bash", "sub"): [NOW - 30, 2],
        ("Edit", "sub"): [NOW - 20, 1],
    })])
    assert result["facts"]["failures"] == [
        {"kind": "执行命令", "count": 2, "first_at": NOW - 30},
        {"kind": "修改文件", "count": 1, "first_at": NOW - 20},
    ]


def test_pending_approvals_are_filtered_and_counts_only() -> None:
    rows = [
        {"agent": "claude-code", "session_id": "s1", "risk": "high",
         "action_class": "delete", "tool_summary": "CANARY-COMMAND"},
        {"agent": "claude-code", "session_id": "s2", "risk": "low",
         "action_class": "edit", "tool_summary": "CANARY-OTHER"},
    ]
    result = _snapshot([_state("s1")], rows)
    assert result["facts"]["approvals"] == {"pending": 1}
    assert "CANARY" not in _json(result)


def test_tests_scope_is_explicitly_unknown_without_a_test_fact() -> None:
    provider, _, _ = _provider([_state()])
    result = provider.snapshot(question="测试结果如何", scope="tests")
    assert result["facts"] == {"tests": {"status": "unknown"}}
    assert any("尚未观察到可识别的测试结果" in item for item in result["limitations"])


def test_stale_snapshot_is_marked() -> None:
    result = _snapshot([_state(age=901)], now=NOW)
    assert any("可能已过期" in item for item in result["limitations"])


# ── 4. Degradation and zero side effects ─────────────────────────────────


def test_approval_failure_keeps_tracker_facts() -> None:
    tracker = _Tracker([_state()])
    approval = _Approval(error=OSError("CANARY-ERROR"))
    provider = ProjectContextProvider(tracker=tracker, approval=approval, now=lambda: NOW)
    result = provider.snapshot(question="进展如何")
    assert result["facts"]["status"] == "running"
    assert result["facts"]["approvals"]["pending"] == 0
    assert any("审批" in item for item in result["limitations"])
    assert "CANARY-ERROR" not in _json(result)


def test_entry_rejects_empty_question_before_reading_tracker() -> None:
    plugin = object.__new__(AgentDeskmatePlugin)
    tracker = _Tracker([_state()])
    plugin._tracker = tracker
    plugin._approval = _Approval([])
    plugin.logger = _Logger()
    result = asyncio.run(plugin.ask_project_advisor(question="   "))
    assert not result.is_ok()
    assert tracker.calls == 0


def test_entry_never_calls_push_ui_or_execution_surfaces() -> None:
    plugin = object.__new__(AgentDeskmatePlugin)
    plugin._tracker = _Tracker([_state()])
    plugin._approval = _Approval([])
    plugin.logger = _Logger()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("forbidden side effect")

    for name in (
        "push_message", "create_card", "create_view", "_sync_waiting_view",
        "dispatch_task", "_get_broadcaster",
    ):
        setattr(plugin, name, forbidden)

    result = asyncio.run(plugin.ask_project_advisor(question="进展如何"))
    assert result.is_ok()
    assert result.value["facts"]["status"] == "running"


def test_advisor_pending_rows_does_not_prune_or_read_command_fields(
    monkeypatch, patch_module_clock,
) -> None:
    gateway = object.__new__(ApprovalGateway)
    gateway._lock = threading.Lock()
    gateway._retention_seconds = 100.0

    def record(*, session: str, pending: bool, received_at: float, summary: str):
        return SimpleNamespace(
            request=SimpleNamespace(
                agent="claude-code", session_id=session,
                received_at=received_at, tool_summary=summary,
            ),
            is_pending=lambda: pending,
            severity="high",
            action_class="delete",
        )

    fresh = record(session="s1", pending=True, received_at=NOW - 1,
                   summary="CANARY-COMMAND")
    settled = record(session="s1", pending=False, received_at=NOW - 1,
                     summary="CANARY-SETTLED")
    stale = record(session="s2", pending=True, received_at=NOW - 101,
                   summary="CANARY-STALE")
    gateway._records = {("s1", "fresh"): fresh, ("s1", "settled"): settled,
                        ("s2", "stale"): stale}
    patch_module_clock(monkeypatch, approval_module, time=lambda: NOW)

    rows = gateway.advisor_pending_rows()
    assert rows == [{"agent": "claude-code", "session_id": "s1",
                     "risk": "high", "action_class": "delete"}]
    assert set(gateway._records) == {("s1", "fresh"), ("s1", "settled"), ("s2", "stale")}
    assert "CANARY" not in _json(rows)
