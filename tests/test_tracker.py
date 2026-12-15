"""tracker.py 三态灯状态机单测。

**这批测试的重点是"它不开口"**，不是"它能开口"。
任务书 §六第 4 条：全新实例 + 一串健康事件 → push 次数 = 0。
精度 > 召回的全部压力都落在这里：误报一次，用户就开始无视这个插件。
"""

from __future__ import annotations

import json
from collections import deque

import pytest
from plugin.plugins.agent_deskmate.progress import (
    Light,
    Role,
    Signal,
    failure_is_loud,
)
from plugin.plugins.agent_deskmate.tracker import (
    ProgressTracker,
    TrackerConfig,
    _elapsed,
    notices_to_lines,
)

T0 = 1_700_000_000.0
WD = "D:\\proj"


def _sig(role: Role, *, at: float = T0, agent: str = "some-agent",
         session: str = "s1", workspace: str | None = WD, **kwargs) -> Signal:
    return Signal(role=role, agent=agent, session=session, workspace=workspace,
                  at=at, **kwargs)


def _action(at: float = T0, *, action_id: str = "tu_1", kind: str = "Bash",
            **kw) -> Signal:
    return _sig(Role.ACTION, at=at, action_id=action_id, kind=kind, **kw)


def _fail(at: float = T0, *, kind: str = "Bash", action_id: str | None = "tu_1",
          **kw) -> Signal:
    return _sig(Role.OUTCOME, at=at, action_id=action_id, ok=False, kind=kind,
                **kw)


def _ok(at: float = T0, *, action_id: str | None = "tu_1", kind: str = "Bash",
        **kw) -> Signal:
    return _sig(Role.OUTCOME, at=at, action_id=action_id, ok=True, kind=kind,
                **kw)


def _wait(at: float = T0, **kw) -> Signal:
    # 通用等待测试走原生问答；审批 / 计划审核只走卡片，不能复用这条播报。
    return _sig(Role.WAITING, at=at, waiting_kind="question",
                reason="等你回答", **kw)


def _boundary(at: float = T0, **kw) -> Signal:
    return _sig(Role.BOUNDARY, at=at, **kw)


def _confirm(tracker: ProgressTracker, at: float = T0) -> list:
    """把时钟推过失败确认窗口，取这一轮该播的失败通知。"""
    return tracker.tick(at + 121)


def _settle(tracker: ProgressTracker, at: float = T0) -> list:
    """把时钟推过「安静多久算上一轮结束」，取那时才发的跑完通知。

    2026-11-27 起，「这一轮跑完了」不再由 turn_end 触发，而是等会话真安静
    下来才发——原先每一轮结束都发，用户还在跑的时候 Yui 却说「已经跑完
    闲着啦」。用户原话：「不可能跑完一条你就死了，需要整体跑完才算结束」。
    """
    return tracker.tick(at + 601)


# ── 1. 默认静默 ──────────────────────────────────────────────────────────

def test_a_fresh_tracker_stays_silent_on_healthy_events() -> None:
    """任务书 §6.4：全新实例 + 一串健康事件 → 零条通知。"""
    tracker = ProgressTracker()
    for step in range(50):
        at = T0 + step
        assert tracker.feed(_action(at=at)) == []
        assert tracker.feed(_ok(at=at)) == []
    assert tracker.tick(T0 + 50) == []
    counts = tracker.counts()
    assert counts["running"] == 1
    assert counts["waiting"] == 0
    assert counts["error"] == 0


def test_ticking_a_hundred_times_on_a_healthy_session_pushes_nothing() -> None:
    """任务书 §2.3 的测试要求：tick 跑 100 次、状态健康 → push 数 = 0。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    tracker.feed(_ok(at=T0))
    for step in range(100):
        assert tracker.tick(T0 + step) == []


def test_only_the_actionable_roles_can_ever_speak() -> None:
    # action / boundary 的处理器存在，但开关关着——留分支是为了
    # 开关表改的时候有地方可改，也为了让这条断言能钉住"它真的没播"。
    tracker = ProgressTracker()
    assert tracker.feed(_action(at=T0)) == []
    assert tracker.feed(_boundary(at=T0 + 3600)) == []


# ── 2. 🔴 失败 ───────────────────────────────────────────────────────────

def test_a_loud_failure_speaks_once_it_is_confirmed() -> None:
    """失败不立刻播——先看 Agent 能不能自己恢复。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    assert tracker.feed(_fail(at=T0 + 1)) == []      # 先不开口
    notices = _confirm(tracker, T0 + 1)
    assert len(notices) == 1
    notice = notices[0]
    assert notice.role is Role.OUTCOME
    assert notice.light.value == "error"
    assert notice.headline == "[some-agent] proj 出事了"
    assert "Bash" in notice.detail
    assert tracker.counts()["error"] == 1


