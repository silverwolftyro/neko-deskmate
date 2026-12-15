"""Claude Stop 后台任务状态通道自动化测试。

覆盖：background_snapshot / tracker.observe_stop / _settle_finished_round /
_wait_for_input / waiting_view.session_cards / hooksetup Stop 安装卸载 /
hook_relay._forward_stop / approval._handle_stop。
"""
from __future__ import annotations

import json
import socket
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from plugin.plugins.agent_deskmate.approval import (
    STOP_PATH,
    ApprovalGateway,
)
from plugin.plugins.agent_deskmate.background import (
    BACKGROUND_ACTIVE,
    BACKGROUND_CLEAR,
    BACKGROUND_SCHEDULED,
    BACKGROUND_UNKNOWN,
    BACKGROUND_UNOBSERVED,
    DEFAULT_BACKGROUND_SILENCE_SECONDS,
    background_is_stale,
    background_snapshot,
    normalize_background_silence,
)
from plugin.plugins.agent_deskmate.hook_relay import (
    HEALTH_TOKEN_HEADER,
    _forward_stop,
    _relay_token,
)
from plugin.plugins.agent_deskmate.hooksetup import (
    RELAY_MARKER,
    SESSION_END_MARKER,
    STOP_EVENT_NAME,
    STOP_MARKER,
    install_hook,
    is_ours,
    read_settings,
    uninstall_hook,
)
from plugin.plugins.agent_deskmate.progress import (
    Role,
    Signal,
)
from plugin.plugins.agent_deskmate.tracker import (
    Light,
    ProgressTracker,
    TrackerConfig,
)
from plugin.plugins.agent_deskmate.waiting_view import (
    HUB_CONFIRM_BACKGROUND_END_ENTRY,
    WaitingState,
    build_waiting_actions,
    build_waiting_html,
    session_cards,
)

T0 = 1_700_000_000.0
WD = r"D:\demo"
PLUGIN_DIR = Path(__file__).resolve().parents[1]


class ListLogger:
    def info(self, message: str, *args: object) -> None:
        pass
    def warning(self, message: str, *args: object) -> None:
        pass
    def error(self, message: str, *args: object) -> None:
        pass


# ── helpers ──────────────────────────────────────────────────────────────

def _action(at: float = T0, *, action_id: str = "tu_1", kind: str = "Bash",
            agent: str = "claude-code", session: str = "s1") -> Signal:
    return Signal(role=Role.ACTION, agent=agent, session=session,
                  workspace=WD, at=at, action_id=action_id, kind=kind)


def _outcome(at: float = T0, *, action_id: str | None = "tu_1", ok: bool = True,
             kind: str = "Bash", agent: str = "claude-code", session: str = "s1") -> Signal:
    return Signal(role=Role.OUTCOME, agent=agent, session=session,
                  workspace=WD, at=at, action_id=action_id, ok=ok, kind=kind)


def _boundary(at: float = T0, *, agent: str = "claude-code", session: str = "s1",
              source: str = "assistant") -> Signal:
    return Signal(role=Role.BOUNDARY, agent=agent, session=session,
                  workspace=WD, at=at, source_type=source)


def _waiting(at: float = T0, *, agent: str = "claude-code", session: str = "s1",
             kind: str = "input", waiting_action_id: str | None = None) -> Signal:
    return Signal(role=Role.WAITING, agent=agent, session=session,
                  workspace=WD, at=at, waiting_kind=kind,
                  waiting_action_id=waiting_action_id)


