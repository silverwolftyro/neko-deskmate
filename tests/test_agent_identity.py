"""Agent attribution prefixes stay consistent across user-visible surfaces."""
from __future__ import annotations

from types import SimpleNamespace

from plugin.plugins.agent_deskmate.agent_identity import (
    agent_display,
    with_agent_prefix,
)
from plugin.plugins.agent_deskmate.progress import Light, Role
from plugin.plugins.agent_deskmate.tracker import Notice, ProgressTracker


def test_agent_display_uses_known_names_and_preserves_unknown_ids() -> None:
    assert agent_display("claude-code") == "Claude Code"
    assert agent_display("codex") == "Codex"
    assert agent_display("custom-agent") == "custom-agent"
    assert agent_display("") == "未知 Agent"


def test_agent_prefix_is_idempotent() -> None:
    assert with_agent_prefix("claude-code", "是") == "[Claude Code] 是"
    assert with_agent_prefix("claude-code", "[Claude Code] 是") == "[Claude Code] 是"
    assert with_agent_prefix("", "是") == "[未知 Agent] 是"


def test_short_notice_gets_agent_prefix() -> None:
    notice = Notice(
        role=Role.BOUNDARY, light=Light.IDLE, agent="claude-code", session="s",
        who="proj", headline="是", detail="", at=1.0, fingerprint="f",
    )
    assert notice.display_headline() == "[Claude Code] 是"
    assert notice.lines() == ("[Claude Code] 是",)


def test_tracker_headline_keeps_project_after_agent_prefix() -> None:
    tracker = ProgressTracker()
    state = SimpleNamespace(agent="codex", workspace="D:/work/proj")
    assert tracker._headline(state, "是") == "[Codex] proj 是"


def test_plan_explanation_names_the_actual_agent() -> None:
    from plugin.plugins.agent_deskmate.approval_cards import (
        build_plan_explain_html,
        plan_review_explanation,
    )

    explanation = plan_review_explanation(
        plan="# Plan\n- inspect", agent="codex",
        working_directory="D:/work/proj", session_id="s1",
    )
    html = build_plan_explain_html(explanation)
    assert "Codex 继续修改计划" in html
    assert "Claude Code 继续修改计划" not in html
