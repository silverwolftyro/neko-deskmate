"""Pending completion persistence and restoration.

The plugin entry point resolves storage, JSON, and transcript-enumeration helpers
per call.  This module only reads/writes the plugin data file and compares
transcript mtimes; it never reads transcript content or pushes notices.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

_COMPLETION_RESTORE_MAX_AGE_SECONDS = 600.0
_COMPLETION_RESTORE_MAX_FUTURE_SKEW_SECONDS = 60.0


@dataclass(frozen=True, slots=True)
class CompletionStoreDeps:
    """Entry-point globals resolved once per completion store operation."""

    pending_completions_filename: str
    atomic_write_json: Callable[[Any, Any], None]
    json: Any
    expand: Callable[[Any], Any]
    watch_section: Callable[[dict[str, Any]], dict[str, Any]]
    iter_transcript_files: Callable[[Any], Any]
    time: Any


def persist_pending_completions(host: Any, deps: CompletionStoreDeps) -> None:
    """重载/改配置前暂存尚未播出的完成确认，避免 30 秒窗口被重置吞掉。"""
    tracker = getattr(host, "_tracker", None)
    if tracker is None:
        return
    try:
        items = tracker.pending_completions()
        deps.atomic_write_json(
            host.data_path(deps.pending_completions_filename),
            {"version": 1, "items": items},
        )
    except Exception as exc:  # noqa: BLE001 —— 暂存失败不能阻断关闭/重载
        host.logger.warning("暂存待完成播报失败（{}）", type(exc).__name__)


def restore_pending_completions(host: Any, config: dict[str, Any], deps: CompletionStoreDeps) -> None:
    """启动后恢复安全完成摘要；转录已更新则放弃，避免补播过时结论。"""
    try:
        path = host.data_path(deps.pending_completions_filename)
        if not path.exists():
            return
        payload = deps.json.loads(path.read_text(encoding="utf-8"))
        items = payload.get("items", []) if isinstance(payload, dict) else []
        if not isinstance(items, list):
            items = []
        if not items:
            return
    except (OSError, ValueError, AttributeError) as exc:
        host.logger.warning("读取待完成播报暂存失败（{}）", type(exc).__name__)
        return

    projects_dir = deps.expand(deps.watch_section(config).get("claude_projects_dir"))
    mtimes: dict[str, float] = {}
    if projects_dir is not None and projects_dir.is_dir():
        try:
            mtimes = {item.stem: item.stat().st_mtime
                      for item in deps.iter_transcript_files(projects_dir)}
        except OSError as exc:
            host.logger.warning("核对转录时间失败（{}），本轮不恢复完成播报",
                                type(exc).__name__)
            mtimes = {}
    now = deps.time.time()
    restored = 0
    for record in items:
        if not isinstance(record, dict) or record.get("agent") != "claude-code":
            continue
        try:
            due_at = float(record["due_at"])
            session = str(record["session"])
        except (KeyError, TypeError, ValueError):
            continue
        # Replay recent completions, but tolerate only a small future clock skew.
        # The asymmetric windows are intentional: old completions go stale, while
        # a near-future due_at can be caused by clock adjustment across reload.
        if now - due_at > _COMPLETION_RESTORE_MAX_AGE_SECONDS:
            continue
        if due_at > now + _COMPLETION_RESTORE_MAX_FUTURE_SKEW_SECONDS:
            continue
        mtime = mtimes.get(session)
        if mtime is None or mtime > due_at + 5:
            continue
        if host._tracker.restore_completion(record):
            restored += 1
    # 无论恢复还是放弃，清空暂存，避免下次启动重复补播。
    try:
        deps.atomic_write_json(path, {"version": 1, "items": []})
    except Exception as exc:  # noqa: BLE001
        host.logger.warning("清理待完成播报暂存失败（{}）", type(exc).__name__)
    if restored:
        host.logger.info("已恢复 {} 条重载前的完成确认", restored)