def test_a_failure_the_agent_recovers_from_is_never_announced() -> None:
    """本批最重要的一条。实测：一个 80 小时会话里 93 次响亮失败，
    **85 次在 120 秒内自己恢复了**（中位数约 15 秒）——Agent 改个参数
    重试、换个写法重试，都是常态。那些用户根本不需要知道，报了就是狼来了。
    通知量因此从 93 降到 8。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_1"))
    tracker.feed(_fail(at=T0 + 1, action_id="tu_1"))
    # Agent 自己恢复：换个写法重试，成功了
    tracker.feed(_action(at=T0 + 20, action_id="tu_2"))
    tracker.feed(_ok(at=T0 + 21, action_id="tu_2"))
    assert _confirm(tracker, T0 + 21) == []
    # 之后再也不该提这件事
    assert tracker.tick(T0 + 10000) == []


def test_single_failure_stays_running_until_confirmed_or_recovered() -> None:
    """单次失败不立刻标红；继续推进即恢复，停下不恢复才变红。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_1"))
    tracker.feed(_fail(at=T0 + 1, action_id="tu_1"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert state.light.value == "running"
    assert state.pending_failures
    tracker.feed(_ok(at=T0 + 20, action_id="tu_2", kind="Edit"))
    assert state.light.value == "running"
    assert state.pending_failures == {}


def test_a_failure_is_not_announced_before_the_window_closes() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    tracker.feed(_fail(at=T0 + 1))
    # 从失败那一刻算起，差一秒都不行
    assert tracker.tick(T0 + 120) == []
    assert len(tracker.tick(T0 + 121)) == 1


def test_repeated_failures_with_progress_do_not_escalate_by_default() -> None:
    """Agent 一直在尝试就仍算正常推进，不按失败次数升级。"""
    tracker = ProgressTracker()
    notices = []
    for step in range(5):
        at = T0 + step * 100
        tracker.feed(_action(at=at, action_id=f"tu_{step}"))
        notices.extend(tracker.feed(_fail(at=at, action_id=f"tu_{step}")))
    assert notices == []
    assert tracker.counts()["running"] == 1


def test_parallel_actions_each_pair_with_their_own_outcome() -> None:
    """真机 dry run 抓到的设计级 bug，这条是它的回归测试。

    Claude Code 会并行发多个工具调用。`open_actions` 曾经是**单槽**，
    后一个 action 覆盖前一个，前一个的 outcome 永远配不上——
    实测一个会话里 105 条"失败"全是这么来的假货，
    占该会话通知数的 55%。单槽改 dict 才对。
    """
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_a", kind="Bash"))
    tracker.feed(_action(at=T0 + 1, action_id="tu_b", kind="Edit"))
    # tu_a 失败：待确认，且带的是 tu_a 自己的工具名（不是被 tu_b 覆盖）
    tracker.feed(_fail(at=T0 + 2, action_id="tu_a", kind="Bash"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert state.pending_failures == {("Bash", ""): [T0 + 2, 1]}
    # tu_b 成功闭环，且**它自己那个槽被正确清掉**
    tracker.feed(_ok(at=T0 + 3, action_id="tu_b", kind="Edit"))
    assert state.open_actions == {}
    # 并行工具里已有成功 outcome，会话明确恢复；未确认失败不再补报。
    assert state.pending_failures == {}


def test_an_unrecovered_parallel_failure_carries_its_own_tool_name() -> None:
    """配对正确的直接证据：通知里的工具名来自配上的那个 action。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_a", kind="Bash"))
    tracker.feed(_action(at=T0 + 1, action_id="tu_b", kind="Edit"))
    tracker.feed(_fail(at=T0 + 2, action_id="tu_a", kind="Bash"))
    notices = _confirm(tracker, T0 + 2)
    assert [n.kind for n in notices] == ["Bash"]
    assert "Bash" in notices[0].detail


def test_a_parallel_action_left_open_is_reported_individually() -> None:
    """并行里只闭环了一个，另一个该单独报未回包，不是被吞掉。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_a", kind="Bash"))
    tracker.feed(_action(at=T0 + 1, action_id="tu_b", kind="Edit"))
    tracker.feed(_ok(at=T0 + 2, action_id="tu_a", kind="Bash"))
    notices = tracker.tick(T0 + 400)
    assert len(notices) == 1
    assert "tu_b" in notices[0].fingerprint
    assert "Edit" in notices[0].detail


def test_an_orphan_action_does_not_become_a_fake_failure() -> None:
    """闭环不了的动作不许伪装成"失败"——那正是单槽时代的 105 条假货。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_a", kind="Bash"))
    tracker.feed(_action(at=T0 + 1, action_id="tu_b", kind="Bash"))
    # tu_a 的 outcome 迟到了，但 tu_b 还开着——不许把 tu_b 判成失败
    tracker.feed(_fail(at=T0 + 2, action_id="tu_a", kind="Bash"))
    notices = _confirm(tracker, T0 + 2)
    assert len(notices) == 1
    assert notices[0].kind == "Bash"
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert set(state.open_actions) == {"tu_b"}


def test_a_boundary_clears_every_orphan_not_just_one() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_a"))
    tracker.feed(_action(at=T0 + 1, action_id="tu_b"))
    tracker.feed(_action(at=T0 + 2, action_id="tu_c"))
    tracker.feed(_boundary(at=T0 + 3))
    assert tracker.tick(T0 + 400) == []


def test_same_kind_failures_with_progress_stay_quiet_by_default() -> None:
    """同一工具反复失败但 Agent 仍在推进，默认不播兜圈子。"""
    tracker = ProgressTracker()
    notices = []
    for step in range(10):
        at = T0 + step
        tracker.feed(_action(at=at, action_id=f"tu_{step}"))
        notices.extend(tracker.feed(_fail(at=at, action_id=f"tu_{step}")))
    assert notices == []
    assert tracker.counts()["running"] == 1
    confirmed = _confirm(tracker, T0 + 9)
    assert len(confirmed) == 1
    assert confirmed[0].fingerprint.startswith("fail|")


def test_unrecovered_failure_speaks_once_after_the_window() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    tracker.feed(_fail(at=T0 + 1))
    tracker.feed(_fail(at=T0 + 60))
    assert tracker.feed(_fail(at=T0 + 200)) == []
    notices = tracker.tick(T0 + 321)
    assert len(notices) == 1
    assert notices[0].fingerprint.startswith("fail|")


def test_a_read_only_failure_stays_silent() -> None:
    """grep 没匹配到退出码 1、文件不存在——那是搜索的正常结果。"""
    tracker = ProgressTracker()
    for kind in ("Grep", "Read", "Glob", "LS", "find"):
        tracker.feed(_action(at=T0, action_id="tu_1", kind=kind))
        assert tracker.feed(_fail(at=T0 + 1, kind=kind)) == []
    assert tracker.counts()["error"] == 0


def test_a_write_or_execute_failure_is_loud() -> None:
    for kind in ("Bash", "Edit", "Write", "WebFetch"):
        tracker = ProgressTracker()
        tracker.feed(_action(at=T0, action_id="tu_1", kind=kind))
        tracker.feed(_fail(at=T0 + 1, kind=kind))
        notices = _confirm(tracker, T0 + 1)
        assert len(notices) == 1, f"{kind} 失败应该开口"


def test_an_unpaired_failure_is_loud() -> None:
    # 认不出是哪个工具的失败（会话级错误，如 api_error）当然该响。
    assert failure_is_loud("") is True
    tracker = ProgressTracker()
    tracker.feed(_fail(at=T0, action_id=None, kind=""))
    assert len(_confirm(tracker, T0)) == 1


# ── 3. 重试链 ────────────────────────────────────────────────────────────

def test_the_retry_chain_escalates_exactly_twice_when_enabled() -> None:
    """显式开启阈值后，同 kind 连错 10 次仍在第 3、5 次升级。"""
    tracker = ProgressTracker(TrackerConfig(failure_profile="heavy"))
    retry_pushes = 0
    for step in range(10):
        at = T0 + step * 200        # 跨过 120 s 合并窗口，让每次都算一次失败
        tracker.feed(_action(at=at, action_id=f"tu_{step}", kind="Edit"))
        notices = tracker.feed(_fail(at=at, action_id=f"tu_{step}", kind="Edit"))
        retry_pushes += sum(1 for n in notices if n.fingerprint.startswith("retry"))
    assert retry_pushes == 2


def test_a_success_resets_the_failure_streak() -> None:
    tracker = ProgressTracker()
    for step in range(2):
        at = T0 + step * 200
        tracker.feed(_action(at=at, action_id=f"tu_{step}"))
        tracker.feed(_fail(at=at, action_id=f"tu_{step}"))
    tracker.feed(_action(at=T0 + 1000, action_id="tu_ok"))
    tracker.feed(_ok(at=T0 + 1001, action_id="tu_ok"))
    # 之前失败 2 次，现在清零；再失败一次不该触发第 3 档升级
    tracker.feed(_action(at=T0 + 2000, action_id="tu_x"))
    notices = tracker.feed(_fail(at=T0 + 2001, action_id="tu_x"))
    assert not any(n.fingerprint.startswith("retry") for n in notices)


# ── 4. 🟡 在等你 ─────────────────────────────────────────────────────────

def test_waiting_speaks_immediately_and_names_the_workspace() -> None:
    tracker = ProgressTracker()
    notices = tracker.feed(_wait(at=T0))
    assert len(notices) == 1
    notice = notices[0]
    assert notice.light.value == "waiting"
    assert notice.headline == "[some-agent] proj 有问题等你回答"
    assert "回答" in notice.detail
    assert tracker.counts()["waiting"] == 1


@pytest.mark.parametrize("kind", ["approval", "plan_review"])
def test_approval_waiting_keeps_state_but_never_emits_chat_or_voice(
        kind: str) -> None:
    """审批等待只走卡片 / HUD；立即提示、升级与持续 tick 都不得生成 Notice。"""
    tracker = ProgressTracker()
    assert tracker.feed(_sig(Role.WAITING, at=T0, waiting_kind=kind,
                             waiting_action_id="plan_1")) == []
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert state.light.value == "waiting"
    assert state.waiting_kind == kind
    assert state.waiting_action_id == "plan_1"
    assert tracker.tick(T0 + 179) == []
    assert tracker.tick(T0 + 180) == []
    assert tracker.tick(T0 + 3600) == []
    assert tracker.counts()["waiting"] == 1


def test_each_waiting_episode_reports_once() -> None:
    tracker = ProgressTracker()
    assert len(tracker.feed(_wait(at=T0))) == 1
    assert tracker.feed(_wait(at=T0 + 5)) == []
    assert tracker.feed(_wait(at=T0 + 100)) == []


def test_waiting_escalates_once_after_the_threshold() -> None:
    tracker = ProgressTracker()
    tracker.feed(_wait(at=T0))
    escalated = tracker.tick(T0 + 180)
    assert len(escalated) == 1
    assert "还在等你" in escalated[0].headline
    assert "3 分" in escalated[0].detail
    # 再 tick 一百次也不重复
    for step in range(100):
        assert tracker.tick(T0 + 181 + step) == []


def test_waiting_does_not_escalate_before_the_threshold() -> None:
    tracker = ProgressTracker()
    tracker.feed(_wait(at=T0))
    assert tracker.tick(T0 + 179) == []


def test_handling_it_ends_the_episode() -> None:
    """用户处理完了（出现新 action）→ 不再是"在等你"，也不会再升级。"""
    tracker = ProgressTracker()
    tracker.feed(_wait(at=T0))
    tracker.feed(_action(at=T0 + 10))
    tracker.feed(_ok(at=T0 + 11))
    assert tracker.counts()["waiting"] == 0
    assert tracker.tick(T0 + 400) == []


# ── 5. 未回包超时（唯一必须靠 tick 的跃迁）──────────────────────────────

def test_an_unclosed_action_reports_exactly_once() -> None:
    """任务书 §6.8：action 后永不配 outcome → 过阈值恰好播一条；
    然后 tick 再跑 100 次 → 不再播。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    assert tracker.tick(T0 + 299) == []
    notices = tracker.tick(T0 + 300)
    assert len(notices) == 1
    assert notices[0].light.value == "error"
    assert "没有回包" in notices[0].headline
    for step in range(100):
        assert tracker.tick(T0 + 301 + step) == []


def test_an_outcome_arriving_late_cancels_the_unclosed_alarm() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    # 迟到的成功结果在超时之前到达
    tracker.feed(_ok(at=T0 + 250, action_id="tu_1"))
    assert tracker.tick(T0 + 400) == []
    assert tracker.counts()["error"] == 0


def test_a_boundary_clears_the_orphan_action() -> None:
    """一轮结束了还有动作没闭环——别让它在 300 秒后变假警报。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    tracker.feed(_boundary(at=T0 + 10))
    assert tracker.tick(T0 + 400) == []


def test_no_new_events_is_not_the_same_as_stuck() -> None:
    """实测有无新记录的空档达 12 h / 36 h，那些是会话根本没动。
    未回包的判据必须是"有 action 无配对 outcome"，不是"多久没新事件"。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    tracker.feed(_ok(at=T0 + 1))
    assert tracker.tick(T0 + 36 * 3600) == []


# ── 5b. 审批挂起的会话：跳过评估，不是过滤通知 ────────────────────────────
#
# 2026-11-24 真机：三张审批卡挂着等人，300 秒后连发三条
# 「有一步没有回包 / 它可能卡住了」。真实原因是**权限请求在等审批**
# （hook 阻塞），Agent 根本没卡——三条全是假警报。
#
# 修法的关键在"跳过评估"而不是"过滤通知"：评估一旦跑过，action_id 就进
# ``unclosed_reported``，**从此永远不再报**。等人那几分钟恰好被这一口吞掉，
# 等用户点完卡、Agent 真的卡死了，该报的那一次已经不报了。
# 精度变成了漏报，而漏报正是这个插件存在的理由。

def _blocked_key(tracker: ProgressTracker, agent: str = "some-agent",
                 session: str = "s1") -> tuple[str, str]:
    return (agent, session)


def test_a_session_waiting_on_an_approval_is_not_evaluated() -> None:
    """审批挂着 → 那一轮不评估未回包。假警报当场消失。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    assert tracker.tick(T0 + 300, [_blocked_key(tracker)]) == []


def test_the_block_does_not_burn_the_action_permanently() -> None:
    """**这一条是 P1b 的核心。** 跳过评估 ≠ 把通知吞掉。

    审批挂着的那几分钟里 ``unclosed_reported`` 不许被写进去；否则用户点完卡、
    Agent 真的卡死了，该报的那一次已经不报了——精度变成了漏报。
    """
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    blocked = [_blocked_key(tracker)]

    # 审批挂着，连转 100 圈：一次都不该响
    for step in range(100):
        assert tracker.tick(T0 + 300 + step * 3, blocked) == []

    # 用户点完卡、审批了结 → 阻塞解除，Agent 却真的再也没回来
    notices = tracker.tick(T0 + 300 + 100 * 3)
    assert len(notices) == 1, "阻塞解除后该报的那一次被提前吞掉了"
    assert "没有回包" in notices[0].headline


def test_a_blocked_session_still_gets_its_other_transitions() -> None:
    """边界要写明：阻塞只免掉「未回包」一种评估。

    失败确认、重试链、在等你 照旧——那些不是 hook 阻塞造成的，
    拿审批当理由把它们一起静音才是漏报。（审批过期造成的自伤连锁
    由 tool_use_id 关联在桥上层处理，不在这里加宽。）
    """
    tracker = ProgressTracker()
    tracker.feed(_fail(at=T0))                       # 一次响亮失败
    blocked = [_blocked_key(tracker)]
    assert tracker.tick(T0 + 119, blocked) == []      # 确认窗口内，与阻塞无关
    notices = tracker.tick(T0 + 120, blocked)
    assert len(notices) == 1
    assert "出事了" in notices[0].headline


def test_blocking_one_session_does_not_silence_another() -> None:
    """三个会话同时挂着卡，只静音挂着的那几个。

    同目录多会话是真机常态；按 session 精确屏蔽，不能按 workspace 一刀切。
    """
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, session="s1"))
    tracker.feed(_action(at=T0, session="s2"))
    blocked = [_blocked_key(tracker, session="s1")]
    notices = tracker.tick(T0 + 300, blocked)
    assert len(notices) == 1
    assert notices[0].session == "s2"


def test_the_block_key_matches_the_tracker_bucket_key() -> None:
    """桶键是 ``(agent, session)`` 二元组，不是裸 session id。

    两个 Agent 撞同一个 session id 是实测存在的（`test_two_agents_sharing_a_
    session_id_do_not_collide`）。只按 session 屏蔽会连带静音另一个 Agent
    的真卡死——所以这一条把形状钉死：塞裸字符串进来必须匹配不上任何桶。
    """
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    notices = tracker.tick(T0 + 300, ["s1"])           # 裸字符串，形状不对
    assert len(notices) == 1, "裸 session id 把另一个 Agent 的桶也屏蔽了"
    assert tracker.tick(T0 + 301, [("some-agent", "s1")]) == []


# ── 5d. 闸门解除：作废被扣住的动作，别把旧账翻出来 ────────────────────────
#
# 2026-11-24 真机（0.6.0 验收 §3）：卡片 12:33 弹出、12:42:53 到期，
# 12:44:09 宿主张口就是一条「有一步没有回包 / Bash 执行了 10 分 46 秒」。
# 那个动作 12:33 就发出去了，没有结果是因为**插件扣着它等审批**。
# 而到期按设计不回填，所以那个 outcome 永远不会来——
# 每一张没人点的卡，到期后都必然产出这么一条假警报。


def test_a_released_gate_does_not_report_the_action_it_held() -> None:
    """挂起解除的那一刻，被扣住的动作不许变成「有一步没有回包」。

    ``tick(blocked=...)`` 只挡得住挂着的期间：挂起标记一消失，
    早就过了 300s 的旧动作立刻被判成"它可能卡住了"，还把耗时写成
    一个夸大的数字。所以解除时要作废它。
    """
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    key = _blocked_key(tracker)
    assert tracker.tick(T0 + 300, [key]) == []          # 挂着，静音
    tracker.release_gate([key])
    assert tracker.tick(T0 + 700, [key]) == [], "旧账被翻出来了"


def test_releasing_before_ticking_is_what_makes_it_work() -> None:
    """顺序钉死：先作废再评估。

    反了的话这一轮 tick 先把假警报连同一个夸大的耗时发出去，
    作废再来已经是马后炮——调用方看一眼这条就该知道怎么排。
    """
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    # 故意不调 release_gate——"忘了先释放"就是这个结果。
    notices = tracker.tick(T0 + 700, [])
    assert len(notices) == 1 and "没有回包" in notices[0].headline


def test_releasing_one_session_leaves_the_others_alone() -> None:
    """同目录多会话同时挂着卡是常态，只作废解除的那几个。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, session="s1"))
    tracker.feed(_action(at=T0, session="s2"))
    tracker.release_gate([_blocked_key(tracker, session="s1")])
    notices = tracker.tick(T0 + 700, [])
    assert [n.session for n in notices] == ["s2"]


def test_releasing_keeps_the_session_usable_for_what_comes_next() -> None:
    """作废不是把会话扔掉：之后新来的动作照旧计时、照旧能报。

    否则"审批跑过一次的会话从此不再报未回包"是用漏报换精度。
    """
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    key = _blocked_key(tracker)
    tracker.release_gate([key])
    tracker.feed(_action(at=T0 + 800, action_id="tu_2"))
    notices = tracker.tick(T0 + 1100, [])
    assert len(notices) == 1
    assert notices[0].session == "s1"


def test_an_outcome_arriving_after_the_release_is_still_processed() -> None:
    """释放之后结果才落盘（回填慢了一拍）——不许当成没发生过。

    这是"整会话作废"唯一的风险点，所以单独钉一条：配不上 action 时
    ``_on_outcome`` 走另一条分支，成功照样清零、失败照样进确认窗口。
    """
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    key = _blocked_key(tracker)
    tracker.release_gate([key])
    tracker.feed(_fail(at=T0 + 400))
    notices = tracker.tick(T0 + 520, [])
    assert len(notices) == 1 and "出事了" in notices[0].headline


def test_releasing_a_session_with_nothing_open_is_a_no_op() -> None:
    """没动作可作废就安静返回，别为这件事发声或报错。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    tracker.feed(_ok(at=T0 + 10))
    key = _blocked_key(tracker)
    assert tracker.release_gate([key]) == {}
    assert tracker.tick(T0 + 700, []) == []


def test_release_reports_what_it_dropped() -> None:
    """返回值是各会话作废数——桥要靠它记日志。

    静默的抑制等于没有抑制：真机上出了一次"该报的没报"，
    排查时唯一能依靠的就是那一行。
    """
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_1"))
    tracker.feed(_action(at=T0 + 1, action_id="tu_2"))
    key = _blocked_key(tracker)
    assert tracker.release_gate([key]) == {key: 2}


# ── 5c. 自伤失败：闸门造成的失败不记到 Agent 头上 ────────────────────────
#
# 2026-11-24 真机：审批 570s 到期 → Claude 收到 tool_result is_error=true
# → 120 秒后连发三条「出事了 / 它没自己恢复」（三个会话，文案一字不差）。
# 失败是插件的闸门造成的，却被报成 Agent 故障。

def test_a_gate_caused_failure_says_nothing_and_closes_the_action() -> None:
    """只闭环、不记账。action 必须被清掉——否则它 300 秒后变成
    「有一步没有回包」，用一个假警报换掉另一个假警报。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    tracker.feed(_sig(Role.OUTCOME, at=T0 + 1, action_id="tu_1", ok=False,
                      self_inflicted=True))
    assert tracker.state_of("some-agent", "s1").open_actions == {}
    for step in range(200):
        assert tracker.tick(T0 + 600 + step * 3) == []


def test_a_gate_caused_failure_is_not_confirmed_later() -> None:
    """不进 pending_failures——120 秒后就没有「出事了」可播。"""
    tracker = ProgressTracker()
    tracker.feed(_sig(Role.OUTCOME, at=T0, action_id="tu_1", ok=False,
                      self_inflicted=True))
    assert tracker.tick(T0 + 600) == []


def test_a_gate_caused_failure_does_not_feed_the_retry_chain() -> None:
    """不动 fail_streak——否则连挂三次审批就是「在兜圈子」。"""
    tracker = ProgressTracker()
    for step in range(4):
        tracker.feed(_sig(Role.OUTCOME, at=T0 + step, action_id=f"tu_{step}",
                          ok=False, self_inflicted=True))
    assert tracker.tick(T0 + 600) == []


def test_a_gate_caused_failure_does_not_erase_a_real_pending_failure() -> None:
    """**不能用漏报换漏报。** 同会话里一次真实的未恢复失败不能被
    自伤失败一起抹掉——那只是把假警报换成了漏报。"""
    tracker = ProgressTracker()
    tracker.feed(_fail(at=T0, action_id="tu_1"))              # 真实失败
    tracker.feed(_sig(Role.OUTCOME, at=T0 + 1, action_id="tu_2",
                      ok=False, self_inflicted=True))        # 闸门造成的
    notices = tracker.tick(T0 + 121)
    assert [n.headline for n in notices] == ["[some-agent] proj 出事了"]


def test_a_gate_caused_failure_leaves_the_pending_failure_alone() -> None:
    """自伤失败既不改灯，也不清掉真实失败的确认窗口。"""
    tracker = ProgressTracker()
    tracker.feed(_fail(at=T0, action_id="tu_1"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert state.light.value == "idle"
    tracker.feed(_sig(Role.OUTCOME, at=T0 + 1, action_id="tu_2",
                      ok=False, self_inflicted=True))
    assert state.light.value == "idle"
    assert state.pending_failures
    assert len(tracker.tick(T0 + 121)) == 1
    assert state.light.value == "error"


def test_a_gate_caused_flag_on_a_non_outcome_is_rejected() -> None:
    """同 ok：形状错了当场炸，不要留成一个解释不了的幽灵状态。"""
    with pytest.raises(ValueError, match="self_inflicted"):
        _sig(Role.ACTION, at=T0, action_id="tu_1", self_inflicted=True)


def test_a_real_failure_is_not_silenced_by_the_flag() -> None:
    """反方向也要钉：不带这个字段的失败照旧播。"""
    tracker = ProgressTracker()
    tracker.feed(_fail(at=T0))
    notices = tracker.tick(T0 + 121)
    assert len(notices) == 1
    assert "出事了" in notices[0].headline


# ── 6. 指名与身份 ────────────────────────────────────────────────────────

def test_notices_name_the_project_short_name_not_the_session_id() -> None:
    """通知文本只含项目短名，不含完整路径或 session id。"""
    tracker = ProgressTracker()
    notice = tracker.feed(_wait(at=T0, session="abc123-def456"))[0]
    assert "proj" in notice.headline
    assert WD not in notice.headline
    assert "abc123" not in notice.headline
    assert "abc123" not in notice.detail


def test_two_agents_sharing_a_session_id_do_not_collide() -> None:
    tracker = ProgressTracker()
    tracker.feed(_wait(at=T0, agent="cc", session="same"))
    tracker.feed(_wait(at=T0, agent="codex", session="same"))
    # 两条都是各自会话的第一条"等你"，该各报一条
    assert len(tracker.feed(_wait(at=T0, agent="cc", session="same"))) == 0
    notices = tracker.sessions()
    waiting = [s for s in notices if s.light.value == "waiting"]
    assert len(waiting) == 2


def test_a_failure_in_one_agent_does_not_silence_another() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, agent="cc", session="s"))
    tracker.feed(_action(at=T0, agent="codex", session="s"))
    tracker.feed(_fail(at=T0 + 1, agent="cc", session="s"))
    tracker.feed(_fail(at=T0 + 1, agent="codex", session="s"))
    confirmed = _confirm(tracker, T0 + 1)
    assert len(confirmed) == 2
    assert {n.agent for n in confirmed} == {"cc", "codex"}


def test_sessions_are_sorted_by_what_they_owe_you() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, agent="a", session="1"))
    tracker.feed(_fail(at=T0 + 1, agent="a", session="1"))
    tracker.feed(_wait(at=T0 + 2, agent="b", session="2"))
    order = [s.light.value for s in tracker.sessions()]
    assert order[0] == "waiting"      # 🟡 顶最上


