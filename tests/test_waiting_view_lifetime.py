"""「在等你」视图的**寿命**（2026-11-29 方向一）。

改的是 `__init__._sync_waiting_view` 的收起条件：原来是
「没有待决审批就收」（``state.count == 0``），现在是「一张卡都没有才收」
（``not state.cards``）。

**为什么改**：原判据让这个面板退化成了待办清单——会话还在跑，只是恰好
没有待决审批，整个视图就关了。用户回来看不到"它还在跑"，只看到一个空面孔。
而「替你看着 Agent」要回答的正是"现在什么在跑"。

**为什么不算虚报**：收起依据始终是"确实没有会话、也没有审批了"。
跑完的会话靠 ``IDLE_AFTER_SECONDS``（300s）做 grace 期，那之后自然掉出
卡片、视图才收——"完成后保留 5 分钟"不需要另造计时器，那个常量本来就是
干这个的。大小姐在群里点出的那条线（别把完成的报成运行中）没有越过：
这里没有任何成分会让一个已经结束的会话显示成运行中。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from plugin.plugins.agent_deskmate import AgentDeskmatePlugin
from plugin.plugins.agent_deskmate.waiting_view import IDLE_AFTER_SECONDS
from plugin.sdk.plugin import CardSubmissionError

NOW = 1_000.0


def _session(agent="claude-code", session="s1", light="running",
             age=10.0, kinds=None, workspace=r"D:\work\proj",
             open_actions=None, rounds=1):
    return SimpleNamespace(
        agent=agent, session=session, light=light,
        last_event_at=NOW - age,
        round_kinds=dict(kinds or {"Bash": 3}),
        workspace=workspace,
        open_actions=dict(open_actions or {}),
        rounds=rounds,
    )


def _approval(request_id="r1", agent="claude-code", session="s1",
              summary="Bash: rm -rf build/", working=r"D:\work\proj",
              state="pending", age=60.0, risk="notice", command_length=0):
    return {
        "request_id": request_id, "agent": agent, "session_id": session,
        "state": state, "created_at": NOW - age,
        "tool_name": "Bash", "tool_summary": summary,
        "working_directory": working,
        "risk": risk, "command_length": command_length,
    }


class _View:
    def __init__(self, view_id: str) -> None:
        self.id = view_id
        self.closed = False
        self.updated = 0

    async def close(self) -> None:
        self.closed = True

    async def update(self, **_kwargs) -> None:
        self.updated += 1


class _Ctx:
    def __init__(self) -> None:
        self.views: list[_View] = []
        self.created = 0

    async def create_view(self, **_kwargs) -> _View:
        self.created += 1
        view = _View(f"v{self.created}")
        self.views.append(view)
        return view

    def get_view(self, view_id: str, **_kwargs) -> _View:
        for view in self.views:
            if view.id == view_id:
                return view
        raise KeyError(view_id)


class _Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def _keep(self, fmt: str, args: tuple) -> None:
        try:
            self.lines.append(str(fmt).format(*args))
        except Exception:  # noqa: BLE001  测试桩不该被格式串绊倒
            self.lines.append(str(fmt))

    def info(self, fmt: str, *args) -> None:
        self._keep(fmt, args)

    def warning(self, fmt: str, *args) -> None:
        self._keep(fmt, args)

    def error(self, fmt: str, *args) -> None:
        self._keep(fmt, args)


class _Approval:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    def snapshot(self) -> list[dict]:
        return list(self.rows)


class _Tracker:
    def __init__(self, sessions: list) -> None:
        self._sessions = sessions

    def sessions(self) -> list:
        return list(self._sessions)


def _host(*, approvals=(), sessions=(), view_id="v1"):
    """不过构造器：只装配这个方法碰得到的属性。"""
    host = AgentDeskmatePlugin.__new__(AgentDeskmatePlugin)
    host._approval = _Approval(list(approvals))
    host._tracker = _Tracker(list(sessions))
    host._recent_notices = []
    host._waiting_view_on = True
    host._waiting_view_id = view_id
    host._waiting_lanlan = "lanlan-1"
    host._waiting_signature = None
    host._waiting_failed_at = 0.0
    host.ctx = _Ctx()
    host.logger = _Logger()
    # 让 ctx 里已经有那张旧视图，close 才有的可关
    host.ctx.views.append(_View(view_id))
    return host


def test_a_live_session_keeps_the_view_open() -> None:
    """**这条钉住这次改动**：会话在跑、没有待决审批 → 视图不许收。"""
    host = _host(sessions=[_session(light="running", age=10.0)])
    asyncio.run(host._sync_waiting_view(NOW))  # noqa: SLF001
    assert host.ctx.views[0].closed is False, "会话还在跑，视图却收了"
    assert host._waiting_view_id == "v1"


def test_nothing_at_all_still_closes_the_view() -> None:
    """反过来也成立：没有会话也没有审批 → 该收就收。

    不设这条的话，"永不收起"会被当成修好了——而常驻面板最怕的就是变成
    又一块永远亮着的装饰（0.6.25 定过的规矩）。
    """
    host = _host()
    asyncio.run(host._sync_waiting_view(NOW))  # noqa: SLF001
    assert host.ctx.views[0].closed is True
    assert host._waiting_view_id is None
    assert any("已收起" in line for line in host.logger.lines)


def test_disabling_the_view_closes_the_already_visible_panel() -> None:
    host = _host(sessions=[_session(light="running", age=10.0)])
    host._waiting_view_on = False
    asyncio.run(host._sync_waiting_view(NOW))  # noqa: SLF001
    assert host.ctx.views[0].closed is True
    assert host._waiting_view_id is None
    assert host._waiting_signature is None


def test_a_pending_approval_still_keeps_the_view_open() -> None:
    """原有行为不回归：有待决审批时视图照旧在。"""
    host = _host(approvals=[_approval()],
                 sessions=[_session(light="waiting", age=10.0)])
    asyncio.run(host._sync_waiting_view(NOW))  # noqa: SLF001
    assert host.ctx.views[0].closed is False


def test_a_done_session_inside_the_grace_window_keeps_the_view_open() -> None:
    """刚跑完（grace 期内）也要留着——那 300 秒就是"完成后还看得见一会儿"。"""
    host = _host(sessions=[_session(light="idle", rounds=2,
                                    age=IDLE_AFTER_SECONDS - 30)])
    asyncio.run(host._sync_waiting_view(NOW))  # noqa: SLF001
    assert host.ctx.views[0].closed is False


def test_a_session_stale_past_the_grace_window_lets_the_view_close() -> None:
    """grace 过了就收——保活靠的是"真活着"，不是"水住不关"。"""
    host = _host(sessions=[_session(light="idle", rounds=2,
                                    age=IDLE_AFTER_SECONDS + 30)])
    asyncio.run(host._sync_waiting_view(NOW))  # noqa: SLF001
    assert host.ctx.views[0].closed is True


def test_a_submission_failure_still_does_not_close_the_view() -> None:
    """提交失败 ≠ 该收起。卡片照旧弹，这一栏是附赠，不能搅主线。"""
    host = _host(sessions=[_session(light="running")])
    original = host.ctx.views[0]

    class _Boom(_Ctx):
        async def create_view(self, **_kwargs):
            raise CardSubmissionError("no route")

    boom = _Boom()
    boom.views.append(original)      # 把旧视图搬过去，close 才有的可关
    host.ctx = boom
    asyncio.run(host._sync_waiting_view(NOW))  # noqa: SLF001
    assert original.closed is False, "提交失败居然把视图收了"
    assert host._waiting_view_id is None
    assert host._waiting_failed_at == NOW


def test_an_idle_session_with_a_pending_approval_keeps_the_view_open() -> None:
    """「已完成」但还有审批在等 → 视图在（它在等，不在跑）。"""
    host = _host(approvals=[_approval()],
                 sessions=[_session(light="idle", rounds=2)])
    asyncio.run(host._sync_waiting_view(NOW))  # noqa: SLF001
    assert host.ctx.views[0].closed is False


def test_stale_pure_text_waiting_closes_the_view() -> None:
    state = _session(light="waiting", age=IDLE_AFTER_SECONDS + 30, rounds=0)
    state.waiting_kind = "input"
    state.last_round = None
    host = _host(sessions=[state])
    asyncio.run(host._sync_waiting_view(NOW))  # noqa: SLF001
    assert host.ctx.views[0].closed is True


def test_pending_approval_keeps_stale_text_waiting_visible() -> None:
    state = _session(light="waiting", age=IDLE_AFTER_SECONDS + 30, rounds=0)
    state.waiting_kind = "input"
    state.last_round = None
    host = _host(approvals=[_approval()], sessions=[state])
    asyncio.run(host._sync_waiting_view(NOW))  # noqa: SLF001
    assert host.ctx.views[0].closed is False


def test_other_waiting_kinds_do_not_expire_as_pure_text() -> None:
    for kind in ("plan_review", "question", "approval"):
        state = _session(light="waiting", age=IDLE_AFTER_SECONDS + 30, rounds=0)
        state.waiting_kind = kind
        state.last_round = None
        host = _host(sessions=[state])
        asyncio.run(host._sync_waiting_view(NOW))  # noqa: SLF001
        assert host.ctx.views[0].closed is False
