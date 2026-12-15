"""完成播报摘要：唯一仲裁、有界回退、隐私与门控回归。"""
from __future__ import annotations

import asyncio
import importlib
import io
import json
from concurrent.futures import Future
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from plugin.plugins.agent_deskmate import final_reply as final_reply_mod
from plugin.plugins.agent_deskmate.broadcast import Broadcaster
from plugin.plugins.agent_deskmate.events import UnifiedEvent
from plugin.plugins.agent_deskmate.final_reply import FinalReplyManager
from plugin.plugins.agent_deskmate.progress import Role, Signal
from plugin.plugins.agent_deskmate.tracker import (
    BACKGROUND_ACTIVE,
    BACKGROUND_CLEAR,
    Light,
    ProgressTracker,
    TrackerConfig,
)

T0 = 1_700_000_000.0
WD = r"D:\demo"
plugin_mod = importlib.import_module("plugin.plugins.agent_deskmate")


class _Pool:
    def __init__(self) -> None:
        self.futures: list[Future] = []

    def submit(self, _func, *_args) -> Future:
        future: Future = Future()
        self.futures.append(future)
        return future


class _Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def _log(self, message: str, *args: object) -> None:
        self.lines.append(str(message).format(*args))

    def info(self, message: str, *args: object) -> None:
        self._log(message, *args)

    def warning(self, message: str, *args: object) -> None:
        self._log(message, *args)


def _tracker() -> ProgressTracker:
    return ProgressTracker(TrackerConfig(
        extra_notify_roles=frozenset({"boundary"})))


def _action(at: float, action_id: str = "a1") -> Signal:
    return Signal(role=Role.ACTION, agent="claude-code", session="s1",
                  workspace=WD, at=at, action_id=action_id, kind="Bash")


def _boundary(at: float) -> Signal:
    return Signal(role=Role.BOUNDARY, agent="claude-code", session="s1",
                  workspace=WD, at=at, source_type="assistant")


def _event(at: float, event_id: str = "e1", *, sidechain: bool = False,
           subagent_id: str = "") -> UnifiedEvent:
    return UnifiedEvent(
        agent="claude-code", session="s1", event="turn_end", tool=None,
        ts=datetime.fromtimestamp(at, timezone.utc).isoformat(),
        event_id=event_id, source_type="assistant", sidechain=sidechain,
        subagent_id=subagent_id,
    )


def _ready(*, pure_text: bool = False):
    tracker = _tracker()
    if not pure_text:
        tracker.feed(_action(T0))
    tracker.feed(_boundary(T0 + 1))
    manager = FinalReplyManager()
    manager.stage("e1", "测试全部通过，可以继续。", T0 + 1)
    manager.activate("e1", _event(T0 + 1), tracker, 30.0, completion=True)
    return tracker, manager


def _poll(manager: FinalReplyManager, tracker: ProgressTracker, now: float,
          pool: _Pool, connection: dict | None = None) -> list:
    return manager.poll(
        now, tracker, enabled=True, quiet_seconds=30.0,
        connection=connection or {"base_url": "https://example.invalid/v1",
                                  "api_key": "x", "model": "m"},
        pool=pool,
    )


def test_summary_replaces_completion_text_and_voice_once() -> None:
    tracker, manager = _ready()
    pool = _Pool()
    assert _poll(manager, tracker, T0 + 31, pool) == []
    assert len(pool.futures) == 1
    pool.futures[0].set_result("测试全部通过。")
    assert _poll(manager, tracker, T0 + 32, pool) == []
    notices = tracker.tick(T0 + 32)
    assert len(notices) == 1
    notice = notices[0]
    assert notice.kind == "completion_summary"
    assert notice.headline == "[Claude Code] demo 测试全部通过。"
    assert notice.detail == ""
    assert notice.spoken == "测试全部通过。"
    assert notice.voice_allowed is True
    assert notice.log_content is False
    assert tracker.tick(T0 + 100) == []


def test_stop_clear_after_turn_end_does_not_invalidate_summary() -> None:
    tracker, manager = _ready()
    # Claude Code 的 Stop hook 常比转录 end_turn 晚几秒；clear 只是后台快照，
    # 不能把最终回复候选当成“后续活动”作废。
    tracker.observe_stop("claude-code", "s1", T0 + 5, BACKGROUND_CLEAR)
    pool = _Pool()
    _poll(manager, tracker, T0 + 35, pool)
    assert len(pool.futures) == 1
    pool.futures[0].set_result("Stop 之后的完成摘要。")
    _poll(manager, tracker, T0 + 36, pool)
    notices = tracker.tick(T0 + 36)
    assert len(notices) == 1
    assert notices[0].kind == "completion_summary"
    assert notices[0].headline == "[Claude Code] demo Stop 之后的完成摘要。"