# ── 7. 状态机不认 Agent ──────────────────────────────────────────────────

def test_the_state_machine_names_no_specific_agent() -> None:
    """任务书 §6.12 的状态机部分：用不含任何 Agent 字样的合成 Signal 驱动。"""
    tracker = ProgressTracker()
    names = ("alpha", "beta", "gamma", "delta")
    for name in names:
        assert tracker.feed(_action(at=T0, agent=name, session="s")) == []
        tracker.feed(_fail(at=T0 + 1, agent=name, session="s"))
        confirmed = _confirm(tracker, T0 + 1)
        assert len(confirmed) == 1
        assert confirmed[0].light.value == "error"
        assert tracker.feed(_wait(at=T0 + 2, agent=name, session="s")) != []


# ── 8. 灯的变化 ──────────────────────────────────────────────────────────

def test_a_success_after_a_failure_moves_the_light_back() -> None:
    """一次失败之后灯必须能变回 🟢，否则它就再也不变了。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    tracker.feed(_fail(at=T0 + 1))
    assert tracker.counts()["running"] == 1
    tracker.feed(_action(at=T0 + 100, action_id="tu_2"))
    tracker.feed(_ok(at=T0 + 101, action_id="tu_2"))
    assert tracker.counts()["error"] == 0
    assert tracker.counts()["running"] == 1


def test_boundary_returns_to_idle() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    tracker.feed(_boundary(at=T0 + 10))
    # 显式回合结束立即显示等你输入；30 秒安静后才按完成。
    assert tracker.counts()["waiting"] == 1
    _settle(tracker, T0 + 40)
    assert tracker.counts()["idle"] == 1


def test_new_progress_recovers_the_light_and_cancels_pending_failure() -> None:
    """失败后继续执行就是恢复，不能等 120 秒后补报整个会话出事。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, kind="PowerShell"))
    tracker.feed(_fail(at=T0 + 1, kind="PowerShell"))
    assert tracker.counts()["running"] == 1
    tracker.feed(_action(at=T0 + 2, action_id="tu_2", kind="Bash"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert state.light.value == "running"
    assert state.pending_failures == {}
    assert tracker.tick(T0 + 121) == []
    tracker.feed(_ok(at=T0 + 3, action_id="tu_2", kind="Bash"))
    assert state.light.value == "running"


# ── 9. 阈值可调 ──────────────────────────────────────────────────────────

def test_thresholds_are_injectable() -> None:
    fast = TrackerConfig(unclosed_action_seconds=10.0,
                         wait_escalate_seconds=10.0,
                         fail_coalesce_seconds=5.0)
    tracker = ProgressTracker(fast)
    tracker.feed(_action(at=T0))
    assert tracker.tick(T0 + 9) == []
    assert len(tracker.tick(T0 + 10)) == 1


def test_the_default_thresholds_are_the_documented_ones() -> None:
    cfg = TrackerConfig()
    assert cfg.wait_escalate_seconds == 180.0
    assert cfg.unclosed_action_seconds == 300.0
    assert cfg.boundary_round_seconds == 600.0
    assert cfg.fail_coalesce_seconds == 120.0
    assert cfg.failure_profile == "light"
    assert cfg.retry_escalate_at == ()
    assert TrackerConfig(failure_profile="medium").retry_escalate_at == (5, 10)
    assert TrackerConfig(failure_profile="heavy").retry_escalate_at == (3, 5)


def test_the_confirm_window_itself_is_the_loudness_knob() -> None:
    """把确认窗口开到极大 = 什么失败都不播（精度 > 召回的极端档）。

    这是比"关掉某个角色"更细的旋钮：错误照样记进灯和审计，
    只是不开口。开窗到 0 则退化成"失败立刻播"。
    """
    never = ProgressTracker(TrackerConfig(failure_confirm_seconds=1e12))
    never.feed(_action(at=T0))
    never.feed(_fail(at=T0 + 1))
    assert never.tick(T0 + 10 ** 9) == []
    # 确认窗口未到就不该红；失败已记在 pending 里，不是没检测到。
    state = never.state_of("some-agent", "s1")
    assert state is not None
    assert state.light.value == "running"
    assert state.pending_failures

    instant = ProgressTracker(TrackerConfig(failure_confirm_seconds=0.0))
    instant.feed(_action(at=T0))
    instant.feed(_fail(at=T0 + 1))
    assert len(instant.tick(T0 + 1)) == 1


# ── 10. 通知格式 ─────────────────────────────────────────────────────────

def test_a_notice_is_exactly_two_lines() -> None:
    """B12 P0-2：固定三行，不加第四行。"""
    tracker = ProgressTracker()
    notice = tracker.feed(_wait(at=T0))[0]
    assert notice.lines() == (notice.headline, notice.detail)


def test_notices_to_lines_flattens_in_order() -> None:
    tracker = ProgressTracker()
    tracker.feed(_wait(at=T0))
    lines = notices_to_lines(tracker.feed(_wait(at=T0 + 1, agent="b",
                                                session="s2")))
    assert len(lines) == 2
    assert all(isinstance(line, str) for line in lines)


@pytest.mark.parametrize("seconds,expected", [
    (0, "不到 1 分钟"),
    (59, "不到 1 分钟"),
    (60, "1 分 0 秒"),
    (252, "4 分 12 秒"),
    (3600, "1 小时 0 分"),
    (3720, "1 小时 2 分"),
])
def test_elapsed_reads_like_a_human(seconds: float, expected: str) -> None:
    assert _elapsed(seconds) == expected


def test_state_of_returns_none_for_an_unknown_session() -> None:
    tracker = ProgressTracker()
    assert tracker.state_of("nope", "nope") is None


def test_official_session_title_updates_display_metadata_without_activity() -> None:
    tracker = ProgressTracker()
    assert tracker.observe_session_title("dsh", "s1", "DSH 评审任务卡片标题建议")
    state = tracker.state_of("dsh", "s1")
    assert state is not None
    assert state.session_title == "DSH 评审任务卡片标题建议"
    assert state.last_event_at == 0
    assert state.rounds == 0
    assert not tracker.observe_session_title("dsh", "s1", "bad\ntitle")
    assert not tracker.observe_session_title("dsh", "s1", "x" * 121)


def test_a_workspace_seen_later_fills_in_the_name() -> None:
    """第一条信号可能没有 workspace，后面的补上——指名不能永远缺一角。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, workspace=None))
    tracker.feed(_wait(at=T0 + 1, workspace=WD))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert state.workspace == WD
    notice = tracker.feed(_wait(at=T0 + 2, agent="c", session="s9",
                                workspace=None))
    # 新会话没有 workspace，只能退回 agent 名
    assert notice[0].who == "c"


# ── 「这一轮跑完了」：2026-11-26 起产品默认开口 ─────────────────────────
#
# 契约默认仍是关（progress.NOTIFY_DEFAULTS + test_progress.py 钉着不动），
# 产品默认由 __init__ 从 boundary_notify 传 extra_notify_roles 进来。
# 数据类本身保持中立——"契约默认是什么"和"这个插件默认给什么"是两件事。


def _tracker(**kw):
    cfg = TrackerConfig(**kw)
    return ProgressTracker(config=cfg)


def test_boundary_stays_quiet_under_the_bare_contract() -> None:
    """不传 extra_notify_roles 时，契约默认（关）说了算。

    这条钉的是"数据类不替产品做决定"——否则契约测试会被绕过。
    """
    tracker = _tracker()
    assert tracker.feed(_boundary(at=T0 + 3600)) == []


def test_boundary_speaks_when_the_product_opts_in() -> None:
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(at=T0))
    tracker.feed(_boundary(at=T0 + 3600))
    out = _settle(tracker, T0 + 3600)
    assert [n.role for n in out] == ["boundary"]
    assert out[0].headline == "[some-agent] proj 停下来了，等你继续"
    assert out[0].detail == "跑了 1 小时 0 分"
    assert out[0].lines() == (
        "[some-agent] proj 停下来了，等你继续", "跑了 1 小时 0 分")


def test_completion_detail_contains_only_elapsed_time() -> None:
    """完成通知只保留客观耗时，不列工具名、次数或轮次。"""
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(kind="Bash"))
    tracker.feed(_action(kind="Bash", action_id="tu_2"))
    tracker.feed(_action(kind="Edit", action_id="tu_3"))
    tracker.feed(_boundary(at=T0 + 3600))
    out = _settle(tracker, T0 + 3600)
    assert out[0].detail == "跑了 1 小时 0 分"
    for banned in ("Bash", "Edit", "次", "步", "轮", "会话", "s1"):
        assert banned not in out[0].detail


def test_completion_detail_does_not_order_or_count_activities() -> None:
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    for index in range(3):
        tracker.feed(_action(kind="Edit", action_id=f"edit-{index}"))
    tracker.feed(_action(kind="Bash", action_id="bash-1"))
    tracker.feed(_boundary(at=T0 + 3600))
    assert _settle(tracker, T0 + 3600)[0].detail == "跑了 1 小时 0 分"


def test_the_elapsed_detail_resets_each_round() -> None:
    """新一轮没有新动作 → 一条都不该有；完成状态不能重复播。"""
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(kind="Bash"))
    tracker.feed(_boundary(at=T0 + 3600))
    first = _settle(tracker, T0 + 3600)
    assert first[0].detail == "跑了 1 小时 0 分"
    tracker.feed(_boundary(at=T0 + 7200))
    assert _settle(tracker, T0 + 7200) == []


def test_an_empty_kind_does_not_change_the_completion_detail() -> None:
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(kind=""))
    tracker.feed(_boundary(at=T0 + 3600))
    out = _settle(tracker, T0 + 3600)
    assert out[0].detail == "跑了 1 小时 0 分"
    assert "次" not in out[0].detail


def test_the_completion_detail_never_carries_command_text() -> None:
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(kind="Bash"))
    tracker.feed(_boundary(at=T0 + 3600))
    out = _settle(tracker, T0 + 3600)
    text = out[0].detail
    for banned in ("rm", "-rf", "/", "\\", ".."):
        assert banned not in text, banned


# ── 念的那一句：短、能念、没有路径 ──────────────────────────────────────
#
# 2026-11-26 真机：Yui 把整条通知原文念了出来——
# 「claude-code · D:\demo\…\agent_deskmate 这一轮跑完了
#  第 1 轮，共 2 步（Bash 2 次） · 会话 xxxxxxxx」。
# 用户原话：「他把这句话读出来了，他真就读出来了」
# 「特别是直接读路径，那个更不应该」。
#
# 路径与会话 id 是给人复制粘贴的，不是给人听的。


def test_the_spoken_line_has_no_path_and_no_uuid() -> None:
    """**这次的真 bug**：念的那句不许带路径，也不许带会话 id。"""
    from plugin.plugins.agent_deskmate.tracker import _spoken_line

    line = _spoken_line("claude-code")
    assert "\\" not in line and "/" not in line
    assert ":" not in line                     # 盘符 / UUID 分隔符都带冒号
    assert "workspace" not in line.lower()
    assert "Bash" not in line and "12" not in line
    assert line == "claude-code 停下来了，等你看看。"


def test_the_spoken_line_stays_short_without_a_tally() -> None:
    """一个类别都没记到时也要能念——不能变成一句空话。"""
    from plugin.plugins.agent_deskmate.tracker import _spoken_line

    assert _spoken_line("claude-code") == "claude-code 停下来了，等你看看。"


def test_the_boundary_notice_carries_a_spoken_line() -> None:
    """notice 上要带口语句，否则调用方只能退回 headline（那带路径）。"""
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(kind="Bash"))
    tracker.feed(_boundary(at=T0 + 3600))
    out = _settle(tracker, T0 + 3600)
    assert out[0].spoken
    assert "\\" not in out[0].spoken
    assert "Bash" not in out[0].spoken
    assert out[0].spoken == "some-agent 停下来了，等你看看。"


def test_the_completion_detail_has_only_the_elapsed_time() -> None:
    """文字留底不补回语音省掉的工具、轮次、路径或会话信息。"""
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(kind="Bash"))
    tracker.feed(_boundary(at=T0 + 3600))
    out = _settle(tracker, T0 + 3600)
    assert out[0].detail == "跑了 1 小时 0 分"
    assert WD not in out[0].headline
    assert "s1" not in out[0].headline + out[0].detail




# ── 2026-11-27：「跑完了」改由安静触发，不再由每一轮结束触发 ──────────
#
# 真机原文：用户还在跑，Yui 却说「已经跑完闲着啦」。
# 用户原话：「不可能跑完一条你就死了，需要整体跑完才算结束」。
# 根因是每一轮 turn_end 都把灯按成 IDLE，而 turn_end 是每轮都发的。

def test_a_turn_ending_does_not_make_the_session_idle() -> None:
    """一轮结束**不按灯**——下一轮可能下一秒就开始。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0))
    tracker.feed(_boundary(at=T0 + 10))
    assert tracker.counts()["idle"] == 0, "一轮刚结束就被当成闲着了"
    assert tracker.counts()["waiting"] == 1


