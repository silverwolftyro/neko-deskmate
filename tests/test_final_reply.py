"""Final-reply interpretation: memory-only sidecar, async and privacy gates."""
from __future__ import annotations

import io
import json
from concurrent.futures import Future
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from plugin.plugins.agent_deskmate import final_reply as mod
from plugin.plugins.agent_deskmate.broadcast import broadcast_notice
from plugin.plugins.agent_deskmate.events import UnifiedEvent
from plugin.plugins.agent_deskmate.final_reply import (
    FinalReplyManager,
    interpret_final_reply,
    redact_final_reply,
)
from plugin.plugins.agent_deskmate.progress import Light, Role
from plugin.plugins.agent_deskmate.tracker import BACKGROUND_ACTIVE, Notice


class _Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def _log(self, message: str, *args: object) -> None:
        self.lines.append(str(message).format(*args))

    def info(self, message: str, *args: object) -> None:
        self._log(message, *args)

    def warning(self, message: str, *args: object) -> None:
        self._log(message, *args)


class _Pool:
    """Collect futures without executing work on the poll thread."""

    def __init__(self) -> None:
        self.futures: list[Future] = []

    def submit(self, _func, *_args) -> Future:
        future: Future = Future()
        self.futures.append(future)
        return future


def _tracker(**overrides):
    state = dict(agent="claude-code", session="s", stopped_at=None,
                 light=Light.IDLE, waiting_kind="", background_status="",
                 last_event_at=1000.0, last_activity_at=1000.0)
    state.update(overrides)
    return SimpleNamespace(state_of=lambda *_args: SimpleNamespace(**state))


def _event(at: int = 1000, event_id: str = "e1") -> UnifiedEvent:
    return UnifiedEvent(
        agent="claude-code", session="s", event="turn_end",
        ts=datetime.fromtimestamp(at, timezone.utc).isoformat(),
        event_id=event_id,
    )


def _activate(manager: FinalReplyManager, tracker=None, event_id: str = "e1") -> None:
    tracker = tracker or _tracker()
    manager.stage(event_id, "任务完成，测试全部通过。", 1000.0)
    manager.activate(event_id, _event(event_id=event_id), tracker, 30.0)


def test_modes_validate_and_redact_sensitive_paths() -> None:
    assert mod.final_reply_mode(None) == "off"
    assert mod.final_reply_mode(" INFO ") == "info"
    assert mod.final_reply_mode("unknown") == "off"
    redacted = redact_final_reply(
        "联系 me@example.com，文件 D:/secret/project/a.py，"
        "密钥 sk-fixture1")
    assert "me@example.com" not in redacted
    assert "D:/secret" not in redacted
    assert "sk-fixture1" not in redacted


def test_disabled_mode_clears_text_without_submitting() -> None:
    manager = FinalReplyManager()
    _activate(manager)
    pool = _Pool()
    assert manager.poll(1031.0, _tracker(), enabled=False, quiet_seconds=30,
                        connection={}, pool=pool) == []
    assert pool.futures == []
    assert manager._staged == manager._candidates == {}


@pytest.mark.parametrize("overrides", [
    {"stopped_at": 1001.0},
    {"light": Light.ERROR},
    {"waiting_kind": "approval"},
    {"background_status": BACKGROUND_ACTIVE},
    {"last_event_at": 1002.0},
])
def test_unsafe_state_never_submits(overrides) -> None:
    manager = FinalReplyManager()
    _activate(manager, _tracker(**overrides))
    pool = _Pool()
    manager.poll(1031.0, _tracker(**overrides), enabled=True, quiet_seconds=30,
                 connection={"api_key": "x"}, pool=pool)
    assert pool.futures == []