@pytest.mark.parametrize("result", ["", "长" * 241])
def test_empty_or_oversized_summary_falls_back_once(result: str) -> None:
    tracker, manager = _ready()
    pool = _Pool()
    _poll(manager, tracker, T0 + 31, pool)
    pool.futures[0].set_result(result)
    _poll(manager, tracker, T0 + 32, pool)
    notices = tracker.tick(T0 + 32)
    assert len(notices) == 1
    assert notices[0].kind != "completion_summary"
    assert notices[0].headline == "[Claude Code] demo 本轮结束，但摘要生成失败"
    assert "请查看 Agent 原始回复" in notices[0].detail
    assert tracker.tick(T0 + 100) == []


def test_missing_final_reply_retries_until_quiet_deadline_then_reports_failure() -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    tracker.feed(_boundary(T0 + 1))
    assert tracker.mark_completion_summary_retry(
        "claude-code", "s1", "claude-code:e1", T0 + 4) is True
    manager = FinalReplyManager()
    manager.activate("claude-code:e1", _event(T0 + 1, event_id="claude-code:e1"), tracker, 30.0, completion=True)

    assert tracker.tick(T0 + 3) == []
    assert _poll(manager, tracker, T0 + 4, _Pool()) == []
    assert tracker.state_of("claude-code", "s1").completion_summary_status == "retrying"
    assert _poll(manager, tracker, T0 + 20, _Pool()) == []
    assert tracker.state_of("claude-code", "s1").completion_summary_status == "retrying"
    assert _poll(manager, tracker, T0 + 31, _Pool()) == []
    assert tracker.state_of("claude-code", "s1").completion_summary_status == "missed"
    notices = tracker.tick(T0 + 32)
    assert len(notices) == 1
    assert "最终回复未捕获" in notices[0].headline
    assert "停下来了，等你继续" not in notices[0].headline
    assert tracker.tick(T0 + 100) == []


def test_final_reply_arriving_late_in_quiet_window_still_uses_summary() -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    tracker.feed(_boundary(T0 + 1))
    assert tracker.mark_completion_summary_retry(
        "claude-code", "s1", "claude-code:e1", T0 + 4) is True
    manager = FinalReplyManager()
    manager.activate("claude-code:e1", _event(T0 + 1, event_id="claude-code:e1"), tracker, 30.0, completion=True)

    assert _poll(manager, tracker, T0 + 4, _Pool()) == []
    manager.stage("claude-code:e1", "安静窗后段才落盘的最终回复。", T0 + 20)
    pool = _Pool()
    assert _poll(manager, tracker, T0 + 22, pool) == []
    assert pool.futures == []
    assert _poll(manager, tracker, T0 + 31, pool) == []
    assert len(pool.futures) == 1
    pool.futures[0].set_result("最终回复的完成摘要。")
    assert _poll(manager, tracker, T0 + 32, pool) == []
    notices = tracker.tick(T0 + 32)
    assert len(notices) == 1
    assert notices[0].kind == "completion_summary"
    assert notices[0].headline == "[Claude Code] demo 最终回复的完成摘要。"


def test_tracker_waits_for_manager_retry_even_when_poll_is_delayed() -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    tracker.feed(_boundary(T0 + 1))
    assert tracker.mark_completion_summary_retry(
        "claude-code", "s1", "claude-code:e1", T0 + 4) is True
    manager = FinalReplyManager()
    manager.activate("claude-code:e1", _event(T0 + 1, event_id="claude-code:e1"), tracker, 30.0, completion=True)

    assert tracker.tick(T0 + 10) == []
    assert _poll(manager, tracker, T0 + 10, _Pool()) == []
    assert tracker.state_of("claude-code", "s1").completion_summary_status == "retrying"
    assert _poll(manager, tracker, T0 + 31, _Pool()) == []
    notices = tracker.tick(T0 + 32)
    assert len(notices) == 1
    assert "最终回复未捕获" in notices[0].headline


