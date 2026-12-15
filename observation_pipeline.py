"""Observation pipeline orchestration.

The plugin owns all mutable observation state. This module only sequences one
poll round and receives entry-point patch seams through ``ObservationDeps``.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable

from .adapters import PollBatch
from .delivery import _NoticeJob, _prune_pending_jobs, _PushJob
from .event_order import EventOrderBuffer
from .events import (
    EVENT_TOOL_RESULT,
    EVENT_TURN_END,
    EVENT_WAITING,
    EVENT_WAITING_INPUT,
    UnifiedEvent,
)
from .final_reply import FINAL_REPLY_RETRY_SECONDS
from .observation_policy import should_observe_workspace
from .observation_runtime import (
    drain_agent_events,
    drain_session_ends,
    drain_stop_events,
    event_key,
    flush_event_outbox,
    remember_event,
)
from .progress import ROLE_BOUNDARY, ROLE_WAITING
from .rules import RuleHit
from .tracker import DEFAULT_CONFIG, Notice


def _is_subagent_boundary(event: UnifiedEvent) -> bool:
    """子代理结束 / 等待不是父会话完成，不进入父完成水位与状态机。"""
    return bool(
        (getattr(event, "sidechain", False) or getattr(event, "subagent_id", ""))
        and event.event in {EVENT_TURN_END, EVENT_WAITING_INPUT, EVENT_WAITING}
    )


@dataclass(frozen=True, slots=True)
class ObservationDeps:
    """Entry-point globals resolved once per poll, never frozen at import."""

    mine_roots: Callable[[dict[str, Any]], list[Path]]
    has_model_key: Callable[[dict[str, Any]], bool]
    tracker_section: Callable[[dict[str, Any]], dict[str, Any]]
    to_bool: Callable[[Any, bool], bool]
    event_order_buffer: Callable[[Any], EventOrderBuffer]
    hits_for_event: Callable[[UnifiedEvent, list[Path]], list[RuleHit]]
    broadcast_reviewer: Callable[[dict[str, Any]], Any]
    resolve_model_config: Callable[[dict[str, Any]], dict[str, str]]
    time: Any
    event_order_max: int
    event_order_grace_seconds: float
    event_dedup_max: int
    event_state_fed: int
    event_state_done: int
    max_broadcast_per_tick: int
    max_pending_pushes: int
    reviewable: Callable[[RuleHit], bool]
    downgrade: Callable[[RuleHit], RuleHit]


def run_observation_pipeline(
    self: Any, config: dict[str, Any], deps: ObservationDeps,
) -> list[str]:
    """扫观测源 → 全局重排 → 规则/状态机 → 入队 → 提交水位。"""
    broadcaster = self._ensure_watchers(config)
    if broadcaster is None:
        return []

    mine_roots = deps.mine_roots(config)
    has_key = deps.has_model_key(config)
    final_reply_enabled = self._final_reply_capture_enabled(config)
    if self._transcript_adapter is not None:
        self._transcript_adapter.capture_final_text = final_reply_enabled
    voice_on = deps.to_bool(deps.tracker_section(config).get("voice"), True)
    self._waiting_view_on = deps.to_bool(
        deps.tracker_section(config).get("waiting_view"), True)

    order = deps.event_order_buffer(self)
    drain_stop_events(self, order, max_items=deps.event_order_max)
    drain_session_ends(self, order, max_items=deps.event_order_max)
    drain_agent_events(self, order, max_items=deps.event_order_max)
    pending_batches = getattr(self, "_pending_source_batches", None)
    if pending_batches is None:
        pending_batches = self._pending_source_batches = {}

    def read_batch(name: str, adapter: Any) -> PollBatch:
        batch = pending_batches.get(name)
        if batch is None:
            # Once the reorder buffer is saturated, do not pull more source
            # history until the existing backlog has drained.
            if len(order) >= deps.event_order_max:
                return PollBatch([], lambda: None)
            batch = self._poll_source(name, adapter)
            pending_batches[name] = batch
        sidecar = getattr(batch, "final_replies", None)
        if sidecar:
            if final_reply_enabled:
                for event_id, text in sidecar.items():
                    self._final_reply_manager.stage(event_id, text, deps.time.time())
            sidecar.clear()
        for event in batch.events:
            if not should_observe_workspace(
                event.working_directory or "", event_id=event.event_id):
                continue
            if _is_subagent_boundary(event):
                continue
            if not order.has_event(batch, event):
                order.add_event(batch, event, event_key(self, event, max_items=deps.event_dedup_max))
        return batch

    batches: list[tuple[str, PollBatch]] = []
    if self._transcript_adapter is not None:
        batches.append(("转录", read_batch("转录", self._transcript_adapter)))
    if self._gateway_adapter is not None:
        batches.append(("网关", read_batch("网关", self._gateway_adapter)))
    if self._codex_adapter is not None:
        batches.append(("Codex", read_batch("Codex", self._codex_adapter)))
        note = self._codex_adapter.unreadable_note()
        if note:
            self._source_state["codex_rollout"] = "format_unreadable"
    if self._opencode_adapter is not None:
        batches.append(("opencode", read_batch("opencode", self._opencode_adapter)))
        if self._opencode_adapter.unreadable_note():
            self._source_state["opencode_db"] = "tool_calls_missing"

    self._sync_tracker_config(config)
    self._restore_pending_completions(config)
    self._record_gate_stopped()

    if getattr(self, "_event_ledger", None) is None:
        self._event_ledger = OrderedDict()
    if getattr(self, "_event_outbox", None) is None:
        self._event_outbox = {}
    ledger = self._event_ledger
    outbox = self._event_outbox
    failures = getattr(self, "_event_failures", None)
    if failures is None:
        failures = self._event_failures = OrderedDict()
    reviewer = deps.broadcast_reviewer(config)
    now = deps.time.time()

    overflow = len(order) >= deps.event_order_max
    if overflow and not getattr(self, "_event_order_overflow_logged", False):
        self.logger.warning(
            "全局事件重排缓冲达到上限 {} 条，提前释放并推进水位；"
            "更晚到达的旧事件将按迟到隔离", deps.event_order_max)
        self._event_order_overflow_logged = True
    elif len(order) < deps.event_order_max:
        self._event_order_overflow_logged = False

    stale_count = 0
    stale_sources: set[str] = set()
    for item in order.ready(now, force=overflow):
        stale = order.is_stale(item)
        if stale:
            stale_count += 1
            stale_sources.add(str(item.payload[0].agent)
                              if item.kind == "event"
                              else str(item.payload[0]))
        if item.kind == "stop":
            if stale:
                order.resolve(item)
                continue
            agent, session, status, tasks, crons, at = item.payload
            try:
                self._tracker.observe_stop(agent, session, at, status, tasks, crons)
                self._final_reply_manager.invalidate_session(
                    agent, session, preserve_completion=True)
            except Exception as exc:  # noqa: BLE001 - hook poison must not stop tick
                self.logger.error(
                    "Stop 观测项处理失败，已隔离（{}）：{} / {}",
                    type(exc).__name__, agent, session)
            order.resolve(item)
            continue
        if item.kind == "session_end":
            if stale:
                order.resolve(item)
                continue
            agent, session, reason, at = item.payload
            try:
                self._tracker.stop(agent, session, at, reason=reason)
                self._final_reply_manager.invalidate_session(agent, session)
            except Exception as exc:  # noqa: BLE001 - hook poison must not stop tick
                self.logger.error(
                    "SessionEnd 观测项处理失败，已隔离（{}）：{} / {}",
                    type(exc).__name__, agent, session)
            order.resolve(item)
            continue

        if item.kind == "agent_event":
            item.kind = "event"
        event, event_id = item.payload
        is_hook = str(event_id).startswith("claude-code:hook:")
        if is_hook and stale:
            self._hook_events_stale = getattr(self, "_hook_events_stale", 0) + 1
        if stale:
            # Late events must not mutate tracker state, but read-only rule
            # broadcasts still carry user-visible safety information.
            self._final_reply_manager.discard(event_id)
        elif event.event == EVENT_TOOL_RESULT and self._approval is not None:
            # 终端批准 Plan 后不一定关闭 hook 连接；转录 tool_result 是
            # 原生流程已处理的可靠信号，只同步卡片，不替终端做决定。
            self._approval.note_terminal_outcome(
                event.tool_use_id or "", agent=event.agent,
                session=event.session)
        state = ledger.get(event_id, 0)
        if state == deps.event_state_done:
            if is_hook:
                self._hook_events_deduped = getattr(self, "_hook_events_deduped", 0) + 1
            self._final_reply_manager.discard(event_id)
            order.resolve(item)
            continue
        stage = "prepare"
        try:
            if event_id not in outbox:
                stage = "hits"
                hits = deps.hits_for_event(event, mine_roots)
                stage = "feed"
                notices = (self._feed_tracker(event)
                           if not stale and state != deps.event_state_fed else [])
                if is_hook and not stale and state != deps.event_state_fed:
                    self._hook_events_processed = getattr(
                        self, "_hook_events_processed", 0) + 1
                if not stale and event.event == EVENT_TURN_END:
                    quiet = (self._tracker_cfg.completion_quiet_seconds
                             if self._tracker_cfg is not None
                             else DEFAULT_CONFIG.completion_quiet_seconds)
                    completion_enabled = self._final_reply_completion_enabled(config)
                    if completion_enabled and str(event_id).startswith("claude-code:"):
                        self._tracker.mark_completion_summary_retry(
                            event.agent, event.session, event_id,
                            now + FINAL_REPLY_RETRY_SECONDS)
                    self._final_reply_manager.activate(
                        event_id, event, self._tracker, quiet,
                        completion=completion_enabled)
                # 先保存原始通知并标记状态机已推进，再进合并器。
                # 合并器抛异常时，重放只续做合并/入队，不重复喂 tracker。
                outbox[event_id] = {
                    "hits": hits,
                    "notices": notices,
                    "ready_notices": [],
                    "prepared": False,
                }
                if not stale and state != deps.event_state_fed:
                    remember_event(self, event_id, deps.event_state_fed, max_items=deps.event_dedup_max)
            effects = outbox[event_id]
            if not effects["prepared"]:
                stage = "merge"
                notices = list(effects["notices"])
                effects["ready_notices"] = (
                    self._merger.offer(notices, now) if notices else [])
                effects["prepared"] = True
            stage = "flush"
            flushed = flush_event_outbox(
                self, event_id, reviewer=reviewer, broadcaster=broadcaster,
                now=now, voice_on=voice_on, has_key=has_key,
                state_done=deps.event_state_done, dedup_max=deps.event_dedup_max,
                max_pending_pushes=deps.max_pending_pushes,
                reviewable=deps.reviewable, downgrade=deps.downgrade)
        except Exception as exc:
            if is_hook:
                self._hook_events_failed = getattr(self, "_hook_events_failed", 0) + 1
            # 单事件确定性异常不能卡住整条轮询，也不能静默丢事件。
            # 前两次保留批次重试；第三次隔离该事件并继续后续事件。
            count = failures.get(event_id, 0) + 1
            failures[event_id] = count
            failures.move_to_end(event_id)
            while len(failures) > deps.event_dedup_max:
                failures.popitem(last=False)
            self.logger.error(
                "观测事件处理失败（{} 阶段，第 {}/3 次，{}）：{}",
                stage, count, type(exc).__name__, event_id)
            if count >= 3:
                failures.pop(event_id, None)
                outbox.pop(event_id, None)
                remember_event(self, event_id, deps.event_state_done, max_items=deps.event_dedup_max)
                order.resolve(item)
                continue
            break
        failures.pop(event_id, None)
        if not flushed:
            break
        order.resolve(item)

    hook_received = int(getattr(self, "_hook_events_received", 0) or 0)
    if hook_received and now - float(getattr(self, "_hook_events_last_log", 0.0) or 0.0) >= 30.0:
        self.logger.info(
            "Hook 观测诊断：收到=%d 处理=%d 过期=%d 重复=%d 失败=%d",
            hook_received,
            int(getattr(self, "_hook_events_processed", 0) or 0),
            int(getattr(self, "_hook_events_stale", 0) or 0),
            int(getattr(self, "_hook_events_deduped", 0) or 0),
            int(getattr(self, "_hook_events_failed", 0) or 0),
        )
        self._hook_events_last_log = now

    if stale_count:
        self.logger.warning(
            "隔离 {} 条晚于全局事件水位的旧事件（来源：{}）；"
            "规则播报保留，状态机不重放",
            stale_count, ",".join(sorted(stale_sources)) or "unknown")
    global_notices: list[Notice] = []
    try:
        blocked = self._approval_blocked_sessions() | order.pending_sessions()
    except Exception as exc:  # noqa: BLE001 - approval snapshot must not suppress tick
        self.logger.error("审批阻塞快照失败（{}），本轮继续", type(exc).__name__)
        blocked = order.pending_sessions()
    try:
        dropped = self._tracker.release_gate(self._released_gate_sessions(blocked))
        for (agent, session), count in sorted(dropped.items()):
            self.logger.info(
                "审批结束后作废 {} 个未闭环动作：{} 会话 {}"
                "（工具没跑成，等不到结果，不报未回包）",
                count, agent, session or "无")
    except Exception as exc:  # noqa: BLE001 - one phase must not suppress the rest
        self.logger.error("审批闸门结算失败（{}），本轮继续", type(exc).__name__)
    quiet = (self._tracker_cfg.completion_quiet_seconds
             if self._tracker_cfg is not None
             else DEFAULT_CONFIG.completion_quiet_seconds)
    # 摘要必须先于 tracker.tick：到 due / deadline 时，manager 要么提交模型，
    # 要么把状态落成 failed；否则 tick 会先发通用保底，摘要失败说明永远赶不上。
    try:
        global_notices.extend(self._final_reply_manager.poll(
            now, self._tracker, enabled=final_reply_enabled,
            quiet_seconds=quiet,
            connection=deps.resolve_model_config(config) if final_reply_enabled else {},
            pool=self._advice_pool))
    except Exception as exc:  # noqa: BLE001 - interpretation must never stop polling
        self.logger.error("最终回复解读轮询失败（{}），本轮继续", type(exc).__name__)
    try:
        global_notices.extend(self._tracker.tick(deps.time.time(), blocked))
    except Exception as exc:  # noqa: BLE001 - tick poison must not stop delivery
        self.logger.error("进度状态机 tick 失败（{}），本轮继续", type(exc).__name__)
    try:
        global_notices = self._merger.offer(global_notices, now)
    except Exception as exc:  # noqa: BLE001 - merger poison must not stop delivery
        self.logger.error("通知合并失败（{}），本轮继续", type(exc).__name__)

    self._pending_pushes = _prune_pending_jobs(self._pending_pushes, now)
    jobs: list[Callable[[], str]] = list(self._pending_pushes)
    self._pending_pushes = []
    for hit in self._drain_review_survivors():
        jobs.append(_PushJob(
            partial(broadcaster.broadcast, hit, already_coalesced=True), now))
    global_notices.sort(key=lambda notice: 0 if notice.role in {
        ROLE_BOUNDARY, ROLE_WAITING} else 1)
    for notice in global_notices:
        jobs.append(_NoticeJob(
            self, notice, created_at=now, voice_on=voice_on, has_key=has_key))
    jobs.sort(key=self._job_sort_key)

    # 下游规则、状态机与播报队列都已完成；此刻才提交各源水位。
    for name, batch in batches:
        if not order.batch_complete(batch):
            continue
        try:
            batch.commit()
        except Exception as exc:
            self.logger.warning(
                "观测源水位提交失败（{}），下轮允许重放：{}",
                type(exc).__name__, exc)
        else:
            pending_batches.pop(name, None)
            order.forget_batch(batch)

    outcomes: list[str] = []
    for job in jobs:
        if len(outcomes) >= deps.max_broadcast_per_tick:
            break
        outcomes.append(job())

    overflow_jobs = jobs[len(outcomes):]
    if overflow_jobs:
        self._pending_pushes = self._trim_pending_overflow(overflow_jobs)
        self.logger.info("本轮推送已达上限 {} 条，余下 {} 条下一轮接着发",
                         deps.max_broadcast_per_tick, len(self._pending_pushes))

    self._maybe_submit_review(reviewer)
    return outcomes