def test_the_finished_notice_waits_for_the_session_to_go_quiet() -> None:
    """通知等真安静下来才发，门槛就是 boundary_round_seconds。"""
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(at=T0))
    tracker.feed(_boundary(at=T0 + 10))
    assert tracker.tick(T0 + 39) == [], "还没安静够就报完了"
    out = tracker.tick(T0 + 40)
    assert [n.role for n in out] == ["boundary"]


def test_a_new_action_after_a_boundary_holds_the_notice_back() -> None:
    """边界之后又来新动作 → 那条"跑完了"要一直等着。

    这条是那个漏洞的回归：第一版按**边界的时刻**判安静，
    于是第二轮跑到一半时第一轮的"跑完了"才来。
    按 ``last_event_at`` 判才等价于"整整 600 秒一个事件都没有"。
    """
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(at=T0))
    tracker.feed(_boundary(at=T0 + 10))
    # 第二轮开始了。**两个动作都要闭环**，否则未回包检查会插一条
    # OUTCOME 通知进来，把这条测试要断言的边界通知挤掉。
    tracker.feed(_action(action_id="tu_2", at=T0 + 400))
    tracker.feed(_ok(action_id="tu_2", at=T0 + 450))
    tracker.feed(_action(action_id="tu_3", at=T0 + 500))
    tracker.feed(_ok(action_id="tu_3", at=T0 + 550))
    # 第一轮的完成确认已被新活动取消，不能迟报。
    assert tracker.tick(T0 + 700) == [], "第二轮还在跑就报第一轮跑完了"
    tracker.feed(_boundary(at=T0 + 600))
    assert tracker.tick(T0 + 629) == []
    out = tracker.tick(T0 + 630)
    assert [n.role for n in out] == ["boundary"]