@pytest.mark.parametrize("sidechain,subagent_id", [(True, ""), (False, "child")])
def test_subagent_turn_end_does_not_touch_parent_completion(
        sidechain: bool, subagent_id: str) -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    tracker.feed(_boundary(T0 + 1))
    manager = FinalReplyManager()
    manager.activate(
        "claude-code:child", _event(T0 + 2, "claude-code:child",
                                    sidechain=sidechain, subagent_id=subagent_id),
        tracker, 30.0, completion=True)
    assert manager._completion_retries == {}
    assert manager._candidates == {}
    assert tracker.state_of("claude-code", "s1").completion_summary_status == ""


def test_gateway_turn_end_does_not_schedule_final_reply_retry() -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    tracker.feed(_boundary(T0 + 1))
    manager = FinalReplyManager()
    manager.activate(
        "gateway:proxy_request_logs:1", _event(T0 + 1, event_id="gateway:proxy_request_logs:1"),
        tracker, 30.0, completion=True)
    assert manager._completion_retries == {}


def test_final_reply_retry_success_uses_summary() -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    tracker.feed(_boundary(T0 + 1))
    assert tracker.mark_completion_summary_retry(
        "claude-code", "s1", "claude-code:e1", T0 + 4) is True
    manager = FinalReplyManager()
    manager.activate("claude-code:e1", _event(T0 + 1, event_id="claude-code:e1"), tracker, 30.0, completion=True)

    manager.stage("claude-code:e1", "重试后识别到最终回复。", T0 + 3)
    pool = _Pool()
    assert _poll(manager, tracker, T0 + 4, pool) == []
    assert pool.futures == []
    assert _poll(manager, tracker, T0 + 31, pool) == []
    assert len(pool.futures) == 1
    pool.futures[0].set_result("重试后的完成摘要。")
    assert _poll(manager, tracker, T0 + 32, pool) == []
    notices = tracker.tick(T0 + 32)
    assert len(notices) == 1
    assert notices[0].kind == "completion_summary"
    assert notices[0].headline == "[Claude Code] demo 重试后的完成摘要。"


def test_model_exception_falls_back_once() -> None:
    tracker, manager = _ready()
    pool = _Pool()
    _poll(manager, tracker, T0 + 31, pool)
    pool.futures[0].set_exception(RuntimeError("private body"))
    _poll(manager, tracker, T0 + 32, pool)
    notices = tracker.tick(T0 + 32)
    assert len(notices) == 1
    assert "摘要生成失败" in notices[0].headline
    assert tracker.tick(T0 + 100) == []


def test_timeout_cancels_future_and_falls_back() -> None:
    tracker, manager = _ready()
    pool = _Pool()
    _poll(manager, tracker, T0 + 31, pool)
    future = pool.futures[0]
    deadline = T0 + 31 + final_reply_mod.COMPLETION_SUMMARY_GRACE_SECONDS
    _poll(manager, tracker, deadline + 0.1, pool)
    assert future.cancelled()
    notices = tracker.tick(deadline + 0.1)
    assert len(notices) == 1
    assert notices[0].kind != "completion_summary"
    assert "摘要生成失败" in notices[0].headline


def test_missing_connection_falls_back_without_model_call() -> None:
    tracker, manager = _ready()
    pool = _Pool()
    assert manager.poll(
        T0 + 31, tracker, enabled=True, quiet_seconds=30.0,
        connection={}, pool=pool) == []
    assert pool.futures == []
    notices = tracker.tick(T0 + 31)
    assert len(notices) == 1
    assert "摘要生成失败" in notices[0].headline


def test_duplicate_activation_does_not_submit_a_second_model_call() -> None:
    tracker, manager = _ready()
    pool = _Pool()
    _poll(manager, tracker, T0 + 31, pool)
    manager.stage("e1", "重复最终回复", T0 + 32)
    manager.activate("e1", _event(T0 + 1), tracker, 30.0, completion=True)
    _poll(manager, tracker, T0 + 32, pool)
    assert len(pool.futures) == 1


def test_new_activity_rejects_late_summary() -> None:
    tracker, manager = _ready()
    pool = _Pool()
    _poll(manager, tracker, T0 + 31, pool)
    tracker.feed(_action(T0 + 32, "a2"))
    pool.futures[0].set_result("旧回合摘要")
    _poll(manager, tracker, T0 + 33, pool)
    assert tracker.tick(T0 + 33) == []


