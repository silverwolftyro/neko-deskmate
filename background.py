"""Claude Stop hook 的后台任务快照。

只保留结构化状态与数量，不保留任务描述、命令、prompt 或最终回复。
``Stop`` 的两个数组必须同时存在且都是列表才能判断 clear；缺字段、旧版本
或类型异常都是 unknown，不能当成“没有后台任务”。
"""
from __future__ import annotations

from typing import Any

BACKGROUND_UNOBSERVED = "unobserved"
BACKGROUND_ACTIVE = "active"
BACKGROUND_SCHEDULED = "scheduled"
BACKGROUND_CLEAR = "clear"
BACKGROUND_UNKNOWN = "unknown"
BACKGROUND_STATUSES = frozenset({
    BACKGROUND_UNOBSERVED, BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED,
    BACKGROUND_CLEAR, BACKGROUND_UNKNOWN,
})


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