def test_the_finished_notice_fires_once_then_the_light_is_idle() -> None:
    """报过一次就按灯，之后不会再报同一条。"""
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(at=T0))
    tracker.feed(_boundary(at=T0 + 10))
    assert len(tracker.tick(T0 + 740)) == 1
    assert tracker.counts()["idle"] == 1
    assert tracker.tick(T0 + 2000) == [], "报过了还在报"


def test_a_new_round_after_settling_reports_again() -> None:
    """真跑完一轮之后又开新一轮：那条路还是通的。"""
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(at=T0))
    tracker.feed(_boundary(at=T0 + 10))
    assert len(tracker.tick(T0 + 740)) == 1

    tracker.feed(_action(at=T0 + 800))
    tracker.feed(_action(at=T0 + 900))
    tracker.feed(_boundary(at=T0 + 1000))
    # 2026-11-29：这里原来断言 ``tick(T0 + 1500) == []``——即"边界把静音时钟
    # 往后推了，所以还没到点"。**而那正是要修的东西**：网关每一行都映射成
    # boundary，Claude Code 的后台收尾请求也是一行，它会把门槛整个重置
    # （真机：用户 19:13 干完，「跑完了」19:26 才响，白等 13 分钟）。
    #
    # 现在静音判据只认**真实活动**（action / outcome），边界不算。
    # 本轮最后一次真实活动是 T0+900，所以 T0+1400（差 500s）还在窗口内、
    # T0+1500（差 600s）刚好到点——两条都钉，免得回归。
    assert tracker.tick(T0 + 1029) == []
    out = tracker.tick(T0 + 1030)
    assert [n.role for n in out] == ["boundary"]
    assert out[0].detail == "跑了 3 分 20 秒"
    assert "第 2 轮" not in out[0].detail
    # 发过就没了：下一 tick 不该重复（指纹 + last_round 已清双重保证）
    assert tracker.tick(T0 + 1700) == []


