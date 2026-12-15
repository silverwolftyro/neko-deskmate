"""Claude Stop hook 的后台任务快照。

只保留结构化状态与数量，不保留任务描述、命令、prompt 或最终回复。
``Stop`` 的两个数组必须同时存在且都是列表才能判断 clear；缺字段、旧版本
或类型异常都是 unknown，不能当成“没有后台任务”。
"""
from __future__ import annotations

from typing import Any

from .session_policy import DEFAULT_BACKGROUND_SILENCE_SECONDS

BACKGROUND_UNOBSERVED = "unobserved"
BACKGROUND_ACTIVE = "active"
BACKGROUND_SCHEDULED = "scheduled"
BACKGROUND_CLEAR = "clear"
BACKGROUND_UNKNOWN = "unknown"
BACKGROUND_STATUSES = frozenset({
    BACKGROUND_UNOBSERVED, BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED,
    BACKGROUND_CLEAR, BACKGROUND_UNKNOWN,
})
MAX_BACKGROUND_SILENCE_SECONDS = 86400.0


def normalize_background_silence(value: object) -> float:
    """后台状态静默上限；0 表示不标记超时，坏值退回 30 分钟。"""
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_BACKGROUND_SILENCE_SECONDS
    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        return DEFAULT_BACKGROUND_SILENCE_SECONDS
    return min(MAX_BACKGROUND_SILENCE_SECONDS, max(0.0, seconds))


def background_is_stale(status: str, observed_at: float, now: float,
                        silence_seconds: float) -> bool:
    """是否超过静默上限；只作展示与手动确认，不改变状态或放行完成。"""
    timeout = normalize_background_silence(silence_seconds)
    return bool(
        timeout > 0 and observed_at > 0 and now >= observed_at
        and now - observed_at >= timeout
        and status in {BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED,
                       BACKGROUND_UNKNOWN}
    )


def background_snapshot(payload: Any) -> tuple[str, int, int]:
    """返回 ``(status, background_count, cron_count)``。

    非空 ``background_tasks`` 证明有在飞任务；只有 cron 时表示会话在等定时
    唤醒。两个数组缺任意一个或类型不对时返回 unknown，计数仅供展示，不参与
    “是否已结束”的证明。
    """
    if not isinstance(payload, dict):
        return BACKGROUND_UNKNOWN, 0, 0
    tasks = payload.get("background_tasks")
    crons = payload.get("session_crons")
    if not isinstance(tasks, list) or not isinstance(crons, list):
        return BACKGROUND_UNKNOWN, 0, 0
    if tasks:
        return BACKGROUND_ACTIVE, len(tasks), len(crons)
    if crons:
        return BACKGROUND_SCHEDULED, 0, len(crons)
    return BACKGROUND_CLEAR, 0, 0