def test_future_result_is_collected_later_and_not_spoken() -> None:
    manager = FinalReplyManager()
    _activate(manager)
    pool = _Pool()
    connection = {"api_key": "x"}
    assert manager.poll(1031.0, _tracker(), enabled=True, quiet_seconds=30,
                        connection=connection, pool=pool) == []
    assert len(pool.futures) == 1
    manager.poll(1032.0, _tracker(), enabled=True, quiet_seconds=30,
                 connection=connection, pool=pool)
    assert len(pool.futures) == 1
    pool.futures[0].set_result("这是附加解读。")
    notices = manager.poll(1033.0, _tracker(), enabled=True, quiet_seconds=30,
                           connection=connection, pool=pool)
    assert len(notices) == 1
    assert notices[0].detail == "这是附加解读。"
    assert notices[0].voice_allowed is False
    assert notices[0].log_content is False
    assert notices[0].kind == "final_reply"


def test_new_turn_invalidates_old_future_and_cools_down() -> None:
    manager = FinalReplyManager()
    tracker = _tracker()
    _activate(manager, tracker)
    pool = _Pool()
    manager.poll(1031.0, tracker, enabled=True, quiet_seconds=30,
                 connection={}, pool=pool)
    _activate(manager, tracker, "e2")
    pool.futures[0].set_result("旧回合解读")
    assert manager.poll(1033.0, tracker, enabled=True, quiet_seconds=30,
                        connection={}, pool=pool) == []
    manager.poll(1061.0, tracker, enabled=True, quiet_seconds=30,
                 connection={}, pool=pool)
    pool.futures[-1].set_result("新回合解读")
    notices = manager.poll(1062.0, tracker, enabled=True, quiet_seconds=30,
                           connection={}, pool=pool)
    assert [notice.detail for notice in notices] == ["新回合解读"]
    _activate(manager, tracker, "e3")
    submitted = len(pool.futures)
    manager.poll(1082.0, tracker, enabled=True, quiet_seconds=30,
                 connection={}, pool=pool)
    assert len(pool.futures) == submitted
    assert manager.poll(1083.0, tracker, enabled=True, quiet_seconds=30,
                        connection={}, pool=pool) == []


def test_failed_future_is_silent_and_session_end_invalidates() -> None:
    manager = FinalReplyManager()
    tracker = _tracker()
    _activate(manager, tracker)
    pool = _Pool()
    manager.poll(1031.0, tracker, enabled=True, quiet_seconds=30,
                 connection={}, pool=pool)
    pool.futures[0].set_exception(RuntimeError("secret body"))
    assert manager.poll(1032.0, tracker, enabled=True, quiet_seconds=30,
                        connection={}, pool=pool) == []
    _activate(manager, tracker, "e2")
    manager.invalidate_session("claude-code", "s")
    manager.poll(1062.0, tracker, enabled=True, quiet_seconds=30,
                 connection={}, pool=pool)
    assert len(pool.futures) == 1


def test_model_call_redacts_request_and_rejects_bad_output(monkeypatch) -> None:
    captured: list[bytes] = []

    class _Response(io.BytesIO):
        pass

    def open_http(request, **_kwargs):
        captured.append(request.data)
        return _Response(json.dumps({"choices": [{"message": {
            "content": "解读完成。"}}]}).encode())

    monkeypatch.setattr(mod, "open_http", open_http)
    connection = {"base_url": "https://example.invalid/v1", "api_key": "x",
                  "model": "m", "protocol": "openai"}
    assert interpret_final_reply("见 me@example.com 和 D:/private/a.py", connection) == "解读完成。"
    payload = captured[0].decode()
    assert "me@example.com" not in payload
    assert "D:/private" not in payload
    assert interpret_final_reply("", connection) == ""
    assert interpret_final_reply("secret", {}) == ""
    assert len(captured) == 1


def test_private_notice_body_never_enters_logs() -> None:
    logger = _Logger()
    pushed: list[str] = []
    notice = Notice(role=Role.BOUNDARY, light=Light.IDLE, agent="claude-code",
                    session="s", who="claude-code", headline="解读标题",
                    detail="私密摘要正文", at=1.0, fingerprint="fp",
                    voice_allowed=False, log_content=False)
    outcome = broadcast_notice(lambda **kw: pushed.append(kw["parts"][0]["text"])
                               or {"submitted": True}, notice, source="agent_deskmate",
                               logger=logger, log_content=notice.log_content)
    assert outcome == "sent"
    assert "私密摘要正文" in pushed[0]
    assert "私密摘要正文" not in "\n".join(logger.lines)
    assert "<" in "\n".join(logger.lines)


