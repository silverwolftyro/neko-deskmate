"""2026-12-01 UI 改版：聊天审批卡 + Agent hub 的最终形状。"""
from __future__ import annotations

from types import SimpleNamespace

from plugin.plugins.agent_deskmate.approval import (
    ACTION_APPROVE,
    ACTION_DENY,
    ACTION_EXPLAIN,
    build_card_html,
    compact_path,
)
from plugin.plugins.agent_deskmate.waiting_view import (
    WAITING_CSS,
    ApprovalRow,
    SessionCard,
    WaitingState,
    build_waiting_html,
    session_cards,
)


def _card(**overrides) -> str:
    base = dict(
        subject="你",
        tool_summary="Bash: rm -rf ./build",
        session_id="sess-12345678",
        working_directory=r"D:\demo\neko-deskmate",
        command="rm -rf ./build",
        risk="high",
        action_class="delete",
        agent="codex",
        timeout_seconds=570,
    )
    base.update(overrides)
    return build_card_html(**base)


def _row(rid: str = "r1", risk: str = "notice") -> ApprovalRow:
    return ApprovalRow(request_id=rid, text="Bash: echo ok",
                       working_directory=r"D:\work\proj", risk=risk,
                       command_length=12, wait_age=30.0)


def _waiting_card(agent: str, session: str, risk: str) -> SessionCard:
    return SessionCard(agent=agent, session=session, status="waiting",
                       elapsed=10.0, summary="", approvals=(_row(risk=risk),),
                       workspace=r"D:\work\proj")


# ── 聊天审批卡 ────────────────────────────────────────────────────────

def test_header_names_the_agent_and_has_a_status_badge() -> None:
    html = _card(agent="codex")
    assert "Codex 想执行" in html
    assert 'class="status-badge"' in html
    assert "待你决定" in html


def test_footer_says_expiry_not_auto_reject() -> None:
    html = _card(timeout_seconds=570)
    assert "9:30 后到期" in html
    assert "自动拒绝" not in html


def test_long_path_is_compacted_but_full_path_is_one_click_away() -> None:
    path = r"D:\demo\workspace\packages\application\frontend\src\features\agent-deskmate\plugin\plugins\agent_deskmate"
    html = _card(working_directory=path, command="echo ok")
    assert "看全部" in html
    assert "<details" in html
    assert path in html
    assert compact_path(path) != path
    assert "…" in compact_path(path)


def test_risk_banner_is_above_the_summary() -> None:
    html = _card(risk="critical", action_class="delete")
    assert html.index('class="risk"') < html.index('class="fact"')


def test_decision_row_has_only_allow_and_deny() -> None:
    html = _card()
    row_start = html.index('display:flex;flex-wrap:wrap;gap:4px')
    row_end = html.index("</div>", row_start)
    row = html[row_start:row_end]
    assert ACTION_APPROVE in row and ACTION_DENY in row
    assert ACTION_EXPLAIN not in row
    assert html.index(ACTION_EXPLAIN) > row_end


# ── Agent hub ─────────────────────────────────────────────────────────

def test_hub_expands_only_one_waiting_card() -> None:
    state = WaitingState(cards=(
        _waiting_card("codex", "s1", "critical"),
        _waiting_card("claude-code", "s2", "notice"),
    ), notices=())
    html = build_waiting_html(state)
    assert html.count('class="session expanded') == 1
    assert html.count('class="session collapsed') == 1


def test_hub_sorts_the_highest_risk_first() -> None:
    now = 1000.0
    sessions = [
        SimpleNamespace(agent="codex", session="low", last_event_at=now - 5,
                        light="idle", rounds=0, workspace=r"D:\low",
                        open_actions={}),
        SimpleNamespace(agent="codex", session="high", last_event_at=now - 5,
                        light="idle", rounds=0, workspace=r"D:\high",
                        open_actions={}),
    ]
    approvals = [
        {"state": "pending", "agent": "codex", "session_id": "low",
         "tool_summary": "Bash: echo low", "working_directory": r"D:\low",
         "risk": "notice", "created_at": now - 10},
        {"state": "pending", "agent": "codex", "session_id": "high",
         "tool_summary": "Bash: rm -rf x", "working_directory": r"D:\high",
         "risk": "critical", "created_at": now - 10},
    ]
    cards = session_cards(approvals=approvals, sessions=sessions, now=now)
    assert cards[0].session == "high"


def test_hub_never_offers_wide_authorization() -> None:
    row = _row(risk="notice")
    assert set(row.buttons) == {"once_r1", "deny_r1", "explain_r1"}


def test_hub_collapsed_row_has_no_workspace_or_resume_dump() -> None:
    card = SessionCard(agent="claude-code", session="s1", status="running",
                       elapsed=10.0, summary="跑测试",
                       approvals=(), workspace=r"D:\very\long\workspace",
                       resume="claude --resume s1")
    html = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert 'class="session collapsed' in html
    assert "在目录" not in html
    assert "claude --resume" not in html


def test_hub_css_has_internal_height_limit_and_theme_vars() -> None:
    assert "max-height: 360px" in WAITING_CSS
    assert "overflow: auto" in WAITING_CSS
    assert "--neko-popup-error" in WAITING_CSS
    assert "--neko-popup-accent" in WAITING_CSS
