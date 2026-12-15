"""Authority contracts for observation runtime mechanics."""
from __future__ import annotations

import queue
from collections import OrderedDict
from types import SimpleNamespace
from typing import Any

from plugin.plugins.agent_deskmate.adapters.file_window import event_timestamp
from plugin.plugins.agent_deskmate.events import EVENT_TOOL_USE, UnifiedEvent
from plugin.plugins.agent_deskmate.observation_runtime import (
    drain_agent_events,
    drain_session_ends,
    drain_stop_events,
    event_key,
    flush_event_outbox,
    remember_event,
)
from plugin.plugins.agent_deskmate.rules import RULE_FAILURE, RuleHit


class _Order:
    def __init__(self) -> None:
        self.items: list[tuple[str, tuple[Any, ...], float]] = []

    def __len__(self) -> int:
        return len(self.items)

    def add_hook(self, kind: str, payload: tuple[Any, ...], at: float) -> None:
        self.items.append((kind, payload, at))


def _event(event_id: str = "hook-1", *, tool_use_id: str = "tool-1") -> UnifiedEvent:
    return UnifiedEvent(
        agent="claude-code", session="session-1", event=EVENT_TOOL_USE,
        event_id=event_id, tool="Bash", tool_use_id=tool_use_id,
        summary="工具被调用", ts="2026-12-14T00:00:00Z",
    )


def _hit() -> RuleHit:
    return RuleHit(
        rule=RULE_FAILURE, severity="notice", summary="失败", matched="error",
        agent="claude-code", session="session-1",
    )


class _Broadcaster:
    def __init__(self) -> None:
        self.pushed: list[RuleHit] = []
        self.coalesced: list[RuleHit] = []

    def broadcast(self, hit: RuleHit, **_kwargs: Any) -> str:
        self.pushed.append(hit)
        return hit.coalesce_key

    def coalesce(self, hit: RuleHit) -> RuleHit | None:
        self.coalesced.append(hit)
        return hit


def test_hook_drains_preserve_order_and_respect_capacity() -> None:
    host = SimpleNamespace(
        _stop_queue=queue.Queue(),
        _session_end_queue=queue.Queue(),
        _agent_event_queue=queue.Queue(),
    )
    host._stop_queue.put(("claude-code", "s", "stop", [], [], 1.0))
    host._session_end_queue.put(("claude-code", "s", "clear", 2.0))
    event = _event()
    host._agent_event_queue.put((event, 3.0))

    stop_order = _Order()
    drain_stop_events(host, stop_order, max_items=1)
    end_order = _Order()
    drain_session_ends(host, end_order, max_items=1)
    event_order = _Order()
    drain_agent_events(host, event_order, max_items=1)

    assert [(kind, at) for kind, _payload, at in stop_order.items] == [("stop", 1.0)]
    assert [(kind, at) for kind, _payload, at in end_order.items] == [
        ("session_end", 2.0),
    ]
    assert [(kind, at) for kind, _payload, at in event_order.items] == [
        ("agent_event", event_timestamp(event)),
    ]
    assert event_order.items[0][1] == (event, event.event_id)


def test_event_identity_aliases_hook_and_transcript_with_bounded_lru() -> None:
    host = SimpleNamespace()
    hook = event_key(host, _event("claude-code:hook:s:t:tool_use"), max_items=1)
    transcript = event_key(
        host, _event("claude-code:record:tool_use:tool-1"), max_items=1)
    assert transcript == hook

    other = event_key(host, _event("other", tool_use_id="tool-2"), max_items=1)
    assert other == "other"
    assert len(host._tool_event_aliases) == 1
    assert event_key(
        host, _event("transcript-new", tool_use_id="tool-1"), max_items=1
    ) == "transcript-new"


def test_event_ledger_is_bounded_and_moves_recent_entries() -> None:
    host = SimpleNamespace()
    remember_event(host, "a", 1, max_items=2)
    remember_event(host, "b", 1, max_items=2)
    remember_event(host, "a", 2, max_items=2)
    remember_event(host, "c", 1, max_items=2)
    assert isinstance(host._event_ledger, OrderedDict)
    assert list(host._event_ledger.items()) == [("a", 2), ("c", 1)]


def test_outbox_capacity_failure_has_no_side_effects_and_can_retry() -> None:
    host = SimpleNamespace(
        _pending_pushes=[object()], _review_queue=[],
        _event_outbox={"event-1": {"hits": [_hit()], "ready_notices": []}},
    )
    broadcaster = _Broadcaster()
    kwargs = dict(
        reviewer=None, broadcaster=broadcaster, now=10.0,
        voice_on=False, has_key=False, state_done=2, dedup_max=10,
        reviewable=lambda _hit: True, downgrade=lambda hit: hit,
    )
    assert not flush_event_outbox(
        host, "event-1", max_pending_pushes=1, **kwargs)
    assert "event-1" in host._event_outbox
    assert len(host._pending_pushes) == 1
    assert broadcaster.pushed == []

    assert flush_event_outbox(host, "event-1", max_pending_pushes=2, **kwargs)
    assert "event-1" not in host._event_outbox
    assert len(host._pending_pushes) == 2
    assert host._event_ledger["event-1"] == 2


def test_missing_outbox_entry_only_marks_event_done() -> None:
    host = SimpleNamespace(_pending_pushes=[], _review_queue=[])
    assert flush_event_outbox(
        host, "missing", reviewer=None, broadcaster=_Broadcaster(), now=1.0,
        voice_on=False, has_key=False, state_done=2, dedup_max=2,
        max_pending_pushes=2, reviewable=lambda _hit: True,
        downgrade=lambda hit: hit,
    )
    assert host._event_ledger["missing"] == 2
    assert host._pending_pushes == []
