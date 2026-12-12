"""Hub 胶囊本体操作：关闭、限时忽视、安全覆盖与恢复。"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from plugin.plugins.agent_deskmate import AgentDeskmatePlugin
from plugin.plugins.agent_deskmate.background import BACKGROUND_ACTIVE
from plugin.plugins.agent_deskmate.tracker import ProgressTracker
from plugin.plugins.agent_deskmate.waiting_view import (
    HUB_RESTORE_ACTION,
    HUB_SNOOZE_SECONDS,
    IDLE_AFTER_SECONDS,
    WAITING_CSS,
    ApprovalRow,
    HubDismissal,
    SessionCard,
    WaitingState,
    _card_action_id,
    build_waiting_actions,
    build_waiting_html,
    hub_dismissal_hides,
    session_cards,
)
from plugin.sdk.plugin import Err, Ok


def _card(*, status="running", doing="", approvals=(), elapsed=10.0):
    return SessionCard(
        agent="claude-code", session="s1", status=status, elapsed=elapsed,
        summary="", approvals=approvals, doing=doing,
    )


def _session(*, now, doing="Bash", light="running", rounds=1):
    return SimpleNamespace(
        agent="claude-code", session="s1", light=light,
        last_event_at=now - 10, rounds=rounds, workspace=r"D:\work\proj",
        open_actions={doing: (doing, now)} if doing else {},
    )


def _approval():
    return {
        "request_id": "r1", "agent": "claude-code", "session_id": "s1",
        "state": "pending", "created_at": time.time() - 10,
        "tool_name": "Bash", "tool_summary": "Bash: echo ok",
        "working_directory": r"D:\work\proj", "risk": "notice",
    }


def test_close_tracks_activity_not_age() -> None:
    card = _card()
    dismissal = HubDismissal("close", card.activity_signature())
    assert hub_dismissal_hides(card, dismissal, 1000.0)
    assert hub_dismissal_hides(_card(elapsed=999.0), dismissal, 1000.0)
    assert not hub_dismissal_hides(_card(doing="正在读取文件"), dismissal, 1000.0)


def test_snooze_is_time_based_and_has_a_hard_boundary() -> None:
    card = _card()
    dismissal = HubDismissal("snooze", (), 1900.0)
    assert hub_dismissal_hides(_card(doing="正在编辑文件"), dismissal, 1899.0)
    assert not hub_dismissal_hides(card, dismissal, 1900.0)


@pytest.mark.parametrize("status", ["waiting", "error"])
def test_pending_and_error_cards_cannot_be_hidden(status: str) -> None:
    row = ApprovalRow(request_id="r1", text="x", working_directory="")
    card = _card(status=status, approvals=(row,) if status == "waiting" else ())
    assert not hub_dismissal_hides(card, HubDismissal("close", ()), 1000.0)


def test_session_cards_filters_closed_card_but_not_new_approval() -> None:
    now = time.time()
    sessions = [_session(now=now)]
    original = session_cards(approvals=[], sessions=sessions, now=now)[0]
    dismissals = {("claude-code", "s1"): HubDismissal(
        "close", original.activity_signature())}
    assert session_cards(approvals=[], sessions=sessions, now=now,
                         dismissals=dismissals) == ()
    visible = session_cards(approvals=[_approval()], sessions=sessions,
                            now=now, dismissals=dismissals)
    assert len(visible) == 1 and visible[0].waiting


def test_capsule_has_transparent_toggle_and_no_visible_default_buttons() -> None:
    card = _card()
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert '<div class="session collapsed manage-menu run">' in markup
    assert '<details class="session' not in markup
    summary_end = markup.index('<div class="row manage">')
    toggle_id = _card_action_id(card, "toggle")
    assert f'data-neko-action="{toggle_id}"' in markup[:summary_end]
    assert '<span class="capsule-chevron" aria-hidden="true">⌄</span>' in markup[:summary_end]
    assert ">展开<" not in markup[:summary_end]
    assert ">收起<" not in markup[:summary_end]
    assert f'data-neko-action="{_card_action_id(card, "close")}"' in markup[summary_end:]
    assert "关闭卡片" in markup and "忽视 15 分钟" in markup


def test_capsule_uses_three_lines_and_keeps_activity_visible() -> None:
    card = _card(doing="正在执行命令")
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert '<p class="who">claude-code</p>' in markup
    assert ('<p class="status-line"><span class="badge run">运行中</span>'
            '<span class="activity">正在执行命令</span></p>') in markup
    assert '<p class="meta">' not in markup
    assert "最近动静" not in markup
    capsule_css = WAITING_CSS.split(".manage-menu > .capsule", 1)[1].split(
        ".session.waiting", 1)[0]
    assert "text-overflow: ellipsis" not in capsule_css
    assert "top: 1px; right: 3px" in capsule_css
    assert "flex-direction: column" in capsule_css


def test_done_capsule_shows_recent_activity_instead_of_running_time() -> None:
    card = _card(status="done", elapsed=42.0)
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert '<p class="meta">最近动静 不到 1 分钟前</p>' in markup
    assert "正在处理当前任务" not in markup


def test_recovery_is_also_a_capsule_and_has_an_action() -> None:
    state = WaitingState(cards=(), notices=(), hidden_count=2)
    markup = build_waiting_html(state)
    assert '<details class="recovery">' in markup
    assert "已关闭或忽视 2 张卡片" in markup
    assert set(build_waiting_actions(state)) == {HUB_RESTORE_ACTION}


def test_manage_actions_are_bound_to_the_card_and_mode() -> None:
    card = _card()
    actions = build_waiting_actions(WaitingState(cards=(card,), notices=()))
    assert set(actions) == {_card_action_id(card, "toggle"),
                            _card_action_id(card, "close"),
                            _card_action_id(card, "snooze")}
    toggle = actions[_card_action_id(card, "toggle")]
    assert toggle["entry"] == "hub_toggle_card"
    assert toggle["args"] == {"agent": card.agent, "session": card.session,
                              "expanded": False}
    for mode in ("close", "snooze"):
        spec = actions[_card_action_id(card, mode)]
        assert spec["entry"] == "hub_dismiss_card"
        assert spec["args"] == {"agent": card.agent, "session": card.session,
                                "mode": mode}


def test_toggle_action_refreshes_and_preserves_open_state() -> None:
    host = _host()
    now = time.time()
    asyncio.run(host._sync_waiting_view(now))
    view_id = host._waiting_view_id
    view = host.ctx.get_view(view_id)
    result = asyncio.run(host.hub_toggle_card(
        "claude-code", "s1", False, {"view_id": view_id}))
    assert isinstance(result, Ok)
    assert not view.closed
    assert host._waiting_view_id == view_id
    assert host._hub_card_open[("claude-code", "s1")] is True
    assert 'class="session expanded manage-menu run"' in view.updates[-1]["html"]
    assert '<span class="capsule-chevron" aria-hidden="true">⌃</span>' in view.updates[-1]["html"]
    assert view.updates[-1]["actions"][_card_action_id(_card(), "toggle")]["args"]["expanded"] is True

    host._recent_notices = ["新的任务动态"]
    asyncio.run(host._sync_waiting_view(now + 1))
    assert 'class="session expanded manage-menu run"' in view.updates[-1]["html"]

    result = asyncio.run(host.hub_toggle_card(
        "claude-code", "s1", True, {"view_id": view_id}))
    assert isinstance(result, Ok)
    assert host._hub_card_open[("claude-code", "s1")] is False
    assert '<div class="session collapsed manage-menu run">' in view.updates[-1]["html"]


def test_done_card_past_grace_window_can_still_be_expanded() -> None:
    host = _host()
    old_now = time.time() - IDLE_AFTER_SECONDS - 60
    host._tracker = SimpleNamespace(
        sessions=lambda: [_session(now=old_now, doing="", light="idle", rounds=2)])
    asyncio.run(host._sync_waiting_view(time.time()))
    view_id = host._waiting_view_id
    view = host.ctx.get_view(view_id)
    assert 'class="session collapsed manage-menu complete"' in view.created["html"]

    result = asyncio.run(host.hub_toggle_card(
        "claude-code", "s1", False, {"view_id": view_id}))
    assert isinstance(result, Ok)
    assert host._hub_card_open[("claude-code", "s1")] is True
    assert 'class="session expanded manage-menu complete"' in view.updates[-1]["html"]


def test_dismiss_action_refreshes_immediately() -> None:
    host = _host()
    now = time.time()
    asyncio.run(host._sync_waiting_view(now))
    view_id = host._waiting_view_id
    result = asyncio.run(host.hub_dismiss_card(
        "claude-code", "s1", "close", {"view_id": view_id}))
    assert isinstance(result, Ok)
    view = host.ctx.get_view(view_id)
    assert "已关闭或忽视 1 张卡片" in view.updates[-1]["html"]
    assert HUB_RESTORE_ACTION in view.updates[-1]["actions"]


class _View:
    def __init__(self, view_id: str, fields: dict | None = None) -> None:
        self.id = view_id
        self.closed = False
        self.created = fields or {}
        self.updates: list[dict] = []

    async def close(self) -> None:
        self.closed = True

    async def update(self, **fields) -> None:
        self.updates.append(fields)


class _Ctx:
    def __init__(self) -> None:
        self.views: list[_View] = []

    async def create_view(self, **_fields) -> _View:
        view = _View(f"v{len(self.views) + 1}", _fields)
        self.views.append(view)
        return view

    def get_view(self, view_id: str, **_fields) -> _View:
        return next(view for view in self.views if view.id == view_id)


class _Logger:
    def info(self, *_args) -> None:
        pass

    def warning(self, *_args) -> None:
        pass

    def error(self, *_args) -> None:
        pass


def _host(*, approvals=(), doing="Bash"):
    host = AgentDeskmatePlugin.__new__(AgentDeskmatePlugin)
    now = time.time()
    host._approval = SimpleNamespace(snapshot=lambda: list(approvals))
    host._tracker = SimpleNamespace(sessions=lambda: [_session(now=now, doing=doing)])
    host._recent_notices = []
    host._waiting_view_on = True
    host._waiting_view_id = "v1"
    host._waiting_lanlan = None
    host._waiting_signature = None
    host._waiting_failed_at = 0.0
    host._last_config = {}
    host._hub_dismissals = {}
    host._hub_card_open = {}
    host.ctx = _Ctx()
    host.ctx.views.append(_View("v1"))
    host.logger = _Logger()
    return host


@pytest.mark.parametrize("mode,view_id,agent,session", [
    ("bad", "v1", "claude-code", "s1"),
    ("close", "v2", "claude-code", "s1"),
    ("close", "v1", "", "s1"),
    ("close", "v1", "claude-code", ""),
])
def test_dismiss_action_rejects_bad_requests(mode, view_id, agent, session) -> None:
    host = _host()
    result = asyncio.run(host.hub_dismiss_card(agent, session, mode,
                                               {"view_id": view_id}))
    assert isinstance(result, Err)
    assert host._hub_dismissals == {}


def test_dismiss_action_refuses_pending_approval() -> None:
    host = _host(approvals=[_approval()])
    result = asyncio.run(host.hub_dismiss_card(
        "claude-code", "s1", "close", {"view_id": "v1"}))
    assert isinstance(result, Err)
    assert host._hub_dismissals == {}


def test_close_then_restore_updates_the_same_view() -> None:
    host = _host()
    now = time.time()
    asyncio.run(host._sync_waiting_view(now))
    view_id = host._waiting_view_id
    result = asyncio.run(host.hub_dismiss_card(
        "claude-code", "s1", "close", {"view_id": view_id}))
    assert isinstance(result, Ok)
    asyncio.run(host._sync_waiting_view(now + 1))
    view = host.ctx.get_view(view_id)
    assert not view.closed
    assert "已关闭或忽视 1 张卡片" in view.updates[-1]["html"]
    assert HUB_RESTORE_ACTION in view.updates[-1]["actions"]
    result = asyncio.run(host.hub_restore_cards({"view_id": view_id}))
    assert isinstance(result, Ok)
    asyncio.run(host._sync_waiting_view(now + 2))
    assert "manage-menu" in view.updates[-1]["html"]
    assert HUB_RESTORE_ACTION not in view.updates[-1]["actions"]


def test_restore_all_accepts_stale_view_and_refreshes() -> None:
    host = _host()
    now = time.time()
    asyncio.run(host._sync_waiting_view(now))
    view_id = host._waiting_view_id
    asyncio.run(host.hub_dismiss_card(
        "claude-code", "s1", "close", {"view_id": view_id}))
    asyncio.run(host._sync_waiting_view(now + 1))
    result = asyncio.run(host.hub_restore_cards({"view_id": "stale-view"}))
    assert isinstance(result, Ok)
    assert host._hub_dismissals == {}
    assert "manage-menu" in host.ctx.get_view(view_id).updates[-1]["html"]
    assert HUB_RESTORE_ACTION not in host.ctx.get_view(view_id).updates[-1]["actions"]


def test_snooze_expiry_restores_card() -> None:
    host = _host()
    now = time.time()
    asyncio.run(host._sync_waiting_view(now))
    view_id = host._waiting_view_id
    asyncio.run(host.hub_dismiss_card("claude-code", "s1", "snooze",
                                      {"view_id": view_id}))
    key = ("claude-code", "s1")
    record = host._hub_dismissals[key]
    assert record.until >= now + HUB_SNOOZE_SECONDS
    asyncio.run(host._sync_waiting_view(now + 1))
    host._hub_dismissals[key] = HubDismissal("snooze", record.activity, now - 1)
    asyncio.run(host._sync_waiting_view(now + 2))
    assert key not in host._hub_dismissals
    assert "manage-menu" in host.ctx.get_view(view_id).updates[-1]["html"]


def test_new_activity_retires_close_dismissal() -> None:
    host = _host(doing="Bash")
    now = time.time()
    asyncio.run(host._sync_waiting_view(now))
    view_id = host._waiting_view_id
    asyncio.run(host.hub_dismiss_card("claude-code", "s1", "close",
                                      {"view_id": view_id}))
    host._tracker = SimpleNamespace(sessions=lambda: [_session(now=now, doing="Edit")])
    asyncio.run(host._sync_waiting_view(now + 1))
    assert host._hub_dismissals == {}
    assert "manage-menu" in host.ctx.get_view(view_id).updates[-1]["html"]


def test_confirm_background_end_requires_stale_card_and_updates_tracker() -> None:
    host = _host()
    now = time.time()
    host._tracker = ProgressTracker()
    host._tracker.observe_stop("claude-code", "s1", now - 1801,
                               BACKGROUND_ACTIVE, tasks=1)
    host._last_config = {"progress": {"background_silence_seconds": 1800}}

    rejected = asyncio.run(host.hub_confirm_background_end(
        "claude-code", "s1", {"view_id": "wrong"}))
    assert isinstance(rejected, Err)
    assert host._tracker.state_of("claude-code", "s1").background_status == BACKGROUND_ACTIVE

    result = asyncio.run(host.hub_confirm_background_end(
        "claude-code", "s1", {"view_id": "v1"}))
    assert isinstance(result, Ok)
    state = host._tracker.state_of("claude-code", "s1")
    assert state.background_status == "clear"
    assert state.light == "waiting"