def test_pure_text_turn_never_becomes_completion_summary() -> None:
    tracker, manager = _ready(pure_text=True)
    pool = _Pool()
    _poll(manager, tracker, T0 + 31, pool)
    candidate = next(iter(manager._candidates.values()))
    assert candidate.purpose == final_reply_mod.PURPOSE_INTERPRETATION
    pool.futures[0].set_result("纯文字附加解读")
    notices = _poll(manager, tracker, T0 + 32, pool)
    assert [notice.kind for notice in notices] == ["final_reply"]
    assert tracker.tick(T0 + 32) == []


def test_pending_completion_persistence_never_contains_summary_or_raw_text() -> None:
    tracker, _manager = _ready()
    state = tracker.state_of("claude-code", "s1")
    assert state is not None
    state.completion_summary = "私密摘要"
    records = tracker.pending_completions()
    assert len(records) == 1
    assert records[0]["due_at"] == state.completion_summary_deadline
    encoded = json.dumps(records, ensure_ascii=False)
    assert "私密摘要" not in encoded
    assert "e1" not in encoded
    assert "测试全部通过" not in encoded

    restored = _tracker()
    assert restored.restore_completion(records[0]) is True
    restored_state = restored.state_of("claude-code", "s1")
    assert restored_state is not None
    assert restored_state.completion_summary == ""
    assert restored_state.completion_event_id is None
    assert restored_state.completion_summary_deadline is None


def test_completion_toggle_gates_are_independent_and_default_off(monkeypatch) -> None:
    monkeypatch.setattr(plugin_mod, "_has_model_key", lambda _config: True)
    host = SimpleNamespace(_final_reply_capture_enabled=lambda _config: True)
    assert plugin_mod.AgentDeskmatePlugin._final_reply_completion_enabled(
        host, {"progress": {}}) is False
    assert plugin_mod.AgentDeskmatePlugin._final_reply_completion_enabled(
        host, {"progress": {"final_reply_completion": True}}) is True
    assert plugin_mod.AgentDeskmatePlugin._final_reply_completion_enabled(
        host, {"progress": {"final_reply_completion": True,
                            "boundary_notify": False}}) is False
    host._final_reply_capture_enabled = lambda _config: False
    assert plugin_mod.AgentDeskmatePlugin._final_reply_completion_enabled(
        host, {"progress": {"final_reply_completion": True}}) is False


def test_private_summary_can_be_spoken_without_logging_its_body() -> None:
    logger = _Logger()
    calls: list[dict] = []

    def push(**kwargs):
        calls.append(kwargs)
        return {"submitted": True}

    host = SimpleNamespace(
        _broadcaster=Broadcaster(push, logger, source="agent_deskmate", speak=True),
        logger=logger,
        push_message=push,
        _recent_notices=[],
    )
    notice = SimpleNamespace(
        role=Role.BOUNDARY, light=Light.IDLE, headline="私密完成摘要",
        detail="", spoken="私密完成摘要", voice_allowed=True,
        log_content=False, agent="claude-code", session="s1",
        kind="completion_summary",
        lines=lambda: ["私密完成摘要"],
    )
    assert plugin_mod._deliver_notice(
        host, notice, voice_on=True, has_key=True) == "sent"
    assert [call["ai_behavior"] for call in calls] == ["respond", "blind"]
    assert "私密完成摘要" not in "\n".join(logger.lines)
    assert host._recent_notices == []


def test_private_summary_text_only_path_does_not_log_headline() -> None:
    logger = _Logger()
    calls: list[dict] = []

    def push(**kwargs):
        calls.append(kwargs)
        return {"submitted": True}

    host = SimpleNamespace(
        _broadcaster=Broadcaster(push, logger, source="agent_deskmate", speak=True),
        logger=logger,
        push_message=push,
        _recent_notices=[],
    )
    notice = SimpleNamespace(
        role=Role.BOUNDARY, light=Light.IDLE, headline="私密完成摘要",
        detail="", spoken="私密完成摘要", voice_allowed=True,
        log_content=False, agent="claude-code", session="s1",
        kind="completion_summary",
        lines=lambda: ["私密完成摘要"],
    )
    assert plugin_mod._deliver_notice(
        host, notice, voice_on=False, has_key=True) == "sent"
    assert [call["ai_behavior"] for call in calls] == ["blind"]
    assert "私密完成摘要" not in "\n".join(logger.lines)
    assert host._recent_notices == []


