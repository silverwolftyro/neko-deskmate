"""2026-12-01 播报积压回归：过期丢弃、执行时语音、成功才记 Hub。"""
from __future__ import annotations

import time
from collections import deque
from types import SimpleNamespace

import plugin.plugins.agent_deskmate as module
import pytest
from plugin.plugins.agent_deskmate import AgentDeskmatePlugin, _NoticeJob, _PushJob, delivery


class _Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, message: str, *_args: object) -> None:
        self.lines.append(message)

    def warning(self, message: str, *_args: object) -> None:
        self.lines.append(message)

    def error(self, message: str, *_args: object) -> None:
        self.lines.append(message)


def test_pending_push_jobs_expire_after_ttl() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    now = time.time()
    fresh = _PushJob(lambda: "sent", now)
    stale = _PushJob(lambda: "sent", now - module.PUSH_JOB_TTL_SECONDS - 1)
    host._pending_pushes = [stale, fresh]
    host._prune_pending_pushes(now)
    assert host._pending_pushes == [fresh]


def test_event_jobs_do_not_expire_before_delivery() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    now = time.time()
    event_job = _PushJob(
        lambda: "sent", now - module.PUSH_JOB_TTL_SECONDS - 1, event_id="e1")
    host._pending_pushes = [event_job]
    host._prune_pending_pushes(now)
    assert host._pending_pushes == [event_job]


def test_notice_is_recorded_in_hub_only_after_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(delivery, "_should_speak", lambda _notice: False)
    monkeypatch.setattr(delivery, "broadcast_notice", lambda *_a, **_k: "sent")
    broadcaster = SimpleNamespace(speak=False, resolve_ai_behavior=lambda **_k: "blind", mark_respond_sent=lambda: None)
    plugin = SimpleNamespace(_broadcaster=broadcaster, push_message=lambda **_k: None,
                             logger=_Logger(), _recent_notices=deque(maxlen=5))
    notice = SimpleNamespace(headline="跑完了", detail="", role="boundary")
    assert _NoticeJob(plugin, notice, created_at=time.time(),
                      voice_on=False, has_key=False)() == "sent"
    assert list(plugin._recent_notices) == ["跑完了"]

    monkeypatch.setattr(delivery, "broadcast_notice", lambda *_a, **_k: "dropped")
    assert _NoticeJob(plugin, notice, created_at=time.time(),
                      voice_on=False, has_key=False)() == "dropped"
    assert list(plugin._recent_notices) == ["跑完了"]


def test_notice_audio_sent_marks_cooldown_even_if_text_failed(monkeypatch) -> None:
    monkeypatch.setattr(delivery, "_should_speak", lambda _notice: True)
    monkeypatch.setattr(delivery, "_speak_notice", lambda *_a, **_k: ("sent", "dropped"))
    marked: list[int] = []
    broadcaster = SimpleNamespace(
        speak=True, resolve_ai_behavior=lambda **_k: "respond",
        mark_respond_sent=lambda: marked.append(1))
    plugin = SimpleNamespace(_broadcaster=broadcaster, push_message=lambda **_k: None,
                             logger=_Logger(), _recent_notices=deque(maxlen=5))
    notice = SimpleNamespace(headline="跑完了", detail="", role="boundary")
    assert _NoticeJob(plugin, notice, created_at=time.time(),
                      voice_on=True, has_key=True)() == "dropped"
    assert marked == [1]
    assert list(plugin._recent_notices) == []


def test_recent_notice_lines_keep_only_latest_per_session() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host._recent_notices = deque(maxlen=5)
    host._recent_notice_records = deque([
        (("claude-code", "s1"), "s1 旧完成"),
        (("claude-code", "s2"), "s2 完成"),
        (("claude-code", "s1"), "s1 最新完成"),
        (("claude-code", "s3"), "s3 完成"),
        (("claude-code", "s4"), "s4 完成"),
        (("claude-code", "s5"), "s5 完成"),
        (("claude-code", "s6"), "s6 完成"),
    ], maxlen=20)
    assert host._recent_notice_lines() == [
        "s1 最新完成", "s3 完成", "s4 完成", "s5 完成", "s6 完成"]


def test_voice_decision_is_made_at_execution_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(delivery, "_should_speak", lambda _notice: True)
    spoken: list[str] = []
    blind: list[str] = []

    def speak(*_args, **_kwargs):
        spoken.append("speak")
        return "sent", "sent"

    def blind_notice(*_args, **_kwargs):
        blind.append("blind")
        return "sent"

    monkeypatch.setattr(delivery, "_speak_notice", speak)
    monkeypatch.setattr(delivery, "broadcast_notice", blind_notice)
    behaviors = iter(["respond", "blind"])
    marked: list[int] = []
    broadcaster = SimpleNamespace(
        speak=True, resolve_ai_behavior=lambda **_k: next(behaviors),
        mark_respond_sent=lambda: marked.append(1))
    plugin = SimpleNamespace(_broadcaster=broadcaster, push_message=lambda **_k: None,
                             logger=_Logger(), _recent_notices=deque(maxlen=5))
    notice = SimpleNamespace(headline="跑完了", detail="", role="boundary")
    _NoticeJob(plugin, notice, created_at=time.time(), voice_on=True, has_key=True)()
    _NoticeJob(plugin, notice, created_at=time.time(), voice_on=True, has_key=True)()
    assert spoken == ["speak"]
    assert blind == ["blind"]
    assert marked == [1]


def test_shutdown_clears_pending_and_recent_notices() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host.logger = _Logger()
    host._approval = None
    host._advice_pool = None
    host._advisor = None
    host._pending_pushes = [_PushJob(lambda: "sent", time.time())]
    host._recent_notices = deque(["旧通知"], maxlen=5)
    class _EmptyMerger:
        def __len__(self) -> int:
            return 0

    host._merger = _EmptyMerger()
    host._review_future = None
    host._merge_window = 1.0
    host.on_shutdown()
    assert host._pending_pushes == []
    assert list(host._recent_notices) == []