# ── 2026-11-29：边界不该推静音时钟；本轮步数不是累计 ────────────────────
#
# 真机：用户 19:13 干完，「这一轮跑完了」19:26 才响。逐秒对得上——
#   600s 门槛 + 186s（19:16:10 一条 Claude Code 自己的后台收尾请求，
#   1 token in / 89 out，把 last_event_at 推着走）+ 2s tick 相位。
# 根因：网关每一行都映射成 boundary（events.py:472），而它照样刷新时钟。
#
# 同一次还发现通知在骗人：「第 703 轮，共 221 步」里 703 是 694 行网关记录、
# 221 是从不清零的会话累计工具调用数，而那一轮其实一步都没有。


def test_a_boundary_does_not_push_the_silence_clock() -> None:
    """边界是记账，不是"干了什么"——它不该让"整体跑完了"推迟。"""
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(at=T0))
    tracker.feed(_boundary(at=T0 + 10))
    # 最后一次真实活动是 T0；边界在 T0+10，但不该把它当成活动
    assert len(tracker.tick(T0 + 610)) == 1


def test_transport_retries_share_one_agent_level_state() -> None:
    from plugin.plugins.agent_deskmate.events import parse_gateway_row
    from plugin.plugins.agent_deskmate.progress import signal_from_event

    tracker = ProgressTracker()
    for index, session in enumerate(("retry-a", "retry-b", "retry-c")):
        event = parse_gateway_row({
            "app_type": "claude-desktop", "session_id": session,
            "status_code": 401, "input_tokens": 0, "output_tokens": 0,
            "created_at": T0 + index,
        })
        signal = signal_from_event(event)
        assert signal is not None
        tracker.feed(signal)
    states = tracker.sessions()
    assert len(states) == 1
    assert states[0].agent == "claude-desktop"
    assert states[0].session.startswith("__transport__:")
    assert states[0].fail_streak[("模型请求", "")] == 3


def test_successful_request_clears_agent_level_transport_failure() -> None:
    from plugin.plugins.agent_deskmate.events import parse_gateway_row
    from plugin.plugins.agent_deskmate.progress import signal_from_event

    tracker = ProgressTracker()
    failed = parse_gateway_row({
        "app_type": "claude-desktop", "session_id": "retry-a",
        "status_code": 401, "input_tokens": 0, "output_tokens": 0,
        "created_at": T0,
    })
    tracker.feed(signal_from_event(failed))
    tracker.tick(T0 + 121)
    transport = tracker.state_of("claude-desktop", "__transport__:claude-desktop")
    assert transport is not None and transport.light.value == "error"

    succeeded = parse_gateway_row({
        "app_type": "claude-desktop", "session_id": "real-session",
        "status_code": 200, "input_tokens": 10, "output_tokens": 20,
        "created_at": T0 + 130,
    })
    tracker.feed(signal_from_event(succeeded))
    assert tracker.state_of("claude-desktop", "__transport__:claude-desktop") is None


def test_a_gateway_only_boundary_makes_no_round() -> None:
    """只有网关行（没有工具调用）时，不该记一轮，也不该报跑完。"""
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_boundary(at=T0))
    assert tracker.tick(T0 + 3600) == [], "网关行被当成了一轮"
    st = tracker.sessions()[0]
    assert st.rounds == 0
    assert st.last_round is None


def test_the_reported_elapsed_time_is_this_round_not_cumulative() -> None:
    """耗时只取本轮开始到结束，不累计会话历史。"""
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(at=T0, action_id="a1"))
    tracker.feed(_action(at=T0 + 1, action_id="a2"))
    tracker.feed(_boundary(at=T0 + 2))
    out = tracker.tick(T0 + 700)
    assert len(out) == 1
    assert out[0].detail == "跑了 不到 1 分钟"

    tracker.feed(_action(at=T0 + 800, action_id="a3"))
    tracker.feed(_boundary(at=T0 + 801))
    out = tracker.tick(T0 + 1500)
    assert len(out) == 1
    assert out[0].detail == "跑了 不到 1 分钟"
    assert "共" not in out[0].detail and "第" not in out[0].detail


def test_an_unknown_kind_still_counts_as_activity() -> None:
    """工具名说不清也是真实活动——不能因为汇总里放不下就当成没动。

    第一版守卫拿 ``sum(round_kinds.values())`` 判，而 round_kinds 刻意不收
    空 kind，于是把这类活动全漏了。这条钉住别再犯。
    """
    tracker = _tracker(extra_notify_roles=frozenset({"boundary"}))
    tracker.feed(_action(at=T0, kind=""))
    tracker.feed(_sig(Role.BOUNDARY, at=T0 + 10))
    out = tracker.tick(T0 + 700)
    assert len(out) == 1, "说不清是什么工具的活动被当成空轮丢掉了"
    assert out[0].detail == "跑了 不到 1 分钟"
    assert "次" not in out[0].detail


# ── 子代理指名（2026-11-30 F 批） ────────────────────────────────────────
#
# 2026-11-29 真机截图反馈：「一个会话分支下延伸的子代理没有进行独立标注，
# 当某个子代理出问题时，没办法让用户直观地知道」。
#
# 根因：子代理的记录在**另一个文件**里
# （`<proj>/<session>/subagents/agent-<hex>.jsonl`），而那些行的
# `sessionId` 与父会话 100% 相同 → 主会话与全部子代理落进同一个
# `(agent, session)` 桶，「在兜圈子」只能说到会话一级。
# 本机一个会话挂 26 个子代理时，那句话等于没说。
#
# 本轮**不加桶键那一维**（那要回答九个语义问题，见
# `06-随手笔记/子代理无独立标注-2026-11-29.md`），只加可观测性：
# 让通知能指名。

def _loop(tracker: ProgressTracker, *, subagent: str = "",
          steps: int = 3) -> list:
    """同一个 kind 连失 `steps` 次，可选带上子代理 id。"""
    out: list = []
    for step in range(steps):
        at = T0 + step
        tracker.feed(_action(at=at, action_id=f"tu_{step}",
                             subagent_id=subagent))
        out.extend(tracker.feed(_fail(at=at, action_id=f"tu_{step}",
                                      subagent_id=subagent)))
    return out


