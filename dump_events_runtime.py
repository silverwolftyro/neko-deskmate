"""Recent event export runtime.

The plugin entry point keeps the plugin entry decorator and resolves observation
configuration helpers per call.  This function only reads each source once,
merges and trims events, and serializes them; it never advances watermarks,
writes tracker state, or sends notices.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .events import UnifiedEvent


@dataclass(frozen=True, slots=True)
class DumpEventsDeps:
    """Entry-point globals resolved once per recent event export."""

    watch_section: Callable[[dict[str, Any]], dict[str, Any]]
    expand: Callable[[Any], Any]
    asyncio: Any
    dump_events_reply: Callable[..., Any]


async def dump_events(host: Any, count: int, deps: DumpEventsDeps):
    """一次性读两个观测源，返回最近 ``count`` 条统一事件。

    刻意不做增量：这是给人确认"解析对不对劲"的入口，不是常驻轮询。
    常驻轮询（M0-lite-4）用适配器的 offset / rowid 水位。
    """
    count = max(1, min(int(count), 100))
    config = await host._plugin_config()
    section = deps.watch_section(config)
    sources: dict[str, str] = {}
    events: list[UnifiedEvent] = []

    projects_dir = deps.expand(section.get("claude_projects_dir"))
    if projects_dir is not None and projects_dir.is_dir():
        events.extend(await deps.asyncio.to_thread(
            host._recent_transcript_events, projects_dir, count))
        sources["claude_code_transcript"] = str(projects_dir)
    else:
        sources["claude_code_transcript"] = "未配置或目录不存在"

    db_path = deps.expand(section.get("cc_switch_db"))
    if db_path is not None and db_path.is_file():
        events.extend(await deps.asyncio.to_thread(
            host._recent_gateway_events, db_path, count))
        sources["gateway_metadata"] = str(db_path)
    else:
        sources["gateway_metadata"] = "未配置或文件不存在"

    trimmed = events[-count:]
    host.logger.info(
        "dump_events：读到的源 transcript={} gateway={}，解析 {} 条，返回 {} 条",
        sources.get("claude_code_transcript", "?"),
        sources.get("gateway_metadata", "?"),
        len(events), len(trimmed),
    )
    return deps.dump_events_reply(
        count=len(trimmed),
        events=[e.model_dump() for e in trimmed],
        sources=sources,
    )