def test_completion_prompt_adapts_length_to_reporting_needs(monkeypatch) -> None:
    captured: list[bytes] = []

    class _Response(io.BytesIO):
        pass

    def open_http(request, **_kwargs):
        captured.append(request.data)
        return _Response(json.dumps({"choices": [{"message": {
            "content": "0.6.161 已打包，装载后开个新任务验收摘要。"}}]}).encode())

    monkeypatch.setattr(final_reply_mod, "open_http", open_http)
    connection = {"base_url": "https://example.invalid/v1", "api_key": "x",
                  "model": "m", "protocol": "openai"}
    summary = final_reply_mod.interpret_final_reply(
        "0.6.161 已打包完成并通过 Release check，安装包已归档；"
        "未提交、未推送、未安装、未发布，下一步是装载后用一个全新回合复测摘要。",
        connection, final_reply_mod.PURPOSE_COMPLETION)
    assert summary == "0.6.161 已打包，装载后开个新任务验收摘要。"
    payload = json.loads(captured[0])
    system = payload["messages"][0]["content"]
    assert "先判断用户此刻需要知道什么" in system
    assert "简单完成" in system
    assert "失败、风险或需要用户决策" in system
    assert payload["max_tokens"] == 320


def test_config_defaults_and_schema_are_off() -> None:
    from pathlib import Path

    plugin_dir = Path(__file__).resolve().parents[1]
    schema = json.loads((plugin_dir / "config.schema.json").read_text(encoding="utf-8"))
    progress = schema["properties"]["agent_deskmate"]["properties"]["progress"]["properties"]
    assert progress["final_reply_completion"]["default"] is False
    assert progress["final_reply_completion"]["type"] == "boolean"
    assert 'final_reply_completion = false' in (
        plugin_dir / "config.example.toml").read_text(encoding="utf-8")


def test_panel_state_exposes_toggle_and_missing_gate_attention() -> None:
    from plugin.plugins.agent_deskmate.panel_state import build_panel_state

    state = build_panel_state(
        running=True,
        hook={"state": "ok"},
        roots=[WD],
        api_key_set=False,
        notifications={"final_reply_mode": "info",
                       "final_reply_completion": True,
                       "boundary_notify": True},
        auto_review_enabled=False,
        authorized_scopes=[],
        explain_verbosity="normal",
        warning_emphasis="normal",
        warning_first_n=3,
        speak=False,
        sessions=[],
        approvals=[],
        now=T0,
    )
    assert state["notifications"]["final_reply_completion"] is True
    assert any(item["title"] == "完成播报摘要已开启但当前不会生效"
               for item in state["attention"])


