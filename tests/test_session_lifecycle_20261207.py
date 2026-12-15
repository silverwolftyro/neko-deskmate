"""Claude 会话状态、完成播报与告警降噪回归。"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from plugin.plugins.agent_deskmate.events import UnifiedEvent
from plugin.plugins.agent_deskmate.hooksetup import (
    EVENT_NAME,
    RELAY_MARKER,
    SESSION_END_EVENT_NAME,
    SESSION_END_MARKER,
    STOP_EVENT_NAME,
    STOP_MARKER,
    install_hook,
    read_settings,
    uninstall_hook,
)
from plugin.plugins.agent_deskmate.progress import Role, Signal, signal_from_event
from plugin.plugins.agent_deskmate.tracker import (
    Light,
    ProgressTracker,
    TrackerConfig,
    classify_session_end_reason,
)
from plugin.plugins.agent_deskmate.waiting_view import (
    WaitingState,
    build_waiting_actions,
    build_waiting_html,
    session_cards,
)

T0 = 1_700_000_000.0
WD = r"D:\demo"


def _action(at: float, *, action_id: str = "tu_1", kind: str = "Bash",
            subagent: str = "") -> Signal:
    return Signal(role=Role.ACTION, agent="claude-code", session="s1",
                  workspace=WD, at=at, action_id=action_id, kind=kind,
                  subagent_id=subagent)


def _outcome(at: float, *, action_id: str | None = "tu_1", ok: bool = False,
             kind: str = "Bash", subagent: str = "", source: str = "assistant") -> Signal:
    return Signal(role=Role.OUTCOME, agent="claude-code", session="s1",
                  workspace=WD, at=at, action_id=action_id, ok=ok, kind=kind,
                  subagent_id=subagent, source_type=source)


def _boundary(at: float, *, source: str = "assistant") -> Signal:
    return Signal(role=Role.BOUNDARY, agent="claude-code", session="s1",
                  workspace=WD, at=at, source_type=source)


def _tracker() -> ProgressTracker:
    return ProgressTracker(TrackerConfig(
        extra_notify_roles=frozenset({"boundary"})))


def test_end_turn_waits_for_input_then_completes_after_30_seconds() -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    tracker.feed(_boundary(T0 + 1))
    assert tracker.counts()["waiting"] == 1
    assert tracker.tick(T0 + 30) == []
    notices = tracker.tick(T0 + 31)
    assert [notice.role for notice in notices] == ["boundary"]
    assert tracker.counts()["idle"] == 1
    assert tracker.tick(T0 + 100) == []


def test_real_end_turn_event_sequence_keeps_the_30_second_confirmation() -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    boundary = UnifiedEvent(
        agent="claude-code", session="s1", event="turn_end", tool=None,
        ts="2023-11-14T22:13:21Z", source_type="assistant")
    waiting = UnifiedEvent(
        agent="claude-code", session="s1", event="waiting_input", tool=None,
        ts="2023-11-14T22:13:21Z", source_type="assistant")
    for event in (boundary, waiting):
        signal = signal_from_event(event)
        assert signal is not None
        tracker.feed(signal)
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.completion_due_at is not None
    assert tracker.tick(T0 + 30) == []
    notices = tracker.tick(T0 + 31)
    assert [notice.role for notice in notices] == ["boundary"]
    assert tracker.counts()["idle"] == 1


def test_new_activity_cancels_the_pending_completion() -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    tracker.feed(_boundary(T0 + 1))
    tracker.feed(_action(T0 + 10, action_id="tu_2"))
    assert tracker.counts()["running"] == 1
    assert tracker.tick(T0 + 100) == []


def test_gateway_success_boundary_does_not_mean_waiting_for_input() -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    tracker.feed(_boundary(T0 + 1, source="proxy_request_logs"))
    assert tracker.counts()["running"] == 1
    assert tracker.tick(T0 + 31) == []


def test_session_end_before_first_event_leaves_a_tombstone() -> None:
    tracker = ProgressTracker()
    assert tracker.stop("claude-code", "s1", T0) is True
    assert tracker.feed(_action(T0 + 1)) == []
    assert tracker.counts()["stopped"] == 1


def test_gateway_success_clears_pending_model_failure() -> None:
    tracker = ProgressTracker()
    tracker.feed(_outcome(T0, action_id=None, kind="模型请求", ok=False,
                          source="system"))
    tracker.feed(_boundary(T0 + 1, source="proxy_request_logs"))
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.pending_failures == {}
    assert state.last_model_failure is None
    assert tracker.tick(T0 + 121) == []


def test_session_end_clears_unclosed_work_and_ignores_late_events() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(T0))
    assert tracker.stop("claude-code", "s1", T0 + 10) is True
    assert tracker.counts()["stopped"] == 1
    assert tracker.tick(T0 + 1000) == []
    assert tracker.feed(_outcome(T0 + 11)) == []
    assert tracker.counts()["stopped"] == 1


def test_plan_review_waiting_clears_when_the_tool_returns() -> None:
    tracker = ProgressTracker()
    waiting = Signal(role=Role.WAITING, agent="claude-code", session="s1",
                     workspace=WD, at=T0, kind="ExitPlanMode",
                     waiting_kind="plan_review", waiting_action_id="plan_1")
    assert tracker.feed(waiting) == []  # 计划审核只走卡片 / HUD，不播报
    assert tracker.counts()["waiting"] == 1
    tracker.feed(_outcome(T0 + 1, action_id="plan_1", ok=True, kind=""))
    assert tracker.counts()["waiting"] == 0
    assert tracker.counts()["running"] == 1


def test_interaction_tool_use_maps_to_waiting_signal() -> None:
    event = UnifiedEvent(agent="claude-code", session="s1", event="waiting",
                         tool="ExitPlanMode", tool_use_id="plan_1",
                         ts="2026-11-23T13:05:20Z", source_type="assistant")
    signal = signal_from_event(event)
    assert signal is not None
    assert signal.role is Role.WAITING
    assert signal.waiting_kind == "plan_review"
    assert signal.waiting_action_id == "plan_1"


def test_unknown_kind_never_escalates_to_retry_loop() -> None:
    tracker = ProgressTracker()
    notices = []
    for step in range(3):
        notices.extend(tracker.feed(_outcome(T0 + step, action_id=None, kind="")))
    assert notices == []
    confirmed = tracker.tick(T0 + 121)
    assert len(confirmed) == 1
    assert confirmed[0].fingerprint.startswith("fail|")


def test_progress_after_a_command_failure_prevents_false_session_alarm() -> None:
    tracker = ProgressTracker()
    tracker.feed(_action(T0, kind="PowerShell"))
    tracker.feed(_outcome(T0 + 1, ok=False, kind="PowerShell"))
    assert tracker.counts()["running"] == 1
    tracker.feed(_action(T0 + 2, action_id="tu_2", kind="Bash"))
    assert tracker.counts()["running"] == 1
    assert tracker.tick(T0 + 121) == []


def test_same_model_failure_from_transcript_and_gateway_counts_once() -> None:
    tracker = ProgressTracker()
    tracker.feed(_outcome(T0, action_id=None, kind="模型请求", source="system"))
    tracker.feed(_outcome(T0 + 1, action_id=None, kind="模型请求",
                          source="proxy_request_logs"))
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.pending_failures[("模型请求", "")][1] == 1
    assert len(tracker.tick(T0 + 121)) == 1


def test_failure_voice_cooldown_is_per_session_not_per_incident() -> None:
    tracker = ProgressTracker(TrackerConfig(failure_profile="heavy"))
    first = []
    for step in range(3):
        first.extend(tracker.feed(_outcome(T0 + step, action_id=f"a{step}")))
    assert len(first) == 1 and first[0].voice_allowed is True
    tracker.feed(_outcome(T0 + 4, action_id="ok", ok=True))
    second = []
    for step in range(3):
        second.extend(tracker.feed(_outcome(T0 + 5 + step, action_id=f"b{step}")))
    assert len(second) == 1
    assert second[0].voice_allowed is False


def test_retry_escalation_keeps_its_only_voice_through_confirmation() -> None:
    tracker = ProgressTracker(TrackerConfig(failure_profile="heavy"))
    notices = []
    for step in range(3):
        notices.extend(tracker.feed(_outcome(T0 + step, action_id=f"a{step}")))
    assert len(notices) == 1
    assert notices[0].fingerprint.startswith("retry|")
    assert notices[0].voice_allowed is True

    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    spoken_at = state.failure_voice_at[("Bash", "")]
    assert tracker.tick(T0 + 121) == []
    assert state.failure_voice_at[("Bash", "")] == spoken_at


def test_confirmed_failure_keeps_later_retry_escalation_text_only() -> None:
    tracker = ProgressTracker(TrackerConfig(failure_profile="heavy"))
    tracker.feed(_outcome(T0, action_id="a0"))
    confirmed = tracker.tick(T0 + 121)
    assert len(confirmed) == 1
    assert confirmed[0].voice_allowed is True

    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    spoken_at = state.last_failure_voice_at
    tracker.feed(_outcome(T0 + 242, action_id="a1"))
    escalated = tracker.feed(_outcome(T0 + 243, action_id="a2"))
    assert len(escalated) == 1
    assert escalated[0].fingerprint.startswith("retry|")
    assert escalated[0].voice_allowed is False
    assert state.last_failure_voice_at == spoken_at


def test_success_opens_a_new_voice_incident_after_cooldown() -> None:
    tracker = ProgressTracker()
    tracker.feed(_outcome(T0, action_id="a0"))
    first = tracker.tick(T0 + 121)
    assert len(first) == 1
    assert first[0].voice_allowed is True

    tracker.feed(_outcome(T0 + 122, action_id="ok", ok=True))
    tracker.feed(_outcome(T0 + 300, action_id="a1"))
    second = tracker.tick(T0 + 421)
    assert len(second) == 1
    assert second[0].voice_allowed is True


def test_plan_waiting_card_renders_resume_without_approval_buttons() -> None:
    now = time.time()
    state = SimpleNamespace(
        agent="claude-code", session="s1", workspace=WD, light="waiting",
        waiting_kind="plan_review", last_event_at=now, rounds=1,
        round_kinds={}, open_actions={},
    )
    cards = session_cards(approvals=[], sessions=[state], now=now)
    assert cards[0].status == "waiting"
    html = build_waiting_html(WaitingState(cards=cards, notices=()))
    assert "等你回话" in html
    assert "等待计划审阅" in html
    assert "claude --resume s1" in html
    actions = build_waiting_actions(WaitingState(cards=cards, notices=()))
    assert actions and all(spec["entry"] in {"hub_toggle_card", "hub_dismiss_card"}
                           for spec in actions.values())


def test_session_end_hook_install_and_uninstall_are_paired(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    plugin_dir = Path(__file__).resolve().parents[1]
    installed = install_hook(plugin_dir, 48921, settings=settings,
                             backup_dir=tmp_path / "backups",
                             data_dir=tmp_path / "data")
    assert installed["ok"] is True
    data, error = read_settings(settings)
    assert error == ""
    assert RELAY_MARKER in data["hooks"][EVENT_NAME][0]["hooks"][0]["command"]
    assert SESSION_END_MARKER in data["hooks"][SESSION_END_EVENT_NAME][0]["hooks"][0]["command"]
    assert STOP_MARKER in data["hooks"][STOP_EVENT_NAME][0]["hooks"][0]["command"]
    removed = uninstall_hook(settings=settings, backup_dir=tmp_path / "backups")
    assert removed["ok"] is True
    assert removed["removed"] == 8
    data, error = read_settings(settings)
    assert error == ""
    assert "hooks" not in data


def test_pure_text_waiting_expires_from_view_without_completion_notice() -> None:
    tracker = _tracker()
    tracker.feed(_boundary(T0))
    waiting = UnifiedEvent(
        agent="claude-code", session="s1", event="waiting_input", tool=None,
        ts="2023-11-14T22:13:21Z", source_type="assistant")
    signal = signal_from_event(waiting)
    assert signal is not None
    tracker.feed(signal)
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.last_round is None

    assert session_cards(approvals=[], sessions=[state], now=state.last_event_at + 299)
    assert tracker.tick(state.last_event_at + 299) == []
    assert session_cards(approvals=[], sessions=[state], now=state.last_event_at + 301) == ()
    assert tracker.tick(state.last_event_at + 301) == []
    assert state.light.value == "waiting"


# ── §I. SessionEnd 关闭原因映射与 stop 幂等 ─────────────────────────────


class _Reasons:
    """参数字典：避免在 parametrize 行里写魔法值。"""

    user_exit_inputs = ["prompt_input_exit", "logout",
                        "PROMPT_INPUT_EXIT", "  logout  "]
    session_clear_inputs = ["clear"]
    unknown_inputs = [None, "", "other", "unknown", "prompt_input", "log out",
                      "x" * 300]


@pytest.mark.parametrize("reason", _Reasons.user_exit_inputs)
def test_prompt_input_exit_and_logout_map_to_user_exit(reason: object) -> None:
    assert classify_session_end_reason(reason) == "user_exit"


@pytest.mark.parametrize("reason", _Reasons.session_clear_inputs)
def test_clear_maps_to_session_clear(reason: object) -> None:
    assert classify_session_end_reason(reason) == "session_clear"


@pytest.mark.parametrize("reason", _Reasons.unknown_inputs)
def test_missing_blank_unknown_and_oversized_map_to_unknown(reason: object) -> None:
    assert classify_session_end_reason(reason) == "unknown"


def test_first_stop_records_stopped_at_and_cause() -> None:
    tracker = ProgressTracker()
    assert tracker.stop("claude-code", "s1", T0, reason="logout") is True
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.stopped_at == T0
    assert state.close_cause == "user_exit"
    assert state.light is Light.STOPPED


def test_repeated_stop_keeps_earliest_stopped_at() -> None:
    tracker = ProgressTracker()
    tracker.stop("claude-code", "s1", T0, reason="logout")
    assert tracker.stop("claude-code", "s1", T0 + 999, reason="logout") is False
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.stopped_at == T0
    assert state.close_cause == "user_exit"


def test_unknown_reason_does_not_downgrade_known_cause() -> None:
    tracker = ProgressTracker()
    tracker.stop("claude-code", "s1", T0, reason="logout")
    assert tracker.stop("claude-code", "s1", T0 + 1, reason="other") is False
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.close_cause == "user_exit"


def test_known_reason_can_upgrade_unknown_cause() -> None:
    tracker = ProgressTracker()
    tracker.stop("claude-code", "s1", T0, reason="other")
    assert tracker.stop("claude-code", "s1", T0 + 1, reason="logout") is False
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.stopped_at == T0
    assert state.close_cause == "user_exit"


def test_tombstone_then_late_events_are_ignored() -> None:
    """SessionEnd 先到 → 墓碑已立 → 后续事件不重开会话。"""
    tracker = ProgressTracker()
    assert tracker.stop("claude-code", "s1", T0, reason="logout") is True
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.stopped_at == T0
    assert state.close_cause == "user_exit"
    # 迟到事件
    assert tracker.feed(_action(T0 + 1)) == []
    assert tracker.counts()["stopped"] == 1
    assert tracker.state_of("claude-code", "s1").light is Light.STOPPED


def test_tombstone_without_prior_activity_sets_stopped_at() -> None:
    """SessionEnd 在任何事件之前到达：立墓碑，close_cause 仍正确记录。"""
    tracker = ProgressTracker()
    assert tracker.stop("claude-code", "s1", T0, reason="clear") is True
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    assert state.stopped_at == T0
    assert state.close_cause == "session_clear"
    assert tracker.feed(_action(T0 + 1)) == []
    assert tracker.counts()["stopped"] == 1