def test_the_loop_notice_names_the_subagent_that_is_looping() -> None:
    """连失三次的那条「在兜圈子」要说出是哪个子代理。"""
    tracker = ProgressTracker(TrackerConfig(failure_profile="heavy"))
    notices = _loop(tracker, subagent="a01877df2c4e9b31")
    retry = [n for n in notices if n.fingerprint.startswith("retry|")]
    assert retry, "没有升级出「在兜圈子」，这条用例没意义"
    assert "子代理 a01877df" in retry[0].detail


def test_no_subagent_means_no_clause() -> None:
    """父会话自己在兜圈子时，不该硬安一个子代理名字。"""
    tracker = ProgressTracker(TrackerConfig(failure_profile="heavy"))
    notices = _loop(tracker, subagent="")
    retry = [n for n in notices if n.fingerprint.startswith("retry|")]
    assert retry
    assert "子代理" not in retry[0].detail


def test_it_does_not_blame_a_subagent_that_barely_failed() -> None:
    """只贡献了少数几次失败的子代理，不许被说成"主要是它"。

    不设这道门槛的话，父会话自己连失三次、顺手带崩一个子代理一次，
    通知会读成"就是那个子代理干的"——那是误导，比不说更糟。
    """
    tracker = ProgressTracker()
    # 两次父会话自己的失败 + 一次子代理的失败 = 三次，够升级（门槛是 3）
    tracker.feed(_action(at=T0, action_id="tu_0"))
    tracker.feed(_fail(at=T0, action_id="tu_0"))
    tracker.feed(_action(at=T0 + 1, action_id="tu_1"))
    tracker.feed(_fail(at=T0 + 1, action_id="tu_1"))
    tracker.feed(_action(at=T0 + 2, action_id="tu_2",
                         subagent_id="aa11bb22"))
    notices = tracker.feed(_fail(at=T0 + 2, action_id="tu_2",
                                 subagent_id="aa11bb22"))
    retry = [n for n in notices if n.fingerprint.startswith("retry|")]
    assert retry == [], "不同子代理/父会话的失败不能串成同一条重试链"


def test_it_names_the_worst_of_several_subagents() -> None:
    """并派好几个子代理时，指名连续失败最多的那个，不是第一个。"""
    tracker = ProgressTracker(TrackerConfig(failure_profile="heavy"))
    for step, who in enumerate(["aa11bb22", "cc33dd44", "aa11bb22", "cc33dd44",
                                "aa11bb22"]):
        at = T0 + step
        tracker.feed(_action(at=at, action_id=f"tu_{step}", subagent_id=who))
        notices = tracker.feed(_fail(at=at, action_id=f"tu_{step}",
                                     subagent_id=who))
    retry = [n for n in notices if n.fingerprint.startswith("retry|")]
    assert retry, "五次失败没升级"
    assert "子代理 aa11bb22" in retry[0].detail
    assert "cc33dd44" not in retry[0].detail


