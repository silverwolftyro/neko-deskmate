"""「最近发生」下的已忽视活跃卡片管理区。"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from plugin.plugins.agent_deskmate import AgentDeskmatePlugin
from plugin.plugins.agent_deskmate.waiting_view import (
    HUB_RESTORE_ACTION,
    HUB_RESTORE_CARD_ENTRY,
    HubDismissal,
    SessionCard,
    WaitingState,
    _session_action_id,
    build_waiting_actions,
    build_waiting_html,
    ignored_card,
)
from plugin.sdk.plugin import Ok


def _card(*, agent="claude-code", session="s1", status="running",
          workspace=r"D:\work\proj", session_title=""):
    return SessionCard(agent=agent, session=session, status=status,
                       elapsed=10.0, summary="", approvals=(),
                       workspace=workspace, session_title=session_title,
                       doing="正在读取文件")


def test_ignored_summary_has_session_status_and_remaining_minutes() -> None:
    item = ignored_card(_card(), 1900.0, 1000.0)
    assert item.title == "Claude Code · s1"
    assert item.status == "运行中"
    assert item.detail == "正在读取文件"
    assert item.remaining_minutes == 15


def test_ignored_summary_prefers_official_session_title() -> None:
    item = ignored_card(_card(
        agent="dsh", session="session-abc123",
        session_title="DSH 评审任务卡片标题建议",
    ), 1900.0, 1000.0)
    assert item.title == "DSH 评审任务卡片标题建议"


def test_grey_area_is_after_recent_events_and_closed_by_default() -> None:
    item = ignored_card(_card(), 1900.0, 1000.0)
    state = WaitingState(cards=(), notices=("任务完成",), hidden_count=1,
                         ignored=(item,))
    markup = build_waiting_html(state)
    assert markup.index("最近发生") < markup.index('class="ignored"')
    assert '<details class="ignored">' in markup
    assert "已忽视但仍在运行 · 1 张" in markup
    assert markup.index("data-neko-action") > markup.index("</summary>")
    assert "已关闭或忽视" not in markup


def test_ignored_area_registers_per_card_and_global_restore() -> None:
    item = ignored_card(_card(), 1900.0, 1000.0)
    state = WaitingState(cards=(), notices=(), hidden_count=1, ignored=(item,))
    actions = build_waiting_actions(state)
    restore_id = _session_action_id(item.agent, item.session, "restore")
    assert actions[restore_id]["entry"] == HUB_RESTORE_CARD_ENTRY
    assert actions[restore_id]["args"] == {"agent": item.agent,
                                           "session": item.session}
    assert HUB_RESTORE_ACTION in actions


class _View:
    def __init__(self, view_id: str) -> None:
        self.id = view_id
        self.closed = False
        self.updates: list[dict] = []

    async def close(self) -> None:
        self.closed = True

    async def update(self, **fields) -> None:
        self.updates.append(fields)


class _Ctx:
    def __init__(self) -> None:
        self.views: list[_View] = []
        self.created: list[dict] = []

    async def create_view(self, **fields) -> _View:
        self.created.append(fields)
        view = _View(f"v{len(self.views) + 1}")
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


def _session(session: str, light: str, now: float):
    return SimpleNamespace(agent="claude-code", session=session, light=light,
                           last_event_at=now - 10, rounds=1, workspace="",
                           open_actions={}, waiting_kind="input")


def _host(*, approvals=()):
    host = AgentDeskmatePlugin.__new__(AgentDeskmatePlugin)
    now = time.time()
    host._approval = SimpleNamespace(snapshot=lambda: list(approvals))
    host._tracker = SimpleNamespace(sessions=lambda: [
        _session("running", "running", now),
        _session("idle", "idle", now),
        _session("stopped", "stopped", now),
    ])
    host._recent_notices = []
    host._waiting_view_on = True
    host._waiting_view_id = "v1"
    host._waiting_lanlan = None
    host._waiting_signature = None
    host._waiting_failed_at = 0.0
    host._last_config = {}
    host._hub_dismissals = {
        (name): HubDismissal("snooze", (), now + 900)
        for name in (("claude-code", "running"), ("claude-code", "idle"),
                     ("claude-code", "stopped"))
    }
    host.ctx = _Ctx()
    host.ctx.views.append(_View("v1"))
    host.logger = _Logger()
    return host


def test_sync_lists_only_snoozed_active_cards() -> None:
    host = _host()
    now = time.time()
    asyncio.run(host._sync_waiting_view(now))
    # WaitingState.signature()[4] is the ignored-card signature tuple.
    assert len(host._waiting_signature[4]) == 1
    assert host._waiting_signature[4][0][1] == "running"
    view = host.ctx.get_view(host._waiting_view_id)
    assert not view.closed
    markup = host.ctx.created[-1]["html"]
    assert "已忽视但仍在运行 · 1 张" in markup
    assert "已关闭或忽视 2 张卡片" in markup
    assert "Claude Code" in markup


def test_restore_one_keeps_other_dismissals() -> None:
    host = _host()
    now = time.time()
    asyncio.run(host._sync_waiting_view(now))
    view_id = host._waiting_view_id
    result = asyncio.run(host.hub_restore_card(
        "claude-code", "running", {"view_id": view_id}))
    assert isinstance(result, Ok)
    assert ("claude-code", "running") not in host._hub_dismissals
    assert len(host._hub_dismissals) == 2
    asyncio.run(host._sync_waiting_view(now + 1))
    assert host._waiting_signature[-3] == ()
    assert "manage-menu" in host.ctx.get_view(view_id).updates[-1]["html"]


def test_restore_one_accepts_stale_view_after_refresh() -> None:
    host = _host()
    result = asyncio.run(host.hub_restore_card(
        "claude-code", "running", {"view_id": "other"}))
    assert isinstance(result, Ok)
    assert ("claude-code", "running") not in host._hub_dismissals
    assert len(host._hub_dismissals) == 2
    assert host._waiting_signature[-3] == ()


def test_pending_approval_overrides_snooze_and_leaves_ignored_area() -> None:
    host = _host(approvals=[{
        "request_id": "r1", "agent": "claude-code", "session_id": "running",
        "state": "pending", "created_at": time.time() - 10,
        "tool_name": "Bash", "tool_summary": "Bash: echo ok",
        "working_directory": "", "risk": "notice",
    }])
    now = time.time()
    asyncio.run(host._sync_waiting_view(now))
    assert host._waiting_signature[-3] == ()
    markup = host.ctx.created[-1]["html"]
    assert "已忽视但仍在运行" not in markup
    assert "允许这一次" in markup
