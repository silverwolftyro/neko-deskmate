"""Hub 紧凑布局、状态层级与默认折叠流水。"""
from __future__ import annotations

from types import SimpleNamespace

from plugin.plugins.agent_deskmate.waiting_view import (
    WAITING_CSS,
    SessionCard,
    WaitingState,
    build_waiting_html,
    session_cards,
)


def _card(status: str) -> SessionCard:
    return SessionCard(agent="claude-code", session="s1", status=status,
                       elapsed=10.0, summary="", approvals=(),
                       workspace=r"D:\work\proj")


def test_recent_events_are_a_closed_native_disclosure() -> None:
    markup = build_waiting_html(WaitingState(
        cards=(_card("running"),), notices=("任务完成", "失败已恢复")))
    assert '<details class="log"><summary>最近发生 · 2</summary>' in markup
    assert '<details class="log" open' not in markup
    assert "任务完成" in markup


def test_stopped_cards_have_a_distinct_dashed_visual_state() -> None:
    markup = build_waiting_html(WaitingState(cards=(_card("stopped"),), notices=()))
    assert 'class="session dmh collapsed manage-menu muted" data-tone="muted" data-status="stopped"' in markup
    assert '<span class="dmh-chip muted">已停止</span>' in markup
    assert '.session.dmh[data-status="stopped"]' in WAITING_CSS
    assert "border-style: dashed" in WAITING_CSS


def test_active_sessions_sort_ahead_of_newer_dormant_sessions() -> None:
    now = 1000.0
    sessions = [
        SimpleNamespace(agent="claude-code", session="done", light="idle",
                        last_event_at=now, rounds=1, workspace="", open_actions={}),
        SimpleNamespace(agent="claude-code", session="running", light="running",
                        last_event_at=now - 100, rounds=1, workspace="", open_actions={}),
        SimpleNamespace(agent="claude-code", session="idle", light="idle",
                        last_event_at=now, rounds=0, workspace="", open_actions={}),
    ]
    cards = session_cards(approvals=[], sessions=sessions, now=now)
    assert cards[0].session == "running"
    assert {card.session for card in cards[1:]} == {"done", "idle"}


def test_compact_css_keeps_stability_and_narrow_screen_fallback() -> None:
    assert "section { padding: 8px;" in WAITING_CSS
    assert "max-height: min(560px, 58vh)" not in WAITING_CSS
    assert "overflow-y: visible" in WAITING_CSS
    assert "max-height: 3.6em" in WAITING_CSS
    assert "max-height: min(360px, 42vh)" not in WAITING_CSS
    assert "text-overflow: ellipsis" in WAITING_CSS
    assert "@media (max-width: 420px)" in WAITING_CSS
    assert "scrollbar-gutter: stable" in WAITING_CSS
    assert "white-space: nowrap" in WAITING_CSS
    assert "flex-shrink: 0" in WAITING_CSS
