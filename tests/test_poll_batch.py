"""0.6.132 观测水位事务性与重放回归。"""
from __future__ import annotations

import queue
import time
from collections import OrderedDict, deque
from typing import Any

import plugin.plugins.agent_deskmate as module
import pytest
from plugin.plugins.agent_deskmate import AgentDeskmatePlugin, _PushJob, observation_pipeline, observation_runtime
from plugin.plugins.agent_deskmate.adapters import PollBatch
from plugin.plugins.agent_deskmate.broadcast import Broadcaster, NoticeMerger
from plugin.plugins.agent_deskmate.events import EVENT_TOOL_USE, UnifiedEvent
from plugin.plugins.agent_deskmate.final_reply import FinalReplyManager
from plugin.plugins.agent_deskmate.gated import GatedFailureLog
from plugin.plugins.agent_deskmate.rules import RuleHit
from plugin.plugins.agent_deskmate.tracker import ProgressTracker


class _Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def _log(self, message: str, *args: object) -> None:
        self.lines.append(str(message).format(*args) if args else str(message))

    info = _log
    warning = _log
    error = _log
    debug = _log


class _BatchSource:
    def __init__(self, events: list[UnifiedEvent], *, fail_commit: bool = False) -> None:
        self.events = list(events)
        self.fail_commit = fail_commit
        self.commit_count = 0

    def poll_batch(self) -> PollBatch:
        return PollBatch(list(self.events), self._commit)

    def _commit(self) -> None:
        self.commit_count += 1
        if self.fail_commit:
            raise OSError("commit failed")
        self.events = []


class _Host:
    _poll_source = AgentDeskmatePlugin._poll_source
    _poll_once = AgentDeskmatePlugin._poll_once
    _final_reply_capture_enabled = AgentDeskmatePlugin._final_reply_capture_enabled
    _job_sort_key = AgentDeskmatePlugin._job_sort_key
    _trim_pending_overflow = AgentDeskmatePlugin._trim_pending_overflow
    _feed_tracker = AgentDeskmatePlugin._feed_tracker
    _is_gate_caused = AgentDeskmatePlugin._is_gate_caused

    def __init__(self, *sources: _BatchSource) -> None:
        self.logger = _Logger()
        self.pushed: list[dict[str, Any]] = []
        self.push_message = self._push
        self._broadcaster = Broadcaster(
            self.push_message, self.logger, source="agent_deskmate",
            coalescer=None, speak=False,
        )
        self._transcript_adapter = sources[0] if sources else None
        self._gateway_adapter = sources[1] if len(sources) > 1 else None
        self._codex_adapter = None
        self._opencode_adapter = None
        self._source_error_at: dict[str, float] = {}
        self._source_state: dict[str, str] = {}
        self._tracker = ProgressTracker()
        self._tracker_cfg = None
        self._final_reply_manager = FinalReplyManager()
        self._advice_pool = None
        self._pending_pushes: list[Any] = []
        self._event_ledger: OrderedDict[str, int] = OrderedDict()
        self._event_outbox: dict[str, dict[str, Any]] = {}
        self._merger = NoticeMerger(0)
        self._merge_window = 0.0
        self._gated = GatedFailureLog()
        self._gate_released: dict[str, float] = {}
        self._approval = None
        self._stop_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._session_end_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._agent_event_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._recent_notices: deque[str] = deque(maxlen=5)
        self._recent_notice_records: deque[Any] = deque(maxlen=20)
        self._review_queue: list[Any] = []
        self._review_survivors: queue.SimpleQueue = queue.SimpleQueue()
        self._review_future = None
        self._waiting_view_on = True

    def _push(self, **kwargs: Any) -> dict[str, Any]:
        self.pushed.append(kwargs)
        return {"submitted": True}

    def _ensure_watchers(self, _config: dict[str, Any]) -> Broadcaster:
        return self._broadcaster

    def _sync_tracker_config(self, _config: dict[str, Any]) -> None:
        return None

    def _restore_pending_completions(self, _config: dict[str, Any]) -> None:
        return None

    def _record_gate_stopped(self) -> None:
        return None

    def _approval_blocked_sessions(self) -> set[tuple[str, str]]:
        return set()

    def _released_gate_sessions(self, _blocked: set[tuple[str, str]]) -> set[tuple[str, str]]:
        return set()

    def _drain_review_survivors(self) -> list[Any]:
        return []

    def _maybe_submit_review(self, _reviewer: Any) -> None:
        return None