def _notification_settings_host(*, mode: str = "info", key: bool = True,
                                signed: bool = True, boundary: bool = True):
    class _Config:
        def __init__(self) -> None:
            self.values: dict[str, object] = {}

        async def set(self, key: str, value: object, timeout: float) -> None:
            self.values[key] = value

    class _Approval:
        def authorized_scopes(self):
            return ("final_reply_cloud",) if signed else ()

    config = {"progress": {"final_reply_mode": mode, "boundary_notify": boundary}}
    if key:
        config["model"] = {"api_key": "k"}
    host = object.__new__(plugin_mod.AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = config
    host._approval = _Approval()

    async def plugin_config():
        return config

    host._plugin_config = plugin_config
    host._final_reply_manager = FinalReplyManager()
    host._sync_tracker_config = lambda _config: None
    host.logger = _Logger()
    return host


def test_notification_settings_save_completion_toggle() -> None:
    host = _notification_settings_host()
    result = asyncio.run(host.settings_set_notifications(
        plugin_mod.NotificationSettingsUpdate(final_reply_completion=True)))
    assert "已保存" in str(result)
    assert host.config.values["agent_deskmate.progress.final_reply_completion"] is True


@pytest.mark.parametrize("kwargs,expected", [
    ({"mode": "off"}, "信息优先"),
    ({"key": False}, "模型 key"),
    ({"signed": False}, "云端授权"),
    ({"boundary": False}, "完成播报"),
])
def test_completion_toggle_reports_the_first_failed_gate(kwargs, expected) -> None:
    host = _notification_settings_host(**kwargs)
    result = asyncio.run(host.settings_set_notifications(
        plugin_mod.NotificationSettingsUpdate(final_reply_completion=True)))
    assert expected in str(result)
    assert host.config.values == {}


def test_completion_toggle_can_always_be_turned_off() -> None:
    host = _notification_settings_host(mode="off", key=False, signed=False)
    result = asyncio.run(host.settings_set_notifications(
        plugin_mod.NotificationSettingsUpdate(final_reply_completion=False)))
    assert "已保存" in str(result)
    assert host.config.values["agent_deskmate.progress.final_reply_completion"] is False


def test_notification_settings_reject_non_boolean_completion_toggle() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        plugin_mod.NotificationSettingsUpdate(final_reply_completion="true")


def test_duplicate_boundary_keeps_recognized_summary_expectation() -> None:
    tracker, manager = _ready()
    tracker.feed(_boundary(T0 + 1))
    pool = _Pool()
    manager.poll(
        T0 + 31, tracker, enabled=True, quiet_seconds=30.0,
        connection={}, pool=pool,
    )
    notices = tracker.tick(T0 + 31)
    assert len(notices) == 1
    assert "摘要生成失败" in notices[0].headline
    assert "停下来了，等你继续" not in notices[0].headline


def test_late_gateway_activity_cancels_stale_completion_without_generic() -> None:
    tracker, manager = _ready()
    tracker.feed(Signal(
        role=Role.BOUNDARY, agent="claude-code", session="s1",
        workspace=WD, at=T0 + 32, source_type="proxy_request_logs",
    ))
    pool = _Pool()
    manager.poll(T0 + 32, tracker, enabled=True, quiet_seconds=30.0,
                 connection={"base_url": "https://example.invalid/v1",
                             "api_key": "x", "model": "m"},
                 pool=pool)
    assert pool.futures == []
    assert tracker.tick(T0 + 32) == []


def test_new_real_round_restores_generic_without_final_reply() -> None:
    tracker, _manager = _ready()
    tracker.feed(_action(T0 + 32, "a2"))
    tracker.feed(_boundary(T0 + 33))
    notices = tracker.tick(T0 + 64)
    assert len(notices) == 1
    assert notices[0].headline == "[Claude Code] demo 停下来了，等你继续"



def test_background_active_keeps_staged_summary_until_clear() -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    tracker.observe_stop("claude-code", "s1", T0 + 1, BACKGROUND_ACTIVE, tasks=1)
    tracker.feed(_boundary(T0 + 2))
    manager = FinalReplyManager()
    event_id = "claude-code:e1"
    event = _event(T0 + 2, event_id)
    manager.stage(event_id, "后台结束后的最终回复。", T0 + 2)
    manager.activate(event_id, event, tracker, 30.0, completion=True)

    assert event_id in manager._staged
    assert ("claude-code", "s1") in manager._completion_retries
    manager.invalidate_session("claude-code", "s1", preserve_completion=True)
    assert ("claude-code", "s1") in manager._completion_retries

    tracker.observe_stop("claude-code", "s1", T0 + 3, BACKGROUND_CLEAR)
    pool = _Pool()
    assert _poll(manager, tracker, T0 + 34, pool) == []
    assert len(pool.futures) == 1
    pool.futures[0].set_result("后台结束后的完成摘要。")
    assert _poll(manager, tracker, T0 + 35, pool) == []
    notices = tracker.tick(T0 + 35)
    assert len(notices) == 1
    assert notices[0].kind == "completion_summary"
    assert notices[0].headline == "[Claude Code] demo 后台结束后的完成摘要。"


def test_missing_sidecar_survives_background_active_until_clear() -> None:
    tracker = _tracker()
    tracker.feed(_action(T0))
    tracker.observe_stop("claude-code", "s1", T0 + 1, BACKGROUND_ACTIVE, tasks=1)
    tracker.feed(_boundary(T0 + 2))
    manager = FinalReplyManager()
    event_id = "claude-code:e1"
    manager.activate(event_id, _event(T0 + 2, event_id), tracker, 30.0,
                     completion=True)
    manager.invalidate_session("claude-code", "s1", preserve_completion=True)
    assert _poll(manager, tracker, T0 + 40, _Pool()) == []
    assert ("claude-code", "s1") in manager._completion_retries

    tracker.observe_stop("claude-code", "s1", T0 + 41, BACKGROUND_CLEAR)
    assert _poll(manager, tracker, T0 + 44, _Pool()) == []
    notices = tracker.tick(T0 + 72)
    assert len(notices) == 1
    assert "最终回复未捕获" in notices[0].headline
    assert "停下来了，等你继续" not in notices[0].headline
