"""Observation mutable-state reset.

The plugin entry point resolves constructors and container factories per call.
This module preserves the reset field inventory and does not touch approval,
input-control, or security-alert services.
"""

from __future__ import annotations

import queue
import threading
from collections import OrderedDict, deque
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Callable

from .adapters import PollBatch
from .event_order import EventOrderBuffer
from .rules import RuleHit
from .tracker import TrackerConfig

AGENT_EVENT_QUEUE_MAX = 4096


@dataclass(frozen=True, slots=True)
class WatchStateDeps:
    """Entry-point globals resolved once per watch-state reset."""

    progress_tracker: Callable[[], Any]
    final_reply_manager: Callable[[Any], Any]
    notice_merger: Callable[[], Any]
    gated_failure_log: Callable[[], Any]
    queue_module: Any
    ordered_dict_factory: Callable[[], Any]
    deque_factory: Callable[..., Any]
    notice_merge_seconds: float
    review_log_limit: int


def reset_watch_state(host: Any, deps: WatchStateDeps) -> None:
    """观测层的可变状态归零。``__init__`` 与配置变更都走这里。

    **必须在 ``__init__`` 里就调**：watch_tick 是 3 秒 timer，
    它不等配置变更就可能跑第一轮。少建一个字段的后果不是
    "某个功能没有"，而是那一轮整个抛异常、播报全停——
    而这种故障在日志里只是一行 AttributeError，极容易被忽略。
    """
    # 压在合并器手里的通知：重载/改配置时会被丢掉。**必须留一行**——
    # 这个项目的硬规矩是"一条都不许丢"，而这里是唯一一个会丢的地方
    # （跨批次合并的代价）。不记这一行，用户少了通知却查不到原因。
    held = getattr(host, "_merger", None)
    if held is not None and len(held):
        host.logger.warning(
            "重载时丢弃 {} 条压在合并窗口里的通知（最晚晚 {}s，"
            "跨批次合并的代价）", len(held),
            getattr(host, "_merge_window", deps.notice_merge_seconds))
    pending_events = getattr(host, "_event_outbox", None)
    if pending_events:
        host.logger.warning(
            "重载时有 %d 个观测事件尚未完成播报入队，将随适配器重置丢弃",
            len(pending_events))
    # B11：在飞的一批审查。**它回来的结论没人接了**——queue 和 future
    # 都要重建。必须留一行：用户少看到几条播报，而这里是她唯一能查到
    # 原因的地方。方向上是 fail-closed（丢了），但范围只有 warn/notice，
    # 且窗口只有一次审查的时间（最坏 8 秒）。
    in_flight = getattr(host, "_review_future", None)
    if in_flight is not None and not in_flight.done():
        host.logger.warning(
            "重载时有一批 {} 条播报正在审查，其结论将无人接收"
            "（那几条不会补播）", len(getattr(host, "_review_queue", ()) or ()))
    host._watch_paths = None
    host._transcript_adapter = None
    host._gateway_adapter = None
    # Codex 的 rollout tail（2026-11-29 D 批）。**只覆盖三角色**——
    # `waiting` 拿不到，审批事件只在 app-server / stdin 中继里，rollout 不落。
    host._codex_adapter = None
    # opencode 的本地 SQLite（2026-11-29 F 批）。**第四源**，同样只读：
    # 库里的 credential / account 两张表是本机实测的明文凭据，适配器
    # 连那两张表都不进 SQL（隐私白名单由投毒测试钉着）。
    host._opencode_adapter = None
    host._broadcaster = None
    # B4：各观测源上一次报错的时间，用于限频（见 ``_poll_source``）。
    host._source_error_at: dict[str, float] = {}
    # B6：各观测源的真实就绪状态（见 ``_adapter_status``）。
    host._source_state: dict[str, str] = {}
    # C 批 §三：进度/出错状态机。**建在这里而不是 _ensure_watchers**：
    # 后者开头有 `if host._broadcaster is not None: return` 的缓存早退，
    # 塞在它后半段的初始化会被缓存路径整条绕过，第一次 poll 就 AttributeError。
    host._tracker = deps.progress_tracker()
    host._tracker_cfg: TrackerConfig | None = None
    # 最终回复只在内存中短暂停留；重载 / 配置变更全部丢弃。
    host._final_reply_manager = deps.final_reply_manager(host.logger)
    # SessionEnd 来自 HTTP handler 线程；只在 poll 线程排空，避免跨线程改状态机。
    host._session_end_queue: queue.SimpleQueue = deps.queue_module.SimpleQueue()
    # Stop 来自 HTTP handler 线程；同样只在 poll 线程排空，避免跨线程改状态机。
    host._stop_queue: queue.SimpleQueue = deps.queue_module.SimpleQueue()
    # External harness sidecars post validated observation events here. Bound
    # the queue so a broken sidecar cannot grow plugin memory without limit.
    host._agent_event_queue: queue.Queue = deps.queue_module.Queue(
        maxsize=AGENT_EVENT_QUEUE_MAX)
    host._agent_event_lock = threading.Lock()
    host._agent_event_received = 0
    host._agent_event_dropped = 0
    host._agent_event_last_drop_log = 0.0
    host._agent_event_last_received_at = 0.0
    # Content-free Hook intake diagnostics. These counters never contain event
    # payloads, paths, session IDs, commands, or tool output.
    host._hook_events_received = 0
    host._hook_events_processed = 0
    host._hook_events_stale = 0
    host._hook_events_deduped = 0
    host._hook_events_failed = 0
    host._hook_events_last_log = 0.0
    # Uncommitted source batches stay cached while the global reorder buffer
    # holds any of their events; polling them again would only duplicate work.
    host._pending_source_batches: dict[str, PollBatch] = {}
    host._event_order: EventOrderBuffer | None = None
    # 本轮没发完的推送。**这个字段修的是一个已发布 bug**：0.3.2 在
    # 条数上限处直接 `return`，而适配器的 offset 在那之前已经推进过了，
    # 于是日志写"余下留待下一轮"、实际那条通知永久消失。
    # 规则层丢的就是一条删除播报——不可接受。
    host._pending_pushes: list[Callable[[], str]] = []
    # 水位事务性：事件 ID → 已喂状态机 / 输出已完成；outbox 最多保留
    # 一个被 pending 硬顶挡住的候选事件，重放时先续发，不重复喂 tracker。
    host._event_ledger: OrderedDict[str, int] = deps.ordered_dict_factory()
    host._event_outbox: dict[str, dict[str, Any]] = {}
    # P1c(b)：同目录通知的跨批次合并器。**建在这里**而不是 _ensure_watchers，
    # 理由同 _tracker——那条路有缓存早退，会被整条绕过。
    # 压在它手里的通知最晚晚一个窗口（默认 20s）发出；重载时会丢掉，
    # 见 _reset_watch_state 里那条 warning。
    host._merger = deps.notice_merger()
    host._merge_window = deps.notice_merge_seconds
    # P1c：闸门自己造成的失败登记簿。**建在这里**而不是 _ensure_watchers，
    # 理由同 _tracker——那条路有缓存早退，会被整条绕过。
    # 审批网关起不起来都不影响它（起不来时这本簿子永远是空的，
    # 等于"没有自伤失败"，正是没有审批时的正确表现）。
    host._gated = deps.gated_failure_log()
    # P1b：已经"释放"过的审批 request_id → 首次见到它的时刻。
    # 同一张卡只释放一次（snapshot 会留着已了结记录一小时）。
    # 审批网关起不起来都不影响它（起不来时这本账永远是空的）。
    host._gate_released: dict[str, float] = {}

    # ── B11：播报压制审查的状态 ──────────────────────────────────────
    # 三个容器分工是刻意的：
    #   _review_queue      本轮排队等送审的命中
    #   _review_future     正在飞的那一批（None = 闲着）
    #   _review_survivors  审查说"要播"的，等下一轮 tick 取走
    # **survivors 用 Queue 不用 list**：它由线程池写、tick 读，
    # 而 list 的 append/extend 虽然在 GIL 下不会撕裂，读的时候
    # 可能只看到一半——那会让一条播报凭空消失，而这种故障在日志里
    # 什么都不留。Queue 的锁是显式的。
    host._review_queue: list[RuleHit] = []
    host._review_future: Future | None = None
    host._review_survivors: queue.SimpleQueue = deps.queue_module.SimpleQueue()
    # 三个计数器只进日志与面板，用来回答"这东西花了多少 key"。
    host._review_submitted = 0
    host._review_suppressed = 0
    host._review_failed = 0
    # 实际问模型的遍数。**单独一个计数器**：它高说明模型在格式上很挣扎，
    # 是该换模型还是该简化 prompt 的直接依据；混在 failed 里看不出来。
    host._review_attempts = 0
    # B11 压掉了什么的**痕迹**。计数器只说"压掉几条"，不说压掉了什么——
    # 2026-11-26 真机：用户打开「日志」页看到"还没有记录。"，
    # 而插件刚刚静默吞了两条删除播报。压的时候静默是对的，
    # 静默到无迹可查就是另一回事了。
    # ``deque(maxlen=…)`` 自带淘汰，``append`` 原子，工作线程直接写不用加锁。
    host._review_log: deque[dict[str, Any]] = deps.deque_factory(maxlen=deps.review_log_limit)
    # 恢复/重载不继承旧播报队列与 Hub 流水，避免打开瞬间集中释放。
    host._recent_notices.clear()
    records = getattr(host, "_recent_notice_records", None)
    if records is not None:
        records.clear()
    host._last_auto_allow_notice_at = 0.0
    host._waiting_signature = None
    host._waiting_failed_at = 0.0
    card_open = getattr(host, "_hub_card_open", None)
    if card_open is None:
        card_open = host._hub_card_open = {}
    card_open.clear()