def _event(event_id: str, session: str = "sess-1") -> UnifiedEvent:
    return UnifiedEvent(
        agent="claude-code", session=session, event=EVENT_TOOL_USE,
        tool="Bash", summary="运行命令", ts="2026-12-07T00:00:00+00:00",
        tool_use_id=event_id, event_id=event_id,
    )


def _hit() -> RuleHit:
    return RuleHit(
        rule="delete", severity="warn", summary="删除文件",
        matched="rm", agent="claude-code", session="sess-1",
        ts="2026-12-07T00:00:00+00:00", coalesce_key="delete:sess-1",
        command="rm -rf demo",
    )


def test_downstream_exception_does_not_commit_and_replay_succeeds(
        monkeypatch: pytest.MonkeyPatch) -> None:
    source = _BatchSource([_event("e1")])
    host = _Host(source)
    real_hits = module._hits_for_event

    def boom(_event: UnifiedEvent, _roots: list[Any]) -> list[Any]:
        raise RuntimeError("downstream boom")

    monkeypatch.setattr(module, "_hits_for_event", boom)
    host._poll_once({})
    assert source.commit_count == 0
    assert host._event_failures["e1"] == 1
    assert any("hits" in line and "RuntimeError" in line
               for line in host.logger.lines)
    assert "downstream boom" not in "\n".join(host.logger.lines)

    monkeypatch.setattr(module, "_hits_for_event", real_hits)
    host._poll_once({})
    assert source.commit_count == 1


def test_replay_skips_the_already_processed_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _event("e1"), _event("e2")
    source = _BatchSource([first, second])
    host = _Host(source)
    real_hits = module._hits_for_event
    calls: list[str] = []
    attempts: dict[str, int] = {}

    def sometimes(event: UnifiedEvent, roots: list[Any]) -> list[Any]:
        calls.append(event.event_id)
        attempts[event.event_id] = attempts.get(event.event_id, 0) + 1
        if event.event_id == "e2" and attempts["e2"] == 1:
            raise RuntimeError("second event boom")
        return real_hits(event, roots)

    monkeypatch.setattr(module, "_hits_for_event", sometimes)
    host._poll_once({})
    assert source.commit_count == 0
    assert host._event_ledger["e1"] == module.EVENT_STATE_DONE

    calls.clear()
    host._poll_once({})
    assert calls == ["e2"]
    assert source.commit_count == 1


def test_pending_hard_cap_defers_without_losing_the_event(
        monkeypatch: pytest.MonkeyPatch) -> None:
    source = _BatchSource([_event("e1")])
    host = _Host(source)
    host._pending_pushes = [
        _PushJob(lambda: "sent", time.time())
        for _ in range(module.MAX_PENDING_PUSHES)
    ]
    monkeypatch.setattr(module, "_hits_for_event", lambda _e, _r: [_hit()])

    host._poll_once({})
    assert source.commit_count == 0
    assert "e1" in host._event_outbox

    host._pending_pushes = []
    host._poll_once({})
    assert source.commit_count == 1
    assert "e1" not in host._event_outbox
    assert host.pushed


def test_one_source_commit_failure_does_not_block_the_other() -> None:
    first = _BatchSource([], fail_commit=True)
    second = _BatchSource([])
    host = _Host(first, second)

    host._poll_once({})

    assert first.commit_count == 1
    assert second.commit_count == 1
    assert any("水位提交失败" in line for line in host.logger.lines)


def test_overflow_trim_preserves_event_jobs() -> None:
    host = _Host()
    event_job = _PushJob(lambda: "sent", time.time(), event_id="e1")
    jobs = [event_job] + [
        _PushJob(lambda: "sent", time.time())
        for _ in range(module.MAX_PENDING_PUSHES + 10)
    ]

    kept = host._trim_pending_overflow(jobs)

    assert event_job in kept
    assert len(kept) == module.MAX_PENDING_PUSHES


def test_dedup_ledger_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "EVENT_DEDUP_MAX", 2)
    host = _Host()
    observation_runtime.remember_event(host, "a", module.EVENT_STATE_DONE, max_items=module.EVENT_DEDUP_MAX)
    observation_runtime.remember_event(host, "b", module.EVENT_STATE_DONE, max_items=module.EVENT_DEDUP_MAX)
    observation_runtime.remember_event(host, "c", module.EVENT_STATE_DONE, max_items=module.EVENT_DEDUP_MAX)
    assert list(host._event_ledger) == ["b", "c"]


