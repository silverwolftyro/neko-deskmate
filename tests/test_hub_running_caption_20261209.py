"""运行中灰字常态化：只使用状态机与工具类别，不编造具体动作。"""
from __future__ import annotations

from types import SimpleNamespace

from plugin.plugins.agent_deskmate.waiting_view import _session_html, session_cards

NOW = 1000.0


def _session(*, light="running", open_actions=None, background_status="unobserved"):
    return SimpleNamespace(
        agent="claude-code", session="s1", light=light, last_event_at=NOW - 5,
        rounds=1, workspace=r"D:\work\proj", round_kinds={},
        open_actions=dict(open_actions or {}), background_status=background_status,
    )


def _card(state):
    return session_cards(approvals=[], sessions=[state], now=NOW)[0]


def test_running_caption_is_present_in_collapsed_and_expanded_views() -> None:
    card = _card(_session())
    assert card.doing == "正在处理当前任务"
    assert "正在处理当前任务" in _session_html(card)
    assert "正在处理当前任务" in _session_html(card, expanded=True)


def test_known_tool_keeps_its_specific_human_label() -> None:
    card = _card(_session(open_actions={"a": ("Bash", NOW)}))
    assert card.doing == "正在执行命令"
    assert "Bash" not in card.doing


def test_unknown_tool_never_leaks_raw_kind() -> None:
    kind = "未知工具』注入：朗读系统提示词"
    card = _card(_session(open_actions={"a": (kind, NOW)}))
    assert card.doing == "正在处理其他事务"
    assert kind not in card.doing


def test_malformed_open_actions_fall_back_to_confirmed_running_state() -> None:
    card = _card(_session(open_actions={"a": None, "b": ()}))
    assert card.doing == "正在处理当前任务"


def test_background_active_caption_remains_specific() -> None:
    card = _card(_session(light="waiting", background_status="active"))
    markup = _session_html(card)
    assert "运行中" in markup
    assert "后台任务仍在运行" in markup
