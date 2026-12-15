"""Bounded event-time reordering across poll rounds and hook deliveries."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from .adapters.file_window import event_timestamp


@dataclass(eq=False)
class OrderedItem:
    """One unresolved event or hook, tied to its uncommitted poll batch."""

    kind: str
    payload: Any
    timestamp: float | None
    sequence: int
    batch: Any = None


class EventOrderBuffer:
    """Apply events in nondecreasing event-time order.

    A short grace period lets slower sources catch up. Once the watermark moves
    forward, older arrivals are stale and must not mutate the tracker; callers
    may still emit read-only rule broadcasts for those events. Invalid
    timestamps retain arrival order and are released without moving the watermark.
    If the bounded buffer fills, all available items are released together; this
    preserves applied ordering, while later older arrivals become stale.
    """

    def __init__(self, *, max_items: int, grace_seconds: float) -> None:
        self.max_items = max(1, int(max_items))
        self.grace_seconds = max(0.0, float(grace_seconds))
        self.watermark = float("-inf")
        self._items: dict[int, OrderedItem] = {}
        self._sequence = 0
        self._batch_pending: dict[int, set[int]] = {}
        self._batch_events: dict[tuple[int, int], int] = {}

    def __len__(self) -> int:
        return len(self._items)

    def _next_sequence(self) -> int:
        self._sequence += 1
        return self._sequence

    def add_event(self, batch: Any, event: Any, event_id: str) -> OrderedItem:
        item = OrderedItem(
            kind="event", payload=(event, event_id),
            timestamp=event_timestamp(event), sequence=self._next_sequence(),
            batch=batch,
        )
        self._items[item.sequence] = item
        self._batch_pending.setdefault(id(batch), set()).add(item.sequence)
        self._batch_events[(id(batch), id(event))] = item.sequence
        return item

    def has_event(self, batch: Any, event: Any) -> bool:
        return (id(batch), id(event)) in self._batch_events

    def add_hook(self, kind: str, payload: tuple[Any, ...], at: float) -> OrderedItem:
        timestamp = float(at)
        if not math.isfinite(timestamp):
            timestamp = None
        item = OrderedItem(
            kind=kind, payload=payload, timestamp=timestamp,
            sequence=self._next_sequence(),
        )
        self._items[item.sequence] = item
        return item

    def is_stale(self, item: OrderedItem) -> bool:
        return item.timestamp is not None and item.timestamp < self.watermark

    def ready(self, now: float, *, force: bool = False) -> list[OrderedItem]:
        cutoff = now - self.grace_seconds
        selected = [
            item for item in self._items.values()
            if force or item.timestamp is None or item.timestamp <= cutoff
        ]

        def key(item: OrderedItem) -> tuple[int, float, int]:
            if item.timestamp is None:
                return (1, 0.0, item.sequence)
            return (0, item.timestamp, item.sequence)

        return sorted(selected, key=key)

    def resolve(self, item: OrderedItem) -> None:
        """Mark an item terminal after success, quarantine, or stale rejection."""
        if item.timestamp is not None:
            self.watermark = max(self.watermark, item.timestamp)
        if item.batch is not None:
            pending = self._batch_pending.get(id(item.batch))
            if pending is not None:
                pending.discard(item.sequence)
                if not pending:
                    self._batch_pending.pop(id(item.batch), None)
        self._items.pop(item.sequence, None)
        # Keep the batch membership marker until commit/forget. A cached,
        # uncommitted batch is re-read next poll; re-adding resolved events
        # only inflates stale counters and logs.

    def batch_complete(self, batch: Any) -> bool:
        return id(batch) not in self._batch_pending

    def forget_batch(self, batch: Any) -> None:
        batch_id = id(batch)
        self._batch_pending.pop(batch_id, None)
        for key in [key for key in self._batch_events if key[0] == batch_id]:
            self._batch_events.pop(key, None)

    def pending_sessions(self) -> set[tuple[str, str]]:
        sessions: set[tuple[str, str]] = set()
        for item in self._items.values():
            if item.kind in {"event", "agent_event"}:
                event = item.payload[0]
                sessions.add((str(event.agent), str(event.session)))
            else:
                sessions.add((str(item.payload[0]), str(item.payload[1])))
        return sessions