def _tracker() -> ProgressTracker:
    return ProgressTracker(TrackerConfig(
        extra_notify_roles=frozenset({"boundary"})))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 1. background_snapshot
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class TestBackgroundSnapshot:
    """background_snapshot 的边界条件。"""

    def test_two_empty_lists_returns_clear(self) -> None:
        status, bg, crons = background_snapshot({
            "background_tasks": [], "session_crons": []
        })
        assert status == BACKGROUND_CLEAR
        assert bg == 0 and crons == 0

    def test_non_empty_tasks_is_active(self) -> None:
        status, bg, crons = background_snapshot({
            "background_tasks": [{"id": "t1"}], "session_crons": []
        })
        assert status == BACKGROUND_ACTIVE
        assert bg == 1 and crons == 0

    def test_tasks_plus_crons_is_active(self) -> None:
        status, bg, crons = background_snapshot({
            "background_tasks": [{"id": "t1"}], "session_crons": [{"id": "c1"}]
        })
        assert status == BACKGROUND_ACTIVE
        assert bg == 1 and crons == 1

    def test_only_crons_is_scheduled(self) -> None:
        status, bg, crons = background_snapshot({
            "background_tasks": [], "session_crons": [{"id": "c1"}]
        })
        assert status == BACKGROUND_SCHEDULED
        assert bg == 0 and crons == 1

    def test_missing_tasks_key_returns_unknown(self) -> None:
        status, bg, crons = background_snapshot({"session_crons": []})
        assert status == BACKGROUND_UNKNOWN
        assert bg == 0 and crons == 0

    def test_missing_crons_key_returns_unknown(self) -> None:
        status, bg, crons = background_snapshot({"background_tasks": []})
        assert status == BACKGROUND_UNKNOWN
        assert bg == 0 and crons == 0

    def test_missing_both_keys_returns_unknown(self) -> None:
        status, bg, crons = background_snapshot({})
        assert status == BACKGROUND_UNKNOWN

    def test_non_dict_payload_returns_unknown(self) -> None:
        status, bg, crons = background_snapshot(None)  # type: ignore[arg-type]
        assert status == BACKGROUND_UNKNOWN

    def test_tasks_not_a_list_returns_unknown(self) -> None:
        status, bg, crons = background_snapshot({
            "background_tasks": "oops", "session_crons": []
        })
        assert status == BACKGROUND_UNKNOWN

    def test_crons_not_a_list_returns_unknown(self) -> None:
        status, bg, crons = background_snapshot({
            "background_tasks": [], "session_crons": "oops"
        })
        assert status == BACKGROUND_UNKNOWN

    def test_tasks_none_returns_unknown(self) -> None:
        status, bg, crons = background_snapshot({
            "background_tasks": None, "session_crons": []
        })
        assert status == BACKGROUND_UNKNOWN

    def test_missing_field_never_treated_as_clear(self) -> None:
        """缺字段绝不能当 clear——那是旧版本的形状，不能推断"没有后台任务"。"""
        status, _, _ = background_snapshot({"session_crons": []})
        assert status != BACKGROUND_CLEAR
        assert status == BACKGROUND_UNKNOWN


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 2. tracker.observe_stop
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class TestTrackerObserveStop:
    """observe_stop 状态机边界。"""

    def test_active_sets_running_light(self) -> None:
        tracker = _tracker()
        tracker.feed(_action(T0))
        assert tracker.observe_stop("claude-code", "s1", T0 + 1,
                                    BACKGROUND_ACTIVE, tasks=2, crons=0)
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.light is Light.RUNNING
        assert state.background_status == BACKGROUND_ACTIVE
        assert state.waiting_kind == ""

    def test_scheduled_sets_waiting_with_background_kind(self) -> None:
        tracker = _tracker()
        tracker.feed(_action(T0))
        assert tracker.observe_stop("claude-code", "s1", T0 + 1,
                                    BACKGROUND_SCHEDULED, tasks=0, crons=3)
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.light is Light.WAITING
        assert state.waiting_kind == "background"
        assert state.background_status == BACKGROUND_SCHEDULED

    def test_unknown_sets_waiting_with_background_kind(self) -> None:
        tracker = _tracker()
        tracker.feed(_action(T0))
        assert tracker.observe_stop("claude-code", "s1", T0 + 1,
                                    BACKGROUND_UNKNOWN, tasks=1, crons=0)
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.light is Light.WAITING
        assert state.waiting_kind == "background"

    def test_clear_after_active_sets_waiting_input(self) -> None:
        """Stop clear 后应按 30s 确认再 idle，不立刻 idle。"""
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        # 先有 active
        assert tracker.observe_stop("claude-code", "s1", T0 + 2,
                                    BACKGROUND_ACTIVE, tasks=1)
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.light is Light.RUNNING
        # 后 clear
        assert tracker.observe_stop("claude-code", "s1", T0 + 3,
                                    BACKGROUND_CLEAR, tasks=0, crons=0)
        assert state.light is Light.WAITING
        assert state.waiting_kind == "input"
        assert state.completion_due_at == T0 + 3 + 30.0
        # 严格小于 due 时不 idle
        assert tracker.tick(T0 + 32) == []
        # 达到/超过 due 时 idle
        notices = tracker.tick(T0 + 34)
        assert len(notices) == 1
        assert notices[0].role is Role.BOUNDARY
        assert state.light is Light.IDLE

    def test_stop_clear_does_not_overwrite_plan_review(self) -> None:
        """plan / question / approval 不被 clear 覆盖。"""
        tracker = _tracker()
        tracker.feed(_waiting(T0, kind="plan_review", waiting_action_id="p1"))
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.waiting_kind == "plan_review"
        # clear 不应覆盖 plan_review
        assert tracker.observe_stop("claude-code", "s1", T0 + 1,
                                    BACKGROUND_CLEAR, tasks=0, crons=0)
        assert state.waiting_kind == "plan_review"
        assert state.light is Light.WAITING

    def test_stop_clear_does_not_overwrite_question(self) -> None:
        tracker = _tracker()
        tracker.feed(_waiting(T0, kind="question", waiting_action_id="q1"))
        state = tracker.state_of("claude-code", "s1")
        assert tracker.observe_stop("claude-code", "s1", T0 + 1,
                                    BACKGROUND_CLEAR, tasks=0, crons=0)
        assert state.waiting_kind == "question"

    def test_stop_clear_does_not_overwrite_approval(self) -> None:
        tracker = _tracker()
        tracker.feed(_waiting(T0, kind="approval", waiting_action_id="a1"))
        state = tracker.state_of("claude-code", "s1")
        assert tracker.observe_stop("claude-code", "s1", T0 + 1,
                                    BACKGROUND_CLEAR, tasks=0, crons=0)
        assert state.waiting_kind == "approval"

    def test_stop_clear_sets_completion_only_when_last_round_exists(self) -> None:
        """有 last_round 才设 completion_due_at；纯 action 无 boundary 不设。"""
        tracker = _tracker()
        tracker.feed(_action(T0))
        # 只有 action，没有 boundary → last_round 为 None
        assert tracker.observe_stop("claude-code", "s1", T0 + 1,
                                    BACKGROUND_CLEAR, tasks=0, crons=0)
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.completion_due_at is None

    def test_stop_clears_error_light_after_failure_confirmed(self) -> None:
        """clear 在 ERROR 状态下保留 ERROR（不覆盖），仅更新 background 字段。"""
        tracker = ProgressTracker(TrackerConfig(failure_profile="heavy"))
        tracker.feed(_action(T0))
        tracker.feed(_outcome(T0 + 1, ok=False))
        # 用 heavy profile 让单次失败立刻标红
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.light is Light.ERROR
        # observe_stop(CLEAR) 在 ERROR 时保留灯，只更新 background 字段
        assert tracker.observe_stop("claude-code", "s1", T0 + 2,
                                    BACKGROUND_CLEAR, tasks=0, crons=0) is True
        assert state.light is Light.ERROR  # 不覆盖 ERROR
        assert state.background_status == BACKGROUND_CLEAR

    def test_stop_active_clears_completion_due_at(self) -> None:
        """active/scheduled/unknown 禁止完成确认：completion_due_at 必须清掉。"""
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.completion_due_at == T0 + 1 + 30.0
        # 来了 active → 清掉
        assert tracker.observe_stop("claude-code", "s1", T0 + 2,
                                    BACKGROUND_ACTIVE, tasks=1)
        assert state.completion_due_at is None

    def test_stop_unknown_clears_completion_due_at(self) -> None:
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        state = tracker.state_of("claude-code", "s1")
        assert tracker.observe_stop("claude-code", "s1", T0 + 2,
                                    BACKGROUND_UNKNOWN, tasks=1)
        assert state.completion_due_at is None

    def test_stop_clears_waiting_episode_on_active(self) -> None:
        """active 状态会清 waiting_episode，但 plan_review/question/approval 保留。"""
        tracker = _tracker()
        tracker.feed(_waiting(T0, kind="plan_review", waiting_action_id="p1"))
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.waiting_episode == T0
        # active + waiting_kind=plan_review → 保留 waiting_episode（early return）
        assert tracker.observe_stop("claude-code", "s1", T0 + 1,
                                    BACKGROUND_ACTIVE, tasks=1) is True
        assert state.waiting_episode == T0  # plan_review 不被 active 覆盖
        assert state.waiting_escalated is False
        assert state.background_status == BACKGROUND_ACTIVE

    def test_confirmation_requires_silence_timeout_and_never_terminates_session(self) -> None:
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        tracker.observe_stop("claude-code", "s1", T0 + 2,
                             BACKGROUND_ACTIVE, tasks=1)
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.background_observed_at == T0 + 2
        assert not tracker.confirm_background_clear(
            "claude-code", "s1", T0 + 1801, 1800)
        assert state.background_status == BACKGROUND_ACTIVE
        assert tracker.confirm_background_clear(
            "claude-code", "s1", T0 + 1802, 1800)
        assert state.background_status == BACKGROUND_CLEAR
        assert state.light is Light.WAITING
        assert state.waiting_kind == "input"
        assert state.completion_due_at == T0 + 1802 + 30
        assert not tracker.confirm_background_clear(
            "claude-code", "s1", T0 + 3602, 1800)

    def test_zero_silence_timeout_disables_manual_confirmation(self) -> None:
        tracker = _tracker()
        tracker.observe_stop("claude-code", "s1", T0,
                             BACKGROUND_UNKNOWN, tasks=0)
        assert not tracker.confirm_background_clear(
            "claude-code", "s1", T0 + 99999, 0)

    def test_stop_on_already_stopped_session_returns_false(self) -> None:
        tracker = _tracker()
        tracker.stop("claude-code", "s1", T0)
        assert tracker.observe_stop("claude-code", "s1", T0 + 1,
                                    BACKGROUND_ACTIVE, tasks=1) is False

    def test_stop_creates_session_if_missing(self) -> None:
        tracker = _tracker()
        assert tracker.observe_stop("claude-code", "s99", T0,
                                    BACKGROUND_ACTIVE, tasks=1)
        state = tracker.state_of("claude-code", "s99")
        assert state is not None
        assert state.light is Light.RUNNING


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 3. tracker._settle_finished_round + _wait_for_input 组合
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class TestTrackerSettleAndWaitForInput:
    """_settle_finished_round 与 _wait_for_input 的交互。"""

    def test_active_blocks_boundary_notice_under_600s(self) -> None:
        """active 状态下 30s/600s 都不发 boundary、不 idle。"""
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        assert tracker.observe_stop("claude-code", "s1", T0 + 2,
                                    BACKGROUND_ACTIVE, tasks=1)
        # 30s 后不 idle
        assert tracker.tick(T0 + 32) == []
        # 600s 后也不 idle
        assert tracker.tick(T0 + 603) == []
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.light is not Light.IDLE

    def test_scheduled_blocks_boundary_notice_under_600s(self) -> None:
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        assert tracker.observe_stop("claude-code", "s1", T0 + 2,
                                    BACKGROUND_SCHEDULED, crons=1)
        assert tracker.tick(T0 + 603) == []
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.light is not Light.IDLE

    def test_unknown_blocks_boundary_notice_under_600s(self) -> None:
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        assert tracker.observe_stop("claude-code", "s1", T0 + 2,
                                    BACKGROUND_UNKNOWN, tasks=1)
        assert tracker.tick(T0 + 603) == []
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.light is not Light.IDLE

    def test_clear_then_30s_confirmation_before_idle(self) -> None:
        """clear 后等 30s 才 idle（非 600s 的 boundary 门槛）。"""
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        assert tracker.observe_stop("claude-code", "s1", T0 + 2,
                                    BACKGROUND_ACTIVE, tasks=1)
        assert tracker.observe_stop("claude-code", "s1", T0 + 3,
                                    BACKGROUND_CLEAR, tasks=0, crons=0)
        # 29s: 不 idle
        assert tracker.tick(T0 + 32) == []
        # 31s: idle
        notices = tracker.tick(T0 + 34)
        assert len(notices) == 1
        assert notices[0].role is Role.BOUNDARY
        assert notices[0].light is Light.IDLE

    def test_stop_clear_before_boundary_then_boundary_arrives(self) -> None:
        """Stop clear 先于 boundary：clear 无 last_round 不设 completion_due_at，
        后到的 boundary 以自己时刻为起点设 30s 确认。"""
        tracker = _tracker()
        tracker.feed(_action(T0))
        # Stop clear 先到：无 last_round → completion_due_at 为 None
        assert tracker.observe_stop("claude-code", "s1", T0 + 1,
                                    BACKGROUND_CLEAR, tasks=0, crons=0)
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.waiting_kind == "input"
        assert state.completion_due_at is None
        # boundary 后到：以 boundary 时刻重设计时
        tracker.feed(_boundary(T0 + 2))
        assert state.completion_due_at == T0 + 2 + 30.0

    def test_boundary_before_stop_clear_normal_flow(self) -> None:
        """boundary 先于 Stop clear：clear 以自己时刻为起点重设 30s 确认。"""
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.completion_due_at == T0 + 1 + 30.0
        # 后到 clear：以 clear 时刻重设计时
        assert tracker.observe_stop("claude-code", "s1", T0 + 2,
                                    BACKGROUND_CLEAR, tasks=0, crons=0)
        # completion_due_at 被 clear 的时刻刷新
        assert state.completion_due_at == T0 + 2 + 30.0

    def test_new_action_after_stop_clear_cancels_pending_completion(self) -> None:
        """clear 后新 action 取消 pending completion_due_at，不因旧 active 立刻
        显示等你输入。"""
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        tracker.observe_stop("claude-code", "s1", T0 + 2,
                             BACKGROUND_CLEAR, tasks=0, crons=0)
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.waiting_kind == "input"
        # 新 action
        tracker.feed(_action(T0 + 3, action_id="tu_2"))
        assert state.light is Light.RUNNING
        assert state.waiting_kind == ""
        assert state.completion_due_at is None

    def test_plan_review_blocks_immediate_waiting_input_after_stop_clear(self) -> None:
        """clear 后有 plan_review，不显示等你输入。"""
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        tracker.feed(_waiting(T0 + 2, kind="plan_review", waiting_action_id="p1"))
        assert tracker.observe_stop("claude-code", "s1", T0 + 3,
                                    BACKGROUND_CLEAR, tasks=0, crons=0)
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.waiting_kind == "plan_review"
        assert state.completion_due_at is None

    def test_question_blocks_immediate_waiting_input_after_stop_clear(self) -> None:
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        tracker.feed(_waiting(T0 + 2, kind="question", waiting_action_id="q1"))
        assert tracker.observe_stop("claude-code", "s1", T0 + 3,
                                    BACKGROUND_CLEAR, tasks=0, crons=0)
        state = tracker.state_of("claude-code", "s1")
        assert state.waiting_kind == "question"

    def test_approval_blocks_immediate_waiting_input_after_stop_clear(self) -> None:
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        tracker.feed(_waiting(T0 + 2, kind="approval", waiting_action_id="a1"))
        assert tracker.observe_stop("claude-code", "s1", T0 + 3,
                                    BACKGROUND_CLEAR, tasks=0, crons=0)
        state = tracker.state_of("claude-code", "s1")
        assert state.waiting_kind == "approval"

    def test_pending_completions_excludes_active_background(self) -> None:
        """pending_completions 不导出 active/unknown 状态。"""
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.feed(_boundary(T0 + 1))
        # active
        tracker.observe_stop("claude-code", "s1", T0 + 2,
                             BACKGROUND_ACTIVE, tasks=1)
        assert tracker.pending_completions() == []
        # unknown
        tracker.observe_stop("claude-code", "s1", T0 + 3,
                             BACKGROUND_UNKNOWN, tasks=1)
        assert tracker.pending_completions() == []

    def test_session_end_still_marks_stopped_over_background(self) -> None:
        """SessionEnd 仍优先 stopped，即使之前有 background active。"""
        tracker = _tracker()
        tracker.feed(_action(T0))
        tracker.observe_stop("claude-code", "s1", T0 + 1,
                             BACKGROUND_ACTIVE, tasks=2)
        tracker.stop("claude-code", "s1", T0 + 2, reason="logout")
        state = tracker.state_of("claude-code", "s1")
        assert state is not None
        assert state.light is Light.STOPPED
        assert state.background_status == BACKGROUND_CLEAR
        assert tracker.counts()["stopped"] == 1


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 4. Hub / waiting_view
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class TestHubBackgroundStatus:
    """Hub 对后台状态的展示规则。"""

    def _make_state(self, background_status: str = BACKGROUND_UNOBSERVED,
                    light: str = "running", rounds: int = 1,
                    waiting_kind: str = "", elapsed: float = 10.0,
                    background_observed_at: float | None = None) -> SimpleNamespace:
        return SimpleNamespace(
            agent="claude-code", session="s1", workspace=WD,
            light=light, last_event_at=T0 + 10 - elapsed,
            background_status=background_status,
            background_observed_at=(T0 + 10 - elapsed
                                    if background_observed_at is None
                                    else background_observed_at),
            open_actions={}, rounds=rounds,
            round_kinds={}, waiting_kind=waiting_kind,
            waiting_action_id=None, close_cause="unknown",
            stopped_at=None,
        )

    def test_active_shows_running_with_background_detail_not_stopped(self) -> None:
        cards = session_cards(
            approvals=[], sessions=[self._make_state(
                background_status=BACKGROUND_ACTIVE, light="running")],
            now=T0 + 10,
        )
        assert len(cards) == 1
        html = build_waiting_html(WaitingState(cards=cards, notices=()))
        assert "运行中" in html
        assert "后台任务仍在运行" in html
        assert "后台运行中" not in html
        assert "已停下来" not in html

    def test_scheduled_shows_timed_wakeup_not_stopped(self) -> None:
        cards = session_cards(
            approvals=[], sessions=[self._make_state(
                background_status=BACKGROUND_SCHEDULED, light="waiting")],
            now=T0 + 10,
        )
        assert len(cards) == 1
        html = build_waiting_html(WaitingState(cards=cards, notices=()))
        assert "定时唤醒中" in html
        assert "等待定时唤醒" in html
        assert "后台等待中" not in html
        assert "已停下来" not in html

    def test_unknown_shows_unconfirmed_end_not_stopped(self) -> None:
        cards = session_cards(
            approvals=[], sessions=[self._make_state(
                background_status=BACKGROUND_UNKNOWN, light="running")],
            now=T0 + 10,
        )
        assert len(cards) == 1
        html = build_waiting_html(WaitingState(cards=cards, notices=()))
        assert "结束状态未确认" in html
        assert "Claude Code 未提供可确认的结束状态" not in html
        assert "后台状态未知" not in html
        assert "已停下来" not in html

    def test_approval_overrides_background_status_display(self) -> None:
        """有审批时仍显示审批状态（waiting），不显示后台状态。"""
        cards = session_cards(
            approvals=[{
                "request_id": "r1", "agent": "claude-code", "session_id": "s1",
                "state": "pending", "created_at": T0,
                "tool_name": "Bash", "tool_summary": "rm -rf build/",
                "working_directory": WD, "risk": "notice",
                "command_length": 20, "action_class": "recoverable",
                "plan": "", "uncertain": False, "uncertainty_reasons": (),
                "actions": (), "target_missing": False, "dry_run": False,
                "opaque_target": False,
            }],
            sessions=[self._make_state(
                background_status=BACKGROUND_ACTIVE, light="running")],
            now=T0 + 10,
        )
        assert len(cards) == 1
        # 有审批 → status 是 waiting（审批优先）
        assert cards[0].status == "waiting"

    def test_unobserved_pure_text_waiting_hidden_after_300s(self) -> None:
        """未观测到后台状态时，纯文字等待沿用既有 300 秒隐藏规则。"""
        # 纯文字 waiting_input: last_round=None, no background
        state = self._make_state(
            background_status=BACKGROUND_UNOBSERVED,
            light="waiting", waiting_kind="input",
            rounds=0, elapsed=350.0,
        )
        # last_round 为 None 的纯文字等待在 300s 后仍保留（grace 期逻辑）
        cards = session_cards(
            approvals=[], sessions=[state], now=T0 + 350,
        )
        # stale_text_waiting: last_round is None + waiting_kind=input + elapsed>300
        # → 不显示
        assert len(cards) == 0

    @pytest.mark.parametrize("status", [
        BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED, BACKGROUND_UNKNOWN,
    ])
    def test_background_pure_text_waiting_not_hidden_after_300s(
        self, status: str,
    ) -> None:
        """已知后台工作不能被纯文字等待的 300 秒显示寿命误清理。"""
        state = self._make_state(
            background_status=status,
            light="waiting", waiting_kind="input",
            rounds=0, elapsed=350.0,
        )
        cards = session_cards(
            approvals=[], sessions=[state], now=T0 + 350,
        )
        assert len(cards) == 1

    @pytest.mark.parametrize("status", [
        BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED, BACKGROUND_UNKNOWN,
    ])
    def test_silent_background_state_is_marked_without_auto_completion(
        self, status: str,
    ) -> None:
        state = self._make_state(
            background_status=status, light="running",
            background_observed_at=T0 - 1800)
        cards = session_cards(
            approvals=[], sessions=[state], now=T0,
            background_silence_seconds=1800)
        assert len(cards) == 1
        assert cards[0].background_stale is True
        assert state.background_status == status
        markup = build_waiting_html(WaitingState(cards=cards, notices=()))
        assert "后台状态未确认" in markup
        assert "不会自动判定结束" in markup
        expanded = build_waiting_html(WaitingState(
            cards=cards, notices=(),
            open_cards=((cards[0].agent, cards[0].session, True),)))
        assert "确认后台已结束" in expanded
        actions = build_waiting_actions(WaitingState(cards=cards, notices=()))
        assert any(spec["entry"] == HUB_CONFIRM_BACKGROUND_END_ENTRY
                   for spec in actions.values())

    def test_zero_silence_limit_does_not_mark_stale(self) -> None:
        state = self._make_state(
            background_status=BACKGROUND_ACTIVE, light="running",
            background_observed_at=T0 - 99999)
        cards = session_cards(
            approvals=[], sessions=[state], now=T0,
            background_silence_seconds=0)
        assert len(cards) == 1
        assert cards[0].background_stale is False
        assert "确认后台已结束" not in build_waiting_html(
            WaitingState(cards=cards, notices=()))

    def test_stale_transition_changes_signature_but_not_close_activity(self) -> None:
        state = self._make_state(
            background_status=BACKGROUND_ACTIVE, light="running",
            background_observed_at=T0 - 1799)
        before = session_cards(
            approvals=[], sessions=[state], now=T0,
            background_silence_seconds=1800)[0]
        after = session_cards(
            approvals=[], sessions=[state], now=T0 + 1,
            background_silence_seconds=1800)[0]
        assert before.background_stale is False
        assert after.background_stale is True
        assert before.signature() != after.signature()
        assert before.activity_signature() == after.activity_signature()

    def test_background_silence_configuration_is_bounded(self) -> None:
        assert DEFAULT_BACKGROUND_SILENCE_SECONDS == 1800
        assert normalize_background_silence(None) == 1800
        assert normalize_background_silence("bad") == 1800
        assert normalize_background_silence(-1) == 0
        assert normalize_background_silence(99999) == 86400
        assert background_is_stale(BACKGROUND_ACTIVE, 100, 1900, 1800)
        assert not background_is_stale(BACKGROUND_ACTIVE, 100, 1899, 1800)
        assert not background_is_stale(BACKGROUND_CLEAR, 100, 9999, 1800)

    def test_signature_changes_on_background_status(self) -> None:
        """background_status 变化触发卡片签名变化。"""
        s1 = self._make_state(background_status=BACKGROUND_ACTIVE)
        s2 = self._make_state(background_status=BACKGROUND_SCHEDULED)
        c1 = session_cards(approvals=[], sessions=[s1], now=T0 + 10)
        c2 = session_cards(approvals=[], sessions=[s2], now=T0 + 10)
        assert c1[0].signature() != c2[0].signature()


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 5. hooksetup Stop 安装 / 卸载
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

