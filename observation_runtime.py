"""Observation runtime mechanics: intake, identity, ledger, outbox, and drains."""
from __future__ import annotations

import queue
from collections import OrderedDict
from functools import partial
from typing import Any, Callable

from .adapters.file_window import event_timestamp
from .delivery import _NoticeJob, _PushJob
from .events import EVENT_TOOL_RESULT, EVENT_TOOL_USE, UnifiedEvent
from .progress import ROLE_BOUNDARY, ROLE_WAITING


def drain_stop_events(host: Any, order: Any, *, max_items: int) -> None:
    while len(order) < max_items:
        try:
            agent, session, status, tasks, crons, at = host._stop_queue.get_nowait()
        except queue.Empty:
            return
        order.add_hook("stop", (agent, session, status, tasks, crons, at), at)


def drain_session_ends(host: Any, order: Any, *, max_items: int) -> None:
    while len(order) < max_items:
        try:
            agent, session, reason, at = host._session_end_queue.get_nowait()
        except queue.Empty:
            return
        order.add_hook("session_end", (agent, session, reason, at), at)


def drain_agent_events(host: Any, order: Any, *, max_items: int) -> None:
    while len(order) < max_items:
        try:
            event, _arrived_at = host._agent_event_queue.get_nowait()
        except queue.Empty:
            return
        order.add_hook("agent_event", (event, event.event_id), event_timestamp(event))


def event_key(host: Any, event: UnifiedEvent, *, max_items: int) -> str:
    """Share one identity between transcript and Hook observations of a tool."""
    if event.event in {EVENT_TOOL_USE, EVENT_TOOL_RESULT} and event.tool_use_id:
        identity = (event.agent, event.session, event.event, event.tool_use_id)
        aliases = getattr(host, "_tool_event_aliases", None)
        if aliases is None:
            aliases = host._tool_event_aliases = OrderedDict()
        existing = aliases.get(identity)
        if existing:
            aliases.move_to_end(identity)
            return existing
        event_id = event.event_id or (
            f"{event.agent}:{event.session}:{event.event}:{event.tool_use_id}"
        )
        aliases[identity] = event_id
        while len(aliases) > max_items:
            aliases.popitem(last=False)
        return event_id
    if event.event_id:
        return event.event_id
    parts = (
        event.agent, event.session, event.event, event.ts,
        event.tool_use_id or "", event.source_type,
        str(event.status_code), str(event.is_error),
        event.subagent_id,
    )
    return "fallback:" + "|".join(parts)


def remember_event(host: Any, event_id: str, state: int, *, max_items: int) -> None:
    ledger = getattr(host, "_event_ledger", None)
    if ledger is None:
        ledger = host._event_ledger = OrderedDict()
    ledger[event_id] = state
    ledger.move_to_end(event_id)
    while len(ledger) > max_items:
        ledger.popitem(last=False)


def flush_event_outbox(
    host: Any,
    event_id: str,
    *,
    reviewer: Any,
    broadcaster: Any,
    now: float,
    voice_on: bool,
    has_key: bool,
    state_done: int,
    dedup_max: int,
    max_pending_pushes: int,
    reviewable: Callable[[Any], bool],
    downgrade: Callable[[Any], Any],
) -> bool:
    """Flush one candidate event only when the pending queue has capacity."""
    outbox = getattr(host, "_event_outbox", None)
    if outbox is None:
        outbox = host._event_outbox = {}
    effects = outbox.get(event_id)
    if effects is None:
        remember_event(host, event_id, state_done, max_items=dedup_max)
        return True

    hits = list(effects.get("hits", []))
    notices = list(effects.get("ready_notices", []))
    if reviewer is None:
        from .rules import merge_multi_delete
        hits = merge_multi_delete(hits)

    jobs: list[Callable[[], str]] = []
    review_hits: list[Any] = []
    for hit in hits:
        if reviewer is not None and reviewable(hit):
            review_hits.append(hit)
            continue
        jobs.append(_PushJob(
            partial(broadcaster.broadcast, downgrade(hit)),
            now, event_id=event_id,
        ))
    notices.sort(key=lambda notice: 0 if notice.role in {
        ROLE_BOUNDARY, ROLE_WAITING} else 1)
    for notice in notices:
        jobs.append(_NoticeJob(
            host, notice, created_at=now, voice_on=voice_on,
            has_key=has_key, event_id=event_id,
        ))

    if len(host._pending_pushes) + len(jobs) > max_pending_pushes:
        return False

    for hit in review_hits:
        kept = broadcaster.coalesce(hit)
        if kept is not None:
            host._review_queue.append(kept)
    host._pending_pushes.extend(jobs)
    del outbox[event_id]
    remember_event(host, event_id, state_done, max_items=dedup_max)
    return True
