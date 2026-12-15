"""Event order buffer tests (2026-12-09)."""
from __future__ import annotations

import json
import queue
import socket
import time
import urllib.request
from collections import OrderedDict, deque
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import plugin.plugins.agent_deskmate as module
import pytest
from plugin.plugins.agent_deskmate import AgentDeskmatePlugin, observation_pipeline, observation_runtime
from plugin.plugins.agent_deskmate.adapters import PollBatch
from plugin.plugins.agent_deskmate.approval import ApprovalGateway
from plugin.plugins.agent_deskmate.approval_http import (
    INPUT_PRE_PATH,
    SESSION_END_PATH,
    STOP_PATH,
)
from plugin.plugins.agent_deskmate.broadcast import Broadcaster, NoticeMerger
from plugin.plugins.agent_deskmate.events import (
    EVENT_TOOL_USE,
    EVENT_TURN_END,
    UnifiedEvent,
)
from plugin.plugins.agent_deskmate.final_reply import FinalReplyManager
from plugin.plugins.agent_deskmate.gated import GatedFailureLog
from plugin.plugins.agent_deskmate.progress import Role, Signal
from plugin.plugins.agent_deskmate.tracker import (
    BACKGROUND_ACTIVE,
    ProgressTracker,
    TrackerConfig,
)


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
    _ensure_watchers = AgentDeskmatePlugin._ensure_watchers
    _detail_card_for_hit = AgentDeskmatePlugin._detail_card_for_hit
    _poll_source = AgentDeskmatePlugin._poll_source
    _poll_once = AgentDeskmatePlugin._poll_once
    _final_reply_capture_enabled = AgentDeskmatePlugin._final_reply_capture_enabled
    _job_sort_key = AgentDeskmatePlugin._job_sort_key
    _trim_pending_overflow = AgentDeskmatePlugin._trim_pending_overflow
    _feed_tracker = AgentDeskmatePlugin._feed_tracker
    _is_gate_caused = AgentDeskmatePlugin._is_gate_caused
    _on_agent_observation_event = AgentDeskmatePlugin._on_agent_observation_event
    _sync_tracker_config = AgentDeskmatePlugin._sync_tracker_config
    _sync_merge_window = AgentDeskmatePlugin._sync_merge_window
    _approval_blocked_sessions = AgentDeskmatePlugin._approval_blocked_sessions
    _released_gate_sessions = AgentDeskmatePlugin._released_gate_sessions
    _record_gate_stopped = AgentDeskmatePlugin._record_gate_stopped
    _drain_review_survivors = AgentDeskmatePlugin._drain_review_survivors
    _maybe_submit_review = AgentDeskmatePlugin._maybe_submit_review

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
        self._session_end_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._stop_queue: queue.SimpleQueue = queue.SimpleQueue()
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

    def _approval_blocked_sessions(self) -> set[tuple[str, str]]:
        return set()

    def _released_gate_sessions(self, _blocked: set[tuple[str, str]]) -> set[tuple[str, str]]:
        return set()


def _event(event_id: str, ts: float) -> UnifiedEvent:
    return UnifiedEvent(
        agent="claude-code", session="sess-1", event=EVENT_TOOL_USE,
        tool="Bash", summary="cmd", ts=_iso(ts),
        tool_use_id=event_id, event_id=event_id,
    )