@pytest.mark.parametrize("failure", [
    mod.urllib.error.HTTPError("https://x", 401, "unauthorized", {}, None),
    mod.urllib.error.URLError("offline"),
    TimeoutError(),
])
def test_model_transport_failures_return_empty(monkeypatch, failure) -> None:
    def fail(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(mod, "open_http", fail)
    assert interpret_final_reply(
        "最终回复", {"base_url": "https://x", "api_key": "k", "model": "m"}) == ""


def test_model_invalid_json_and_oversized_output_return_empty(monkeypatch) -> None:
    responses = iter([b"not json", json.dumps({"choices": [{"message": {
        "content": "长" * (mod.MAX_SUMMARY_CHARS + 1)}}]}).encode()])

    class _Response(io.BytesIO):
        pass

    monkeypatch.setattr(mod, "open_http",
                        lambda *_args, **_kwargs: _Response(next(responses)))
    connection = {"base_url": "https://x", "api_key": "k", "model": "m"}
    assert interpret_final_reply("最终回复", connection) == ""
    assert interpret_final_reply("最终回复", connection) == ""


def test_staged_sidecar_is_bounded_and_expires() -> None:
    manager = FinalReplyManager()
    for index in range(mod.MAX_STAGED + 1):
        manager.stage(str(index), "正文", 1000.0)
    assert len(manager._staged) == mod.MAX_STAGED
    assert "0" not in manager._staged
    manager.stage("expired", "正文", 1.0)
    manager.poll(1000.0, _tracker(), enabled=True, quiet_seconds=30,
                 connection={}, pool=_Pool())
    assert "expired" not in manager._staged


def test_private_notice_is_blind_and_recent_history_keeps_only_headline() -> None:
    from plugin.plugins.agent_deskmate import _deliver_notice
    from plugin.plugins.agent_deskmate.broadcast import Broadcaster

    calls: list[dict] = []
    host = SimpleNamespace(
        _broadcaster=Broadcaster(lambda **kw: calls.append(kw) or {"submitted": True},
                                 _Logger(), source="agent_deskmate", speak=True),
        logger=_Logger(), push_message=lambda **kw: calls.append(kw)
        or {"submitted": True}, _recent_notices=[])
    notice = Notice(role=Role.BOUNDARY, light=Light.IDLE, agent="claude-code",
                    session="s", who="claude-code", headline="解读标题",
                    detail="私密摘要正文", at=1.0, fingerprint="fp",
                    voice_allowed=False, log_content=False)
    assert _deliver_notice(host, notice, voice_on=True, has_key=True) == "sent"
    assert calls[0]["ai_behavior"] == "blind"
    assert host._recent_notices == ["[Claude Code] 解读标题"]


def test_missing_session_state_discards_finished_interpretation() -> None:
    manager = FinalReplyManager()
    tracker = _tracker()
    _activate(manager, tracker)
    pool = _Pool()
    manager.poll(1031.0, tracker, enabled=True, quiet_seconds=30,
                 connection={}, pool=pool)
    pool.futures[0].set_result("会话已清理的旧解读")
    missing = SimpleNamespace(state_of=lambda *_args: None)
    assert manager.poll(1032.0, missing, enabled=True, quiet_seconds=30,
                        connection={}, pool=pool) == []


@pytest.mark.parametrize("path", [
    r"D:\Program Files\N.E.K.O\config.json",
    r"C:\Users\Alice Smith\project\secret.txt",
    r"\\server\shared folder\private\key.txt",
])
def test_windows_paths_with_spaces_are_fully_redacted(path) -> None:
    redacted = redact_final_reply(f"结果位于 {path}")
    assert path not in redacted
    assert "Program Files" not in redacted
    assert "Alice Smith" not in redacted
    assert "shared folder" not in redacted
