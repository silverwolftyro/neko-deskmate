from __future__ import annotations

import time

from plugin.plugins.agent_deskmate.configuration import _hub_card_mode
from plugin.plugins.agent_deskmate.hub_card_view import normalize_hub_card_mode
from plugin.plugins.agent_deskmate.progress import Role, Signal
from plugin.plugins.agent_deskmate.tracker import Light, ProgressTracker, SessionState
from plugin.plugins.agent_deskmate.waiting_view import (
    WaitingState,
    build_waiting_actions,
    build_waiting_html,
    session_cards,
)


def _state(agent: str = "claude-code") -> SessionState:
    now = time.time()
    state = SessionState(
        agent=agent, session="s1", workspace=r"D:\work\neko",
        intent_user_task="整理 README 并跑测试", light=Light.RUNNING,
        last_event_at=now, last_activity_at=now, rounds=1,
    )
    state.subagent_seen["abcdef1234567890"] = now - 5
    state.subagent_activity_kind["abcdef1234567890"] = "Read"
    return state


def test_card_mode_defaults_and_migration_are_safe() -> None:
    assert normalize_hub_card_mode(None) == "minimal"
    assert normalize_hub_card_mode("tree") == "tree"
    assert normalize_hub_card_mode("unknown") == "minimal"
    assert _hub_card_mode({"progress": {}}) == "minimal"
    assert _hub_card_mode({"progress": {"hub_task_card_mode": "tree"}}) == "tree"


def test_minimal_mode_never_renders_subtree_entry() -> None:
    card = session_cards(
        approvals=[], sessions=[_state()], now=time.time(), card_mode="minimal")[0]
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert card.subagents == ()
    assert "dmh-sub-toggle" not in markup
    assert "dmh-subs" not in markup


def test_tree_mode_renders_claude_subagents_with_unknown_status() -> None:
    card = session_cards(
        approvals=[], sessions=[_state()], now=time.time(), card_mode="tree")[0]
    state = WaitingState(
        cards=(card,), notices=(), open_subs=(("claude-code", "s1", True),))
    markup = build_waiting_html(state)
    assert "dmh-sub-toggle" in markup
    assert "dmh-subs" in markup
    assert "agent-abcdef12" in markup
    assert "查阅文件" in markup
    assert "未知" in markup
    assert "运行中" not in markup.split("dmh-subs", 1)[1]


def test_tree_mode_marks_failed_subagent_as_error() -> None:
    session = _state()
    session.subagent_fail["abcdef1234567890"] = 2
    card = session_cards(
        approvals=[], sessions=[session], now=time.time(), card_mode="tree")[0]
    markup = build_waiting_html(WaitingState(
        cards=(card,), notices=(), open_subs=(("claude-code", "s1", True),)))
    assert "异常" in markup
    assert "dmh-dot error" in markup


def test_codex_and_dsh_never_attach_unproven_subagents() -> None:
    for agent in ("codex", "dsh"):
        card = session_cards(
            approvals=[], sessions=[_state(agent)], now=time.time(),
            card_mode="tree")[0]
        assert card.subagents == ()
        markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
        assert "dmh-sub-toggle" not in markup


def test_subagent_activity_does_not_advance_parent_stage() -> None:
    tracker = ProgressTracker()
    now = time.time()
    tracker.feed(Signal(
        role=Role.ACTION, agent="claude-code", session="s1", workspace=None,
        at=now, action_id="a1", kind="Read"))
    parent = tracker.sessions()[0]
    before = (parent.stage_task, parent.stage_kind, parent.last_activity_at)
    tracker.feed(Signal(
        role=Role.ACTIVITY, agent="claude-code", session="s1", workspace=None,
        at=now + 1, kind="Read", subagent_id="abc123"))
    parent = tracker.sessions()[0]
    assert (parent.stage_task, parent.stage_kind, parent.last_activity_at) == before
    assert parent.subagent_activity_kind["abc123"] == "Read"


def test_running_without_open_tool_uses_lead_then_honest_fallback() -> None:
    session = _state()
    session.intent_agent_lead = "我会先检查 Hub 渲染入口，再补回归测试。"
    card = session_cards(
        approvals=[], sessions=[session], now=time.time(), card_mode="minimal")[0]
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert "检查 Hub 渲染入口" in markup
    assert "等待新活动" not in markup

    session.intent_agent_lead = ""
    card = session_cards(
        approvals=[], sessions=[session], now=time.time(), card_mode="minimal")[0]
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert "正在处理当前任务" in markup
    assert "等待新活动" not in markup


def test_goal_and_action_are_cleaned_and_specific() -> None:
    session = _state()
    session.intent_user_task = (
        '检查一下 <placeholder_content id="7fd0aafb" /> '
        '<pasted_content id="7fd7">private pasted body</pasted_content>')
    session.intent_agent_lead = "我会先检查 Hub 渲染入口，再补回归测试。"
    session.open_actions = {"a": ("Bash", time.time())}
    card = session_cards(
        approvals=[], sessions=[session], now=time.time(), card_mode="minimal")[0]
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert "检查一下" in markup
    assert "placeholder_content" not in markup
    assert "pasted_content" not in markup
    assert "private pasted body" not in markup
    assert "检查 Hub 渲染入口" in markup
    assert "执行命令 · Bash" not in markup

    session.intent_agent_lead = ""
    card = session_cards(
        approvals=[], sessions=[session], now=time.time(), card_mode="minimal")[0]
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert "执行命令 · Bash" in markup


def test_tree_toggle_action_is_independent_from_card_toggle() -> None:
    card = session_cards(
        approvals=[], sessions=[_state()], now=time.time(), card_mode="tree")[0]
    actions = build_waiting_actions(WaitingState(cards=(card,), notices=()))
    toggle = next(spec for spec in actions.values()
                  if spec["entry"] == "hub_toggle_subagents")
    assert toggle["args"] == {
        "agent": "claude-code", "session": "s1", "expanded": False}