def test_merger_exception_replays_without_refeeding_tracker(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.plugins.agent_deskmate.tracker import Light, Notice, Role

    source = _BatchSource([_event("e1")])
    host = _Host(source)
    fed: list[str] = []
    notice = Notice(
        role=Role.BOUNDARY, light=Light.IDLE, agent="claude-code",
        session="sess-1", who="demo", headline="跑完了", detail="", at=0.0,
        fingerprint="done:sess-1",
    )

    def feed(event: UnifiedEvent) -> list[Any]:
        fed.append(event.event_id)
        return [notice]

    monkeypatch.setattr(host, "_feed_tracker", feed)
    real_offer = host._merger.offer
    calls = 0

    def flaky_offer(notices, now):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("merger boom")
        return real_offer(notices, now)

    monkeypatch.setattr(host._merger, "offer", flaky_offer)
    host._poll_once({})
    assert source.commit_count == 0
    assert fed == ["e1"]
    assert host._event_ledger["e1"] == module.EVENT_STATE_FED
    assert host._event_outbox["e1"]["notices"] == [notice]

    host._poll_once({})
    assert fed == ["e1"]
    assert source.commit_count == 1
    assert host._event_ledger["e1"] == module.EVENT_STATE_DONE
    assert "e1" not in host._event_outbox


def test_third_failure_quarantines_only_the_poison_event(
        monkeypatch: pytest.MonkeyPatch) -> None:
    source = _BatchSource([_event("e1"), _event("e2")])
    host = _Host(source)
    real_hits = module._hits_for_event
    calls: list[str] = []

    def poison(event: UnifiedEvent, roots: list[Any]) -> list[Any]:
        calls.append(event.event_id)
        if event.event_id == "e1":
            raise RuntimeError("secret command body")
        return real_hits(event, roots)

    ticks: list[float] = []
    real_tick = host._tracker.tick

    def tick(now, blocked):
        ticks.append(now)
        return real_tick(now, blocked)

    monkeypatch.setattr(module, "_hits_for_event", poison)
    monkeypatch.setattr(host._tracker, "tick", tick)
    for _ in range(3):
        host._poll_once({})

    assert calls == ["e1", "e1", "e1", "e2"]
    # Tick still runs while the poison event is retried; its unresolved session
    # remains blocked by the order buffer, so partial state is not timed out.
    assert len(ticks) == 3
    assert source.commit_count == 1
    assert host._event_ledger["e1"] == module.EVENT_STATE_DONE
    assert "e1" not in host._event_outbox
    assert host._event_ledger["e2"] == module.EVENT_STATE_DONE
    assert "secret command body" not in "\n".join(host.logger.lines)


@pytest.mark.parametrize("stage", ["feed", "merge", "flush"])
def test_each_event_stage_is_isolated_and_does_not_refeed(
        monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    source = _BatchSource([_event("e1")])
    host = _Host(source)
    fed: list[str] = []
    real_feed = host._feed_tracker

    def feed(event):
        fed.append(event.event_id)
        return real_feed(event)

    monkeypatch.setattr(host, "_feed_tracker", feed)
    if stage == "feed":
        def fail(event):
            fed.append(event.event_id)
            raise RuntimeError("private event body")
        monkeypatch.setattr(host, "_feed_tracker", fail)
    elif stage == "merge":
        calls = 0

        def feed_with_notice(event):
            fed.append(event.event_id)
            return [object()]

        def fail(notices, now):
            nonlocal calls
            calls += 1
            if notices:
                raise RuntimeError("private event body")
            return notices
        monkeypatch.setattr(host, "_feed_tracker", feed_with_notice)
        monkeypatch.setattr(host._merger, "offer", fail)
        monkeypatch.setattr(host._tracker, "tick", lambda *_args: [])
    else:
        def fail(*_args, **_kwargs):
            raise RuntimeError("private event body")
        monkeypatch.setattr(observation_pipeline, "flush_event_outbox", fail)

    host._poll_once({})
    host._poll_once({})
    assert source.commit_count == 0
    expected = ["e1", "e1"] if stage == "feed" else ["e1"]
    assert fed == expected
    assert "private event body" not in "\n".join(host.logger.lines)