def test_a_subagent_success_clears_its_own_streak_only() -> None:
    """一个子代理恢复，不该把别的子代理的连续失败也清零。"""
    tracker = ProgressTracker()
    for step in range(3):
        at = T0 + step
        tracker.feed(_action(at=at, action_id=f"a_{step}",
                             subagent_id="aa11bb22"))
        tracker.feed(_fail(at=at, action_id=f"a_{step}",
                           subagent_id="aa11bb22"))
    # 另一个子代理失败一次
    tracker.feed(_action(at=T0 + 3, action_id="b_0", subagent_id="cc33dd44"))
    tracker.feed(_fail(at=T0 + 3, action_id="b_0", subagent_id="cc33dd44"))
    # 第二个成功 → 只清它自己
    tracker.feed(_action(at=T0 + 4, action_id="b_1", subagent_id="cc33dd44"))
    tracker.feed(_sig(Role.OUTCOME, at=T0 + 4, action_id="b_1", ok=True,
                      subagent_id="cc33dd44"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert state.subagent_fail.get("cc33dd44") == 0
    assert state.subagent_fail.get("aa11bb22") == 3, (
        "一个子代理恢复把别的子代理的连续失败也清了")


def test_the_parent_count_is_unchanged_by_the_new_dimension() -> None:
    """**父会话口径一个字不改**：子代理的步数今天算进父会话，
    用户看到的「共 M 步」不能因为加了这一维就变小。"""
    plain = ProgressTracker()
    for step in range(3):
        at = T0 + step
        plain.feed(_action(at=at, action_id=f"tu_{step}"))
        plain.feed(_fail(at=at, action_id=f"tu_{step}"))
    with_sub = ProgressTracker()
    for step in range(3):
        at = T0 + step
        with_sub.feed(_action(at=at, action_id=f"tu_{step}",
                              subagent_id="aa11bb22"))
        with_sub.feed(_fail(at=at, action_id=f"tu_{step}",
                            subagent_id="aa11bb22"))
    left = plain.state_of("some-agent", "s1")
    right = with_sub.state_of("some-agent", "s1")
    assert left is not None and right is not None
    assert right.actions == left.actions
    assert sum(right.fail_streak.values()) == sum(left.fail_streak.values())
    assert right.rounds == left.rounds


@pytest.mark.parametrize("role", [Role.BOUNDARY, Role.WAITING])
def test_a_subagent_boundary_does_not_put_the_parent_to_wait(role: Role) -> None:
    """子代理回合结束只记活动，不推进父会话完成时钟或改成等你输入。"""
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="parent", kind="Bash"))
    tracker.feed(_sig(role, at=T0 + 1, subagent_id="aa11bb22"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert state.light.value == "running"
    assert state.last_event_at == T0
    assert state.last_activity_at == T0
    assert state.subagent_seen["aa11bb22"] == T0 + 1


def test_the_transcript_agent_id_reaches_the_signal() -> None:
    """端到端：转录里的顶层 `agentId` 一路透传到 Signal。

    这是整条链的起点——解析器原来把这个字段扔了
    （`events.py` 的 `common` 只取 sessionId / isSidechain / …）。
    """
    from plugin.plugins.agent_deskmate.events import parse_transcript_line
    from plugin.plugins.agent_deskmate.progress import signal_from_event

    line = json.dumps({
        "type": "assistant", "sessionId": "sess-1", "isSidechain": True,
        "agentId": "a01877df2c4e9b31", "cwd": WD,
        "timestamp": "2026-11-30T04:30:40.344Z",
        "message": {"role": "assistant", "stop_reason": "tool_use",
                    "content": [{"type": "tool_use", "id": "tu_1",
                                 "name": "Bash",
                                 "input": {"command": "ls"}}]},
    }, ensure_ascii=False)
    events = parse_transcript_line(line)
    assert events, "一条事件都没解析出来"
    assert all(e.subagent_id == "a01877df2c4e9b31" for e in events)
    signals = [s for s in (signal_from_event(e) for e in events) if s]
    assert signals, "一个信号都没建出来"
    assert all(s.subagent_id == "a01877df2c4e9b31" for s in signals)


def test_a_main_transcript_line_has_no_subagent_id() -> None:
    """主转录没有 `agentId`（本机实测 79626 行 0 次）→ 空串，不是 None。"""
    from plugin.plugins.agent_deskmate.events import parse_transcript_line

    line = json.dumps({
        "type": "assistant", "sessionId": "sess-1",
        "cwd": WD, "timestamp": "2026-11-30T04:30:40.344Z",
        "message": {"role": "assistant", "stop_reason": "tool_use",
                    "content": [{"type": "tool_use", "id": "tu_1",
                                 "name": "Bash",
                                 "input": {"command": "ls"}}]},
    }, ensure_ascii=False)
    events = parse_transcript_line(line)
    assert events
    assert all(e.subagent_id == "" for e in events)


def test_failure_profiles_control_immediate_red_and_retry_thresholds() -> None:
    for profile, expected_light in (("light", "running"),
                                    ("medium", "running"),
                                    ("heavy", "error")):
        tracker = ProgressTracker(TrackerConfig(failure_profile=profile))
        tracker.feed(_action(at=T0, action_id="tu_1", kind="Bash"))
        tracker.feed(_fail(at=T0 + 1, action_id="tu_1", kind="Bash"))
        state = tracker.state_of("some-agent", "s1")
        assert state is not None
        assert state.light.value == expected_light


def test_medium_profile_waits_for_five_failures_before_loop_notice() -> None:
    tracker = ProgressTracker(TrackerConfig(failure_profile="medium"))
    notices = []
    for step in range(5):
        at = T0 + step
        tracker.feed(_action(at=at, action_id=f"tu_{step}", kind="Bash"))
        notices.extend(tracker.feed(_fail(at=at, action_id=f"tu_{step}",
                                          kind="Bash")))
    assert len(notices) == 1
    assert notices[0].fingerprint.startswith("retry|")


def test_intent_metadata_persists_without_advancing_activity() -> None:
    tracker = ProgressTracker()
    assert tracker.observe_intent("codex", "s1", "修复 Hub 标题", "先读渲染分支")
    state = tracker.state_of("codex", "s1")
    assert state is not None
    assert state.intent_user_task == "修复 Hub 标题"
    assert state.intent_agent_lead == "先读渲染分支"
    assert state.last_event_at == 0
    assert state.rounds == 0
    assert not tracker.observe_intent("codex", "s1", "修复 Hub 标题", "先读渲染分支")
    assert not tracker.observe_intent("codex", "s1", "bad\ngoal", "")


def test_new_goal_clears_recent_direction_but_turn_end_keeps_goal() -> None:
    tracker = ProgressTracker()
    tracker.observe_intent("claude-code", "s1", "旧目标", "旧方向")
    tracker.observe_intent("claude-code", "s1", "新目标", "")
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.intent_user_task == "新目标"
    assert state.intent_agent_lead == ""
    tracker.observe_intent("claude-code", "s1", agent_lead="近期方向")
    assert tracker.clear_intent_lead("claude-code", "s1")
    assert state.intent_user_task == "新目标"
    assert state.intent_agent_lead == ""


def test_new_user_activity_recovers_a_confirmed_error_episode() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_1", kind="Bash"))
    tracker.feed(_fail(at=T0 + 1, action_id="tu_1", kind="Bash"))
    assert tracker.tick(T0 + 121)
    state = tracker.state_of("some-agent", "s1")
    assert state is not None and state.light.value == "error"

    assert tracker.feed(_sig(Role.ACTIVITY, at=T0 + 122)) == []
    assert state.light.value == "running"
    assert state.pending_failures == {}
    assert state.open_actions == {}
    assert state.rounds == 0
    assert state.last_activity_at == T0 + 122


def test_boundary_alone_does_not_hide_an_unrecovered_error() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_1", kind="Bash"))
    tracker.feed(_fail(at=T0 + 1, action_id="tu_1", kind="Bash"))
    assert tracker.tick(T0 + 121)
    tracker.feed(_boundary(at=T0 + 122))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None and state.light.value == "error"


def test_subagent_activity_does_not_recover_the_parent_error() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_1", kind="Bash"))
    tracker.feed(_fail(at=T0 + 1, action_id="tu_1", kind="Bash"))
    assert tracker.tick(T0 + 121)
    tracker.feed(_sig(Role.ACTIVITY, at=T0 + 122, subagent_id="agent-1"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None and state.light.value == "error"
    assert state.subagent_seen["agent-1"] == T0 + 122


# ── Hub 第二行近期行为（2026-12-14） ──────────────────────────────────────


def test_recent_actions_are_bounded_and_only_store_safe_fields() -> None:
    tracker = ProgressTracker()
    for step in range(8):
        at = T0 + step
        tracker.feed(_action(at=at, action_id=f"tu_{step}", kind="Bash"))
        tracker.feed(_ok(at=at, action_id=f"tu_{step}", kind="Bash"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert len(state.recent_actions) == 6
    assert state.recent_actions[0].action_id == "tu_2"
    assert state.recent_actions[-1].action_id == "tu_7"
    assert state.recent_actions[-1].ok is True
    assert set(vars(state.recent_actions[-1])) == {
        "action_id", "kind", "started_at", "ended_at", "ok",
    }


def test_new_user_activity_clears_recent_actions() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_1", kind="Bash"))
    tracker.feed(_ok(at=T0 + 1, action_id="tu_1", kind="Bash"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None and len(state.recent_actions) == 1
    tracker.feed(_sig(Role.ACTIVITY, at=T0 + 2))
    assert state.recent_actions == deque(maxlen=6)


def test_subagent_actions_do_not_enter_parent_recent_behavior() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_sub", kind="Task",
                         subagent_id="agent-1"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert len(state.recent_actions) == 0


def test_same_completion_round_is_not_reemitted_after_cooldown() -> None:
    tracker = ProgressTracker(TrackerConfig(
        extra_notify_roles=frozenset({"boundary"}),
        completion_quiet_seconds=30,
    ))
    tracker.feed(_action(at=T0, action_id="tu_1", kind="Bash"))
    tracker.feed(_boundary(at=T0 + 1))
    assert len(tracker.tick(T0 + 31)) == 1
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    # Simulate a stale/restored copy of the same completion boundary arriving
    # after the old 120-second coalescing window.
    state.last_round = (1, 1, (("Bash", 1),), T0 + 1)
    state.completion_due_at = T0 + 200
    state.light = Light.WAITING
    state.waiting_kind = "input"
    assert tracker.tick(T0 + 200) == []


def test_self_inflicted_outcome_is_not_recent_agent_behavior() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_1", kind="Bash"))
    tracker.feed(_fail(at=T0 + 1, action_id="tu_1", kind="Bash",
                       self_inflicted=True))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert state.recent_actions[0].ended_at == 0
    assert state.recent_actions[0].ok is None


def test_new_user_task_recovers_a_stopped_session() -> None:
    tracker = ProgressTracker()
    tracker.stop("claude-code", "resumed-session", 100.0, reason="exit")
    assert tracker.counts()["stopped"] == 1
    notices = tracker.feed(Signal(
        role=Role.ACTIVITY, agent="claude-code", session="resumed-session",
        workspace=None, at=101.0,
    ))
    assert notices == []
    state = tracker._sessions[("claude-code", "resumed-session")]
    assert state.light is Light.RUNNING
    assert state.last_event_at == 101.0
    assert state.last_activity_at == 101.0


# ── 第三行阶段任务（2026-12-15）──────────────────────────────────────


def test_stage_tracks_lead_and_tool_changes_without_poll_rewrites():
    tracker = ProgressTracker()
    tracker.observe_intent("claude-code", "s1", "修复 Hub", "先定位标题回退分支，再补回归测试。")
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert (state.stage_kind, state.stage_task, state.expected_task) == (
        "locate", "先定位标题回退分支", "补回归测试")
    assert not tracker.observe_intent("claude-code", "s1", "修复 Hub", "先定位标题回退分支，再补回归测试。")
    tracker.feed(_action(at=T0 + 1, action_id="tu_1", kind="Read"))
    assert state.stage_task == "先定位标题回退分支"
    tracker.observe_intent("claude-code", "s1", agent_lead="修改标题清洗规则")
    tracker.feed(_action(at=T0 + 2, action_id="tu_2", kind="Edit"))
    assert state.stage_kind == "modify"
    assert state.stage_task == "修改标题清洗规则"


def test_tool_only_sequence_advances_locate_modify_verify():
    from types import SimpleNamespace

    from plugin.plugins.agent_deskmate.project_facts import facts_from_tool_use

    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_1", kind="Read"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None and state.stage_kind == "locate"
    tracker.feed(_action(at=T0 + 1, action_id="tu_2", kind="Edit"))
    assert state.stage_kind == "modify"
    facts = facts_from_tool_use("Bash", {"command": "pytest -q"}, observed_at=T0 + 2)
    tracker.observe_project_facts(SimpleNamespace(
        agent="some-agent", session="s1", ts=T0 + 2, event="tool_use",
        tool_use_id="tu_3", project_facts=facts, subagent_id=""))
    tracker.feed(_action(at=T0 + 2, action_id="tu_3", kind="Bash"))
    assert state.stage_kind == "verify"
    assert state.stage_task == "运行回归与验证"


def test_waiting_and_new_activity_override_or_reset_stage():
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_1", kind="Read"))
    tracker.feed(_sig(Role.WAITING, at=T0 + 1, waiting_kind="approval"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None
    assert state.stage_kind == "wait"
    assert state.stage_task == "等待审批后继续"
    tracker.feed(_sig(Role.ACTIVITY, at=T0 + 2))
    assert (state.stage_task, state.expected_task, state.stage_kind) == ("", "", "")


def test_subagent_tool_activity_does_not_advance_parent_stage():
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_parent", kind="Read"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None and state.stage_kind == "locate"
    tracker.feed(_action(at=T0 + 1, action_id="tu_sub", kind="Edit", subagent_id="sub-1"))
    assert state.stage_kind == "locate"


def test_optional_stage_policy_is_injected_without_changing_default_path():
    from plugin.plugins.agent_deskmate.stage_policy import StageContext, StageTask

    class FakePolicy:
        def derive(self, context: StageContext):
            assert context.stage_kind == "locate"
            return StageTask(text="定位面板加载错误", kind="locate", source="fake")

    tracker = ProgressTracker(stage_policy=FakePolicy())
    tracker.feed(_action(at=T0, action_id="tu_1", kind="Read"))
    state = tracker.state_of("some-agent", "s1")
    assert state is not None and state.stage_task == "定位面板加载错误"


def test_finished_round_uses_finish_stage():
    tracker = ProgressTracker()
    tracker.feed(_action(at=T0, action_id="tu_1", kind="Edit"))
    tracker.feed(_boundary(at=T0 + 1))
    tracker.tick(T0 + 601)
    state = tracker.state_of("some-agent", "s1")
    assert state is not None and state.stage_kind == "finish"