def _iso(at: float) -> str:
    from datetime import datetime, timezone
    moment = datetime.fromtimestamp(at, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


# 1. Cross-source same-round global stable timestamp sort.
def test_cross_source_global_timestamp_sort(monkeypatch: pytest.MonkeyPatch) -> None:
    source_a = _BatchSource([_event("e-older", 1_000.0)])
    source_b = _BatchSource([_event("e-newer", 2_000.0)])
    host = _Host(source_a, source_b)

    # Block flush so items stay in buffer for inspection.
    monkeypatch.setattr(observation_pipeline, "flush_event_outbox", lambda *a, **kw: False)

    with patch("time.time", return_value=10_000.0):
        host._poll_once({})

    order = module._event_order_buffer(host)
    ready = order.ready(10_000.0, force=True)
    ids = [item.payload[1] for item in ready]
    assert ids == ["e-older", "e-newer"]
    assert source_a.commit_count == 0
    assert source_b.commit_count == 0


# 2. 3-second grace holds newer events; older events release without regression.
def test_grace_holds_newer_and_older_releases() -> None:
    source = _BatchSource([])
    host = _Host(source)
    order = module._event_order_buffer(host)

    older_ts = 1_000.0
    newer_ts = 1_100.0
    now = 1_101.0
    order.add_event(None, _event("older", older_ts), "older")
    order.add_event(None, _event("newer", newer_ts), "newer")

    ready = order.ready(now, force=False)
    ids = [item.payload[1] for item in ready]
    assert ids == ["older"]

    ready = order.ready(newer_ts + module.EVENT_ORDER_GRACE_SECONDS + 0.1, force=False)
    ids = [item.payload[1] for item in ready]
    assert ids == ["older", "newer"]


# 3. Watermark advance: stale older events skipped, no tracker feed, batch commits.
def test_watermark_makes_older_stale_and_batch_commits() -> None:
    newer_ev = _event("newer", 2_000.0)
    source = _BatchSource([newer_ev])
    host = _Host(source)
    fed: list[str] = []
    host._feed_tracker = lambda event: fed.append(event.event_id) or []

    # Round 1: process newer, watermark advances to 2000.
    with patch("time.time", return_value=3_000.0):
        host._poll_once({})
    assert fed == ["newer"]
    assert source.commit_count == 1

    # Round 2: older event arrives after watermark; must be stale.
    fed.clear()
    older_source = _BatchSource([_event("older", 1_000.0)])
    host._transcript_adapter = older_source
    with patch("time.time", return_value=3_001.0):
        host._poll_once({})

    assert fed == []
    assert older_source.commit_count == 1
    assert host._event_ledger["older"] == module.EVENT_STATE_DONE


def test_stale_transcript_does_not_consume_fresh_hook_identity() -> None:
    transcript = _event("shared-tool", 1_000.0)
    host = _Host(_BatchSource([transcript]))
    module._event_order_buffer(host).watermark = 2_000.0

    with patch("time.time", return_value=3_000.0):
        host._poll_once({})
    assert host._tracker.state_of("claude-code", "sess-1") is None

    hook = UnifiedEvent(
        agent="claude-code", session="sess-1", event=EVENT_TOOL_USE,
        tool="Bash", summary="工具被调用", ts=_iso(3_000.0),
        tool_use_id="shared-tool",
        event_id="claude-code:hook:sess-1:shared-tool:tool_use",
        working_directory="D:/demo",
    )
    assert host._on_agent_observation_event(hook)
    with patch("time.time", return_value=3_010.0):
        host._poll_once({})

    state = host._tracker.state_of("claude-code", "sess-1")
    assert state is not None
    assert state.light.value == "running"
    assert state.workspace == "D:/demo"


def test_hook_diagnostics_count_processing_without_event_content() -> None:
    host = _Host()
    hook = UnifiedEvent(
        agent="claude-code", session="sess-1", event=EVENT_TOOL_USE,
        tool="Bash", summary="private command", ts=_iso(1_000.0),
        tool_use_id="hook-tool", event_id="claude-code:hook:sess-1:hook-tool:tool_use",
        working_directory="D:/private",
    )
    assert host._on_agent_observation_event(hook)
    with patch("time.time", return_value=3_000.0):
        host._poll_once({})

    assert host._hook_events_received == 1
    assert host._hook_events_processed == 1
    assert getattr(host, "_hook_events_stale", 0) == 0
    assert getattr(host, "_hook_events_deduped", 0) == 0
    assert getattr(host, "_hook_events_failed", 0) == 0
    diagnostic = "\n".join(host.logger.lines)
    assert "Hook 观测诊断" in diagnostic
    assert "private command" not in diagnostic
    assert "D:/private" not in diagnostic


def test_real_hook_session_is_not_hidden_by_release_staging_cwd() -> None:
    host = _Host()
    hook = UnifiedEvent(
        agent="claude-code", session="sess-1", event=EVENT_TOOL_USE,
        tool="Bash", summary="工具被调用", ts=_iso(1_000.0),
        tool_use_id="staging-hook-tool",
        event_id="claude-code:hook:sess-1:staging-hook-tool:tool_use",
        working_directory="D:/work/agent_deskmate_release_247",
    )
    assert host._on_agent_observation_event(hook)
    with patch("time.time", return_value=1_010.0):
        host._poll_once({})

    state = host._tracker.state_of("claude-code", "sess-1")
    assert state is not None
    assert state.light.value == "running"
    assert state.workspace == "D:/work/agent_deskmate_release_247"




def test_staging_hook_lifecycle_reaches_stopped_end_to_end() -> None:
    """Real Hook lifecycle in a release cwd must not get stuck running."""
    host = _Host()
    base = time.time()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    gateway = ApprovalGateway(
        host.logger,
        port=port,
        agent_event_handler=host._on_agent_observation_event,
        stop_handler=lambda agent, session, status, tasks, crons: host._stop_queue.put(
            (agent, session, status, tasks, crons, time.time())),
        session_end_handler=lambda agent, session, reason: host._session_end_queue.put(
            (agent, session, reason, time.time())),
    )
    assert gateway.start()

    def post(path: str, payload: dict) -> None:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            assert response.status == 200

    try:
        with patch("time.time", return_value=base):
            post(INPUT_PRE_PATH, {
                "hook_event_name": "PreToolUse",
                "session_id": "sess-1",
                "tool_use_id": "tool-1",
                "tool_name": "Bash",
                "cwd": r"D:\work\agent_deskmate_release_250",
            })
        with patch("time.time", return_value=base + 10):
            host._poll_once({})
        assert host._tracker.state_of("claude-code", "sess-1").light.value == "running"

        assert host._on_agent_observation_event(UnifiedEvent(
            agent="claude-code", session="sess-1", event=EVENT_TURN_END,
            event_id="claude-code:hook:sess-1:turn-1:turn_end",
            ts=_iso(base + 15),
            working_directory=r"D:\work\agent_deskmate_release_250",
        ))
        with patch("time.time", return_value=base + 20):
            host._poll_once({})

        with patch("time.time", return_value=base + 30):
            post(STOP_PATH, {
                "hook_event_name": "Stop",
                "session_id": "sess-1",
                "cwd": r"D:\work\agent_deskmate_release_250",
                "background_tasks": [],
                "session_crons": [],
            })
        with patch("time.time", return_value=base + 40):
            host._poll_once({})
        assert host._tracker.state_of("claude-code", "sess-1").light.value == "waiting"

        with patch("time.time", return_value=base + 50):
            post(SESSION_END_PATH, {
                "hook_event_name": "SessionEnd",
                "session_id": "sess-1",
                "reason": "prompt_input_exit",
                "cwd": r"D:\work\agent_deskmate_release_250",
            })
        with patch("time.time", return_value=base + 60):
            host._poll_once({})
        state = host._tracker.state_of("claude-code", "sess-1")
        assert state.light.value == "stopped"
        assert state.close_cause == "user_exit"
    finally:
        gateway.stop()


# 4. Stop/SessionEnd interleaved with poll events by event time.
def test_hooks_and_poll_events_interleaved_by_time() -> None:
    host = _Host()
    order = module._event_order_buffer(host)
    now = 5_000.0

    order.add_event(None, _event("poll", 4_000.0), "poll")
    host._stop_queue.put(("cc", "s1", "clear", 0, 0, 4_500.0))
    host._session_end_queue.put(("cc", "s1", "logout", 3_500.0))

    observation_runtime.drain_stop_events(host, order, max_items=module.EVENT_ORDER_MAX)
    observation_runtime.drain_session_ends(host, order, max_items=module.EVENT_ORDER_MAX)

    ready = order.ready(now, force=True)
    kinds = []
    for item in ready:
        if item.kind == "event":
            kinds.append(("event", item.payload[1]))
        else:
            kinds.append((item.kind, item.payload[0]))

    assert kinds == [
        ("session_end", "cc"),
        ("event", "poll"),
        ("stop", "cc"),
    ]


# 5. Bounded force-release at EVENT_ORDER_MAX.
def test_force_release_bounded_at_max() -> None:
    order = module.EventOrderBuffer(max_items=5, grace_seconds=0.0)
    items = []
    for i in range(5):
        items.append(order.add_event(None, _event(f"e{i}", float(i)), f"e{i}"))

    assert len(order) == 5
    ready = order.ready(0.0, force=True)
    assert len(ready) == 5
    for item in ready:
        order.resolve(item)
    assert len(order) == 0


# 6. Pending grace-held event session blocks tracker.tick.
def test_pending_grace_held_session_blocks_tracker_tick() -> None:
    ev = _event("e1", 5_000.0)
    source = _BatchSource([ev])
    host = _Host(source)

    ticks: list[tuple[float, set[tuple[str, str]]]] = []
    real_tick = host._tracker.tick

    def fake_tick(now: float, blocked: set[tuple[str, str]]) -> list[Any]:
        ticks.append((now, blocked))
        return real_tick(now, blocked)

    host._tracker.tick = fake_tick  # type: ignore[method-assign]

    # now within grace (3s): event at 5000, now 5001 -> cutoff 4998.
    with patch("time.time", return_value=5_001.0):
        host._poll_once({})

    assert len(ticks) == 1
    assert ("claude-code", "sess-1") in ticks[0][1]
    assert source.commit_count == 0


# 7. Uncommitted batch cached across polls; source not re-polled.
def test_uncommitted_batch_cached_no_repeat_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _BatchSource([_event("e1", 5_000.0)])
    host = _Host(source)

    flush_calls = 0
    real_flush = observation_pipeline.flush_event_outbox

    def blocking_flush(*args: Any, **kwargs: Any) -> bool:
        nonlocal flush_calls
        if flush_calls == 0:
            flush_calls += 1
            return False
        flush_calls += 1
        return real_flush(*args, **kwargs)

    monkeypatch.setattr(observation_pipeline, "flush_event_outbox", blocking_flush)

    with patch("time.time", return_value=10_000.0):
        host._poll_once({})

    assert source.commit_count == 0
    assert flush_calls == 1
    assert "e1" in host._event_outbox

    # Second poll must not call poll_batch again.
    source.poll_batch = lambda: (_ for _ in ()).throw(AssertionError("re-polled"))  # type: ignore[method-assign]
    with patch("time.time", return_value=10_001.0):
        host._poll_once({})

    assert source.commit_count == 1
    assert flush_calls == 2
    assert "e1" not in host._event_outbox


# 8. Invalid/None timestamp does not advance watermark.
def test_invalid_timestamp_does_not_move_watermark() -> None:
    order = module.EventOrderBuffer(max_items=10, grace_seconds=0.0)

    good = order.add_event(None, _event("good", 1_000.0), "good")
    bad_event = _event("bad", 1_000.0)
    bad_event.ts = "not-a-timestamp"
    bad = order.add_event(None, bad_event, "bad")

    order.resolve(good)
    assert order.watermark == 1_000.0

    order.resolve(bad)
    assert order.watermark == 1_000.0


def test_poll_applies_hooks_with_correct_argument_order() -> None:
    source = _BatchSource([_event("poll", 4_000.0)])
    host = _Host(source)
    host._session_end_queue.put(("claude-code", "sess-1", "logout", 3_500.0))
    host._stop_queue.put(("claude-code", "sess-1", "clear", 0, 0, 4_500.0))

    with patch("time.time", return_value=5_000.0):
        host._poll_once({})

    state = host._tracker.state_of("claude-code", "sess-1")
    assert state is not None
    assert state.close_cause == "user_exit"
    assert state.stopped_at == 3_500.0
    assert source.commit_count == 1


def test_stop_snapshot_fields_survive_global_reordering() -> None:
    source = _BatchSource([_event("poll", 4_000.0)])
    host = _Host(source)
    host._stop_queue.put(("claude-code", "sess-1", "active", 2, 1, 4_500.0))

    with patch("time.time", return_value=5_000.0):
        host._poll_once({})

    state = host._tracker.state_of("claude-code", "sess-1")
    assert state is not None
    assert state.background_status == BACKGROUND_ACTIVE
    assert state.background_tasks == 2
    assert state.background_crons == 1


def test_stop_active_preserves_completion_manager_state() -> None:
    host = _Host()
    calls: list[dict[str, Any]] = []
    host._final_reply_manager.invalidate_session = (
        lambda *_args, **kwargs: calls.append(kwargs))
    host._stop_queue.put(("claude-code", "sess-1", "active", 2, 1, 4_500.0))

    with patch("time.time", return_value=5_000.0):
        host._poll_once({})

    assert calls == [{"preserve_completion": True}]


def test_overflow_force_releases_in_timestamp_order() -> None:
    source = _BatchSource([_event("newer", 2_000.0), _event("older", 1_000.0)])
    host = _Host(source)
    fed: list[str] = []
    host._feed_tracker = lambda event: fed.append(event.event_id) or []

    with patch.object(module, "EVENT_ORDER_MAX", 2), patch("time.time", return_value=3_000.0):
        host._poll_once({})

    assert fed == ["older", "newer"]
    assert source.commit_count == 1
    assert any("提前释放" in line for line in host.logger.lines)


def test_partial_cached_batch_does_not_duplicate_resolved_items(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _BatchSource([_event("e1", 1_000.0), _event("e2", 2_000.0)])
    host = _Host(source)
    real_flush = observation_pipeline.flush_event_outbox
    e2_attempts = 0

    def flush(_host: Any, event_id: str, **kwargs: Any) -> bool:
        nonlocal e2_attempts
        if event_id == "e2":
            e2_attempts += 1
            if e2_attempts == 1:
                return False
        return real_flush(_host, event_id, **kwargs)

    monkeypatch.setattr(observation_pipeline, "flush_event_outbox", flush)
    with patch("time.time", return_value=3_000.0):
        host._poll_once({})

    order = module._event_order_buffer(host)
    assert len(order) == 1
    assert source.commit_count == 0

    with patch("time.time", return_value=3_001.0):
        host._poll_once({})

    assert len(order) == 0
    assert source.commit_count == 1


def test_stale_event_keeps_rule_broadcast_without_mutating_tracker() -> None:
    event = UnifiedEvent(
        agent="claude-code", session="sess-1", event=EVENT_TOOL_USE,
        tool="Bash", command="rm -rf build/output", summary="删除构建产物",
        ts=_iso(1_000.0), tool_use_id="late-delete", event_id="late-delete",
        working_directory="D:/demo",
    )
    host = _Host(_BatchSource([event]))
    module._event_order_buffer(host).watermark = 2_000.0
    fed: list[str] = []
    host._feed_tracker = lambda item: fed.append(item.event_id) or []

    with patch("time.time", return_value=3_000.0):
        host._poll_once({})

    assert fed == []
    assert host._tracker.state_of("claude-code", "sess-1") is None
    assert any("删除文件" in call["parts"][0]["text"] for call in host.pushed)
    assert any("规则播报保留" in line and "claude-code" in line
               for line in host.logger.lines), host.logger.lines


@pytest.mark.parametrize("kind", ["stop", "session_end"])
def test_hook_poison_is_quarantined_and_tick_still_runs(kind) -> None:
    host = _Host()
    if kind == "stop":
        host._stop_queue.put(("claude-code", "sess-1", "clear", 0, 0, 1_000.0))
        host._tracker.observe_stop = lambda *_args: (_ for _ in ()).throw(
            RuntimeError("poison"))
    else:
        host._session_end_queue.put(("claude-code", "sess-1", "logout", 1_000.0))
        host._tracker.stop = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("poison"))
    ticked: list[float] = []
    host._tracker.tick = lambda now, _blocked: ticked.append(now) or []

    with patch("time.time", return_value=2_000.0):
        host._poll_once({})

    assert ticked
    assert len(module._event_order_buffer(host)) == 0
    assert any("已隔离" in line and "RuntimeError" in line for line in host.logger.lines)


@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        ("release_gate", ["release_gate", "final_reply", "tick", "merge"]),
        ("final_reply", ["release_gate", "final_reply", "tick", "merge"]),
        ("tick", ["release_gate", "final_reply", "tick", "merge"]),
        ("merge", ["release_gate", "final_reply", "tick", "merge"]),
    ],
)
def test_global_phase_poison_does_not_suppress_later_phases(
    phase, monkeypatch, expected
) -> None:
    host = _Host()
    called: list[str] = ["release_gate"]
    if phase == "release_gate":
        host._tracker.release_gate = lambda *_args: (_ for _ in ()).throw(
            RuntimeError("poison"))
    if phase == "final_reply":
        called.append("final_reply")
        host._final_reply_manager.poll = lambda **_kwargs: (_ for _ in ()).throw(
            RuntimeError("poison"))
    else:
        called.append("final_reply")
    called.append("tick")
    if phase == "tick":
        host._tracker.tick = lambda *_args: (_ for _ in ()).throw(RuntimeError("poison"))
    called.append("merge")
    if phase == "merge":
        host._merger.offer = lambda *_args: (_ for _ in ()).throw(RuntimeError("poison"))

    with patch("time.time", return_value=2_000.0):
        host._poll_once({})

    assert called == expected
    assert any("本轮继续" in line for line in host.logger.lines)


