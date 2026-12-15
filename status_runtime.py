"""Plugin status aggregation runtime.

The plugin entry point keeps the plugin entry decorator and resolves time,
fingerprint, and schema helpers per call.  This function only aggregates state;
it never polls observation sources, reads transcripts, or mutates state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class StatusDeps:
    """Entry-point globals resolved once per status request."""

    time: Any
    asyncio: Any
    code_fingerprint: Callable[[Any], Any]
    source: str
    stage: str
    status_reply: Callable[..., Any]


async def build_status(host: Any, deps: StatusDeps):
    """返回插件自身状态；不观测任何 Agent。

    注意：这个入口本身不观测——观测在 ``watch_tick`` 的 3 秒 timer 里跑。
    这句话容易读反，所以 i18n 文案里刻意写清了"观测在后台轮询中"。
    """
    uptime = round(deps.time.time() - host._started_at, 1) if host._started_at is not None else None
    build = await deps.asyncio.to_thread(deps.code_fingerprint, host.plugin_dir)
    hook = await deps.asyncio.to_thread(host._hook_status)
    return deps.status_reply(
        status="running" if host._started_at is not None else "stopped",
        plugin_id=host.plugin_id,
        source=deps.source,
        stage=deps.stage,
        uptime_sec=uptime,
        adapters=host._adapter_status(),
        external_events=host._external_event_status(),
        approval=host._approval.stats() if host._approval is not None else {"running": 0},
        authorization=(host._approval.authorization_snapshot()
                       if host._approval is not None else None),
        build=build,
        hook=hook,
        model=host._model_status(),
    )