class TestHooksetupStop:
    """Stop hook 的装配与卸载。"""

    def test_install_writes_stop_marker(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        result = install_hook(PLUGIN_DIR, 48921, settings=settings,
                              backup_dir=tmp_path / "backups",
                              data_dir=tmp_path / "data")
        assert result["ok"] is True
        assert STOP_MARKER in result["stop_command"]
        data, _ = read_settings(settings)
        stop_hooks = data["hooks"][STOP_EVENT_NAME]
        assert STOP_MARKER in stop_hooks[0]["hooks"][0]["command"]

    def test_install_is_idempotent(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        install_hook(PLUGIN_DIR, 48921, settings=settings,
                     backup_dir=tmp_path / "backups",
                     data_dir=tmp_path / "data")
        install_hook(PLUGIN_DIR, 50000, settings=settings,
                     backup_dir=tmp_path / "backups",
                     data_dir=tmp_path / "data")
        data, _ = read_settings(settings)
        assert len(data["hooks"][STOP_EVENT_NAME]) == 1
        assert "50000" in data["hooks"][STOP_EVENT_NAME][0]["hooks"][0]["command"]

    def test_uninstall_removes_stop_and_keeps_others(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        install_hook(PLUGIN_DIR, 48921, settings=settings,
                     backup_dir=tmp_path / "backups",
                     data_dir=tmp_path / "data")
        # 加一条别人的 hook
        data, _ = read_settings(settings)
        data["hooks"][STOP_EVENT_NAME].append({
            "matcher": "", "hooks": [{"type": "command",
                                      "command": "echo 别人的"}]
        })
        from plugin.plugins.agent_deskmate.hooksetup import atomic_write_json
        atomic_write_json(settings, data)
        result = uninstall_hook(settings=settings, backup_dir=tmp_path / "backups")
        assert result["ok"] is True
        assert result["removed"] >= 2  # PermissionRequest + SessionEnd + Stop
        data, _ = read_settings(settings)
        foreign = [h for h in data.get("hooks", {}).get(STOP_EVENT_NAME, [])
                   if h.get("hooks", [{}])[0].get("command") == "echo 别人的"]
        assert len(foreign) == 1

    def test_uninstall_without_ours_is_noop(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        settings.write_text("{}", encoding="utf-8")
        result = uninstall_hook(settings=settings, backup_dir=tmp_path / "backups")
        assert result["ok"] is True
        assert result["removed"] == 0

    def test_marker_is_recognized(self) -> None:
        assert is_ours(
            f"python hook_relay.py 48921 --marker {STOP_MARKER}"
        ) is True
        assert is_ours("python something_else.py 48921") is False
        assert is_ours("") is False

    def test_stop_command_contains_all_markers(self, tmp_path: Path) -> None:
        """三个事件的 marker 都存在且互不相同。"""
        settings = tmp_path / "settings.json"
        result = install_hook(PLUGIN_DIR, 48921, settings=settings,
                              backup_dir=tmp_path / "backups",
                              data_dir=tmp_path / "data")
        assert RELAY_MARKER in result["command"]
        assert SESSION_END_MARKER in result["session_end_command"]
        assert STOP_MARKER in result["stop_command"]


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# 6. relay / gateway
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _Port:
    def __init__(self, value: int) -> None:
        self.value = int(value)
    def __int__(self) -> int:
        return self.value


class TestRelayStop:
    """_forward_stop 与 _handle_stop 的边界。"""

    def test_forward_stop_uses_stop_endpoint_and_token(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: E501
        """Stop 转发 /hook/stop 并带本机中继令牌。"""
        captured: dict = {}
        token = _relay_token()

        class FakeResp:
            status = 200
            def read(self, _max: int = 65536) -> bytes:
                return b'{"ok": true}'

        class FakeOpener:
            def open(self, req: urllib.request.Request, timeout: float = 2.0) -> FakeResp:
                captured["url"] = req.full_url
                captured["body"] = req.data
                captured["headers"] = {k.lower(): v for k, v in req.headers.items()}
                return FakeResp()

        monkeypatch.setattr(
            "plugin.plugins.agent_deskmate.hook_relay._OPENER",
            FakeOpener(),
        )
        _forward_stop("55555", b'{"session_id":"s1"}', token or "dev-token")
        assert STOP_PATH in captured.get("url", "")
        assert captured.get("headers", {}).get(HEALTH_TOKEN_HEADER.lower()) == (token or "dev-token")

    def test_forward_stop_emits_empty_on_any_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: E501
        """任何异常都输出 {}，不阻止 Claude 停下。"""
        from unittest.mock import patch

        captured_outputs: list = []

        def fake_emit(payload: dict) -> None:
            captured_outputs.append(payload)

        with patch("plugin.plugins.agent_deskmate.hook_relay._emit", side_effect=fake_emit):
            with patch("plugin.plugins.agent_deskmate.hook_relay._OPENER.open",
                       side_effect=ConnectionError("boom")):
                _forward_stop("55555", b"{}", "tok")
        assert captured_outputs == [{}]

    def test_handle_stop_rejects_bad_json(self, tmp_path: Path) -> None:
        port = _free_port()
        gateway = ApprovalGateway(ListLogger(), port=port)
        assert gateway.start()
        try:
            body = b"not json"
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{STOP_PATH}",
                data=body,
                headers={"Content-Length": str(len(body)), "Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=5)
            except urllib.error.HTTPError as exc:
                assert exc.code == 400
            else:
                pytest.fail("期望 400，实际没有抛异常")
        finally:
            gateway.stop()

    def test_handle_stop_rejects_missing_session(self) -> None:
        port = _free_port()
        gateway = ApprovalGateway(ListLogger(), port=port, stop_handler=lambda *a: None)
        assert gateway.start()
        try:
            payload = json.dumps({"hook_event_name": "Stop", "session_id": ""}).encode()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{STOP_PATH}",
                data=payload,
                headers={"Content-Length": str(len(payload)), "Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=5)
            except urllib.error.HTTPError as exc:
                assert exc.code == 400
            else:
                pytest.fail("期望 400")
        finally:
            gateway.stop()

    def test_handle_stop_calls_handler_with_snapshot(self) -> None:
        captured: list = []

        def handler(agent: str, session: str, status: str, tasks: int, crons: int) -> None:
            captured.append((agent, session, status, tasks, crons))

        port = _free_port()
        gateway = ApprovalGateway(ListLogger(), port=port, stop_handler=handler)
        assert gateway.start()
        try:
            payload = json.dumps({
                "hook_event_name": "Stop",
                "session_id": "s123",
                "background_tasks": [{"id": "t1"}],
                "session_crons": [],
            }).encode()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{STOP_PATH}",
                data=payload,
                headers={"Content-Length": str(len(payload)), "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
        finally:
            gateway.stop()
        assert captured == [("claude-code", "s123", BACKGROUND_ACTIVE, 1, 0)]

    def test_handle_stop_does_not_block_claude(self) -> None:
        """Stop 端点不占审批额度，快速返回 200。"""
        port = _free_port()
        gateway = ApprovalGateway(ListLogger(), port=port)
        assert gateway.start()
        try:
            payload = json.dumps({
                "hook_event_name": "Stop",
                "session_id": "s1",
                "background_tasks": [],
                "session_crons": [],
            }).encode()
            start = time.monotonic()
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{STOP_PATH}",
                data=payload,
                headers={"Content-Length": str(len(payload)), "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
            elapsed = time.monotonic() - start
            assert elapsed < 1.0, f"Stop 端点耗时 {elapsed:.2f}s，不应阻塞"
        finally:
            gateway.stop()

    def test_forward_stop_payload_only_status_and_count(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: E501
        """合法 payload 只把 status/count 传给 callback，不传描述/命令/最终回复。"""
        captured: dict = {}

        class FakeResp:
            status = 200
            def read(self, _max: int = 65536) -> bytes:
                return b'{"ok": true}'

        class FakeOpener:
            def open(self, req: urllib.request.Request, timeout: float = 2.0) -> FakeResp:
                captured["body"] = json.loads(req.data)
                return FakeResp()

        monkeypatch.setattr(
            "plugin.plugins.agent_deskmate.hook_relay._OPENER",
            FakeOpener(),
        )
        token = _relay_token() or "dev-token"
        payload = json.dumps({
            "session_id": "s1",
            "hook_event_name": "Stop",
            "last_assistant_message": "private final reply",
            "background_tasks": [{
                "id": "t1", "description": "private task",
                "command": "private command",
            }],
            "session_crons": [{
                "id": "c1", "prompt": "private prompt",
            }],
        }).encode()
        _forward_stop("55555", payload, token)
        assert captured["body"] == {
            "session_id": "s1",
            "hook_event_name": "Stop",
            "background_tasks": [{}],
            "session_crons": [{}],
        }

    def test_malformed_stop_marker_never_routes_to_permission(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """JSON 损坏时仍按 Stop marker 路由，不能误送审批端点。"""
        from plugin.plugins.agent_deskmate import hook_relay

        routed: list[str] = []
        monkeypatch.setattr(hook_relay, "_read_stdin", lambda: b"not json")
        monkeypatch.setattr(hook_relay, "_relay_token", lambda: "tok")
        monkeypatch.setattr(hook_relay, "_alive", lambda *_args: True)
        monkeypatch.setattr(
            hook_relay, "_forward_stop",
            lambda *_args: routed.append("stop"),
        )
        monkeypatch.setattr(
            hook_relay, "_forward",
            lambda *_args, **_kwargs: routed.append("permission"),
        )
        monkeypatch.setattr(hook_relay, "_emit", lambda _payload: None)

        assert hook_relay.main(["55555", "--marker", STOP_MARKER]) == 0
        assert routed == ["stop"]