def test_delayed_summary_poll_reports_failure_before_generic_template() -> None:
    t0 = 1_700_000_000.0
    host = _Host()
    tracker = ProgressTracker(TrackerConfig(
        extra_notify_roles=frozenset({"boundary"})))
    tracker.feed(Signal(
        role=Role.ACTION, agent="claude-code", session="s1", workspace="D:/demo", at=t0,
        action_id="a1", kind="Bash"))
    tracker.feed(Signal(
        role=Role.BOUNDARY, agent="claude-code", session="s1", workspace="D:/demo", at=t0 + 1,
        source_type="assistant"))
    event = UnifiedEvent(
        agent="claude-code", session="s1", event="turn_end", tool=None,
        ts=_iso(t0 + 1), event_id="claude-code:e1", source_type="assistant")
    manager = FinalReplyManager()
    manager.stage("claude-code:e1", "private final reply", t0 + 1)
    manager.activate("claude-code:e1", event, tracker, 30.0, completion=True)
    host._tracker = tracker
    host._tracker_cfg = SimpleNamespace(completion_quiet_seconds=30.0)
    host._final_reply_manager = manager
    host._advice_pool = object()
    host._final_reply_capture_enabled = lambda _config: True
    host._final_reply_completion_enabled = lambda _config: True

    with patch("time.time", return_value=t0 + 67), patch.object(
        module, "resolve_model_config", return_value={"base_url": "", "api_key": "", "model": ""}
    ):
        host._poll_once({})

    texts = [call["parts"][0]["text"] for call in host.pushed]
    assert any("摘要生成失败" in text for text in texts), texts
    assert not any("停下来了，等你继续" in text for text in texts), texts


def test_resolved_event_stays_registered_until_batch_is_forgotten() -> None:
    order = module.EventOrderBuffer(max_items=10, grace_seconds=0.0)
    batch = object()
    event = _event("e1", 1_000.0)
    item = order.add_event(batch, event, "e1")
    order.resolve(item)
    assert order.has_event(batch, event)
    order.forget_batch(batch)
    assert not order.has_event(batch, event)


def test_external_agent_event_enters_shared_order_and_tracker() -> None:
    host = _Host()
    event = UnifiedEvent(
        agent="dsh", session="s1", event=EVENT_TOOL_USE, tool="bash",
        ts=_iso(1_000.0), tool_use_id="call-1", event_id="agent-event:dsh:e1",
        source_type="agent_event/dsh",
    )
    host._on_agent_observation_event(event)
    with patch("time.time", return_value=2_000.0):
        host._poll_once({})
    state = host._tracker.state_of("dsh", "s1")
    assert state is not None
    assert state.open_actions["call-1"][0] == "bash"
    assert host._event_ledger["agent-event:dsh:e1"] == module.EVENT_STATE_DONE
