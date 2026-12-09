"""Claude Code 转录 tail 适配器。

数据源：``~/.claude/projects/**/*.jsonl``（一行一条 JSON 记录）。
实测结构（2026-11-21）：17 种记录类型，我们只取三种信号，见 ``events.py`` 模块文档。

三个实现要点：
- **按字节 offset 增量读**，不是每次全量重读。转录文件会涨到数 MB。
- **只消费完整的行**：结尾残行留给下一次，否则半行 JSON 会被当成坏数据丢掉，
  而下一次从残行中间开始读，整行就永远对不上了。
- **单个文件读失败只跳过它**：宁可少读一个文件，也不能让异常冒出 ``poll()``
  ——那会把本轮已经前移 offset 的几个文件的事件一起吞掉。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from ..events import UnifiedEvent, parse_transcript_line_with_text
from .file_window import (
    FileWindow,
    event_timestamp,
    iter_file_snapshots,
    prune_missing_file_state,
    sort_events_chronologically,
)

# 单轮最多读 1 MiB，避免巨型转录/rollout 一次读入内存。
JSONL_READ_MAX_BYTES = 1024 * 1024


def iter_transcript_files(projects_dir: Any) -> list[Path]:
    """列出转录目录下所有 ``*.jsonl``，按修改时间从新到旧。"""
    return [item.path for item in iter_file_snapshots(projects_dir, "*.jsonl")]


def read_new_transcript_events(
        path: Any, offset: int = 0, *, include_final_text: bool = False,
        final_replies: dict[str, str] | None = None) -> tuple[list[UnifiedEvent], int]:
    """从 ``offset`` 字节处读一个新片段，返回 ``(事件, 新 offset)``。

    文件被截断或轮转（``size < offset``）时从头读，避免卡死在旧位置。
    """
    file_path = Path(path)
    if not file_path.is_file():
        return [], 0

    size = file_path.stat().st_size
    if offset > size:
        offset = 0

    # 必须按字节读：文本模式在 Windows 上会把 \r\n 归一成 \n，
    # 于是「读到的字符数」和「文件字节数」对不上，offset 每次都漂一截，
    # 几轮之后就从半行中间开始读，整行永远对不上。
    with file_path.open("rb") as handle:
        handle.seek(offset)
        chunk = handle.read(JSONL_READ_MAX_BYTES)
        newline = chunk.rfind(b"\n")
        if newline == -1:
            if len(chunk) < JSONL_READ_MAX_BYTES:
                return [], offset
            # 超大单行：分块扫到下一个换行再整体丢弃。不能只推进一个 chunk，
            # 否则下一轮会把合法行的前半段误当成超大行继续吞掉。
            skipped = len(chunk)
            while True:
                more = handle.read(65536)
                if not more:
                    return [], offset + skipped
                start = offset + skipped
                skipped += len(more)
                found = more.find(b"\n")
                if found >= 0:
                    return [], start + found + 1

    consumed = offset + newline + 1
    events: list[UnifiedEvent] = []
    line_start = offset
    for raw in chunk[:newline].split(b"\n"):
        parsed, final_texts = parse_transcript_line_with_text(
            raw.decode("utf-8", errors="replace"), with_event_ids=True,
            include_final_text=include_final_text)
        for event_index, event in enumerate(parsed):
            if not event.event_id:
                event = event.model_copy(update={
                    "event_id": (
                        f"claude-code:{file_path}:{line_start}:{event_index}"
                    ),
                })
            final_text = final_texts.get(event_index)
            if final_text and final_replies is not None:
                final_replies[event.event_id] = final_text
            events.append(event)
        line_start += len(raw) + 1
    return events, consumed


class _StderrLogger:
    """SDK logger 取不到时的退路，直接写 stderr。

    只在宿主没装全 ``plugin.sdk`` 的半残状态下出现。**不能静默**：
    读取失败那一行是"少播了一条"的唯一痕迹，退成空壳等于把线索一起吞掉，
    那比这次修复要防的问题更难查。
    """

    __slots__ = ()

    def warning(self, message: str, *args: object, **kwargs: object) -> None:
        print("[agent_deskmate.adapters] " + str(message).format(*args),
              file=sys.stderr)


def _adapter_logger() -> Any:
    """取 SDK 的 adapter logger；取不到就退回 stderr 版。

    **延迟导入**：这个模块会被单独 import（测试、打包校验），那时
    ``plugin.sdk`` 不一定已经在 sys.path 上。占位符用 ``{}``（loguru 风格），
    与全仓其余日志一致——写成 ``%s`` 的话参数会被原样丢掉，痕迹就没了。
    """
    try:
        from plugin.sdk.shared.logging import get_adapter_logger
    except Exception:
        return _StderrLogger()
    return get_adapter_logger("claude_code")


class CwdCache:
    """会话级 cwd 缓存（B8）。

    **先说实测**：当前版本 Claude Code 的 ``assistant`` 记录**100% 带 cwd**
    （本机 28 个转录文件、5053 条 assistant 记录，0 条缺失）。
    任务书 B8 记的"该行 has_cwd = False"在现版本上复现不出来——
    那个 4612/9008 是**所有记录类型**的比例（``attachment``/``user``/
    ``ai-title`` 也占一半），而产生事件的只有 ``assistant`` 与 ``system``。

    所以这道缓存**不是当前的主路径，是兜底**：它保证"真出现缺 cwd 的记录时"
    有一个说得过去的答案，而不是每次都对的红字。留着它的理由很便宜——
    三十行纯内存状态，换掉的是"缺一条线索就升级成【严重】"这个行为。

    规则：同一会话里**首个带 cwd 的记录**记下来，后续缺 cwd 的记录沿用。
    跨会话不借（会话之间没有理由共享目录）；只在内存里，不落盘。

    这是**推断**，不是事实：会话中途 ``cd`` 过，沿用的就是旧目录。
    所以它只用来把"完全没线索"提升到"有一条线索"，
    真沿不到（整条会话都没出现过 cwd）时档位落 ``scope_unknown``
    并由播报文案明说，而不是继续冒充【严重】。

    已知边界：适配器首次见到文件时只记水位、不解析历史（否则会把几个月的
    转录全量倒进来播一遍），所以缓存从**第一次读到的记录**开始热。
    """

    def __init__(self) -> None:
        self._by_session: dict[str, str] = {}
        self._ts_by_session: dict[str, float] = {}

    def copy(self) -> "CwdCache":
        copied = CwdCache()
        copied._by_session = self._by_session.copy()
        copied._ts_by_session = self._ts_by_session.copy()
        return copied

    def remember(self, session: str, cwd: str | None, ts: float | None = None) -> None:
        """记下一条记录给出的 cwd。空值不记账；旧时间戳不能覆盖新目录。"""
        text = str(cwd or "").strip()
        if not session or not text:
            return
        if ts is not None and session in self._ts_by_session and ts < self._ts_by_session[session]:
            return
        self._by_session[session] = text
        if ts is not None:
            self._ts_by_session[session] = ts

    def fill(self, events: list[UnifiedEvent]) -> list[UnifiedEvent]:
        """按顺序给这批事件补 cwd，返回新列表（不改原对象）。

        顺序很重要：必须先见到带 cwd 的那条，后面的才有的沿用。
        调用方按文件顺序喂进来即可（适配器本来就是顺序读的）。
        """
        filled: list[UnifiedEvent] = []
        for event in events:
            self.remember(event.session, event.working_directory,
                          event_timestamp(event))
            if event.working_directory or not event.session:
                filled.append(event)
                continue
            inherited = self._by_session.get(event.session)
            if not inherited:
                filled.append(event)
                continue
            filled.append(event.model_copy(update={
                "working_directory": inherited,
            }))
        return filled


class ClaudeCodeAdapter:
    """一次会话一个 offset 的 tail 器。offset 存在内存里，重启后从末尾开始。

    B4：**启动时已存在**的文件从末尾开始（不把几个月历史倒进来播），
    **运行期新出现**的文件从 0 开始读——否则新会话的头几条事件
    （含第一次删除）会被"首次见到就当历史"整段吃掉。

    "跳过历史没有"记在 ``_initialized`` 里，**不拿 ``offset == 0`` 顶替**：
    空文件跳完 offset 仍是 0，会被下一轮误判成"还没跳过"，从此永久读不到。
    """

    def __init__(self, projects_dir: Any, logger: Any = None) -> None:
        self.projects_dir = Path(projects_dir)
        self._offsets: dict[str, int] = {}
        self._prefixes: dict[str, bytes] = {}
        self._mtimes: dict[str, int] = {}
        # B8：跨轮次记住每个会话的 cwd。放在适配器里而不是全局——
        # 它是"这一批观测源"的状态，跟 offset 一样重启即失效。
        self._cwd = CwdCache()
        self._file_window = FileWindow()
        # B4：构造时目录里已经有的文件。基线必须在这里记，不能等窗口
        # 第一次选中；否则构造后到首次选中之间追加的事件会被当成历史跳过。
        # ``_initialized`` 不能拿 offset == 0 代替：启动空文件跳完仍是 0。
        startup = iter_file_snapshots(self.projects_dir, "*.jsonl")
        self._initialized: set[str] = {str(item.path) for item in startup}
        for item in startup:
            key = str(item.path)
            self._offsets[key] = item.size
            self._mtimes[key] = item.mtime_ns
            self._prefixes[key] = self._prefix(item.path, min(item.size, 256))
        # 读取失败的痕迹。调用方（插件主类）可以不传，适配器自己兜一个
        # SDK adapter logger——这样单独 import 的场景（测试、打包校验）也有日志。
        self._logger = logger if logger is not None else _adapter_logger()
        # Set by the plugin each poll.  Default false keeps every direct adapter
        # caller from reading or retaining final reply text.
        self.capture_final_text = False

    def available(self) -> bool:
        return self.projects_dir.is_dir()

    @staticmethod
    def _prefix(path: Path, length: int) -> bytes:
        try:
            with path.open("rb") as handle:
                return handle.read(length)
        except OSError:
            return b""

    def poll(self, max_files: int = 20) -> list[UnifiedEvent]:
        """兼容旧调用方：读取后立即提交水位。"""
        batch = self.poll_batch(max_files)
        batch.commit()
        return batch.events

    def poll_batch(self, max_files: int = 20):
        """扫一遍转录文件，返回暂存批次；``commit()`` 后才推进水位。"""
        from . import PollBatch

        events: list[UnifiedEvent] = []
        final_replies: dict[str, str] = {}
        offsets = self._offsets.copy()
        prefixes = self._prefixes.copy()
        mtimes = self._mtimes.copy()
        initialized = self._initialized.copy()
        cwd = self._cwd.copy()
        window = self._file_window.copy()
        snapshots = iter_file_snapshots(self.projects_dir, "*.jsonl")
        prune_missing_file_state(
            set(offsets) | set(prefixes) | set(mtimes) | initialized,
            {str(item.path) for item in snapshots}, offsets=offsets,
            prefixes=prefixes, mtimes=mtimes, initialized=initialized)
        dirty = [
            item for item in snapshots
            if str(item.path) not in initialized
            or item.size != offsets.get(str(item.path), 0)
            or item.mtime_ns != mtimes.get(str(item.path))
        ]
        paths = window.select([item.path for item in dirty], max_files)
        by_path = {str(item.path): item for item in dirty}
        for path in paths:
            key = str(path)
            snapshot = by_path[key]
            old_offset = offsets.get(key)
            old_prefix = prefixes.get(key)
            old_mtime = mtimes.get(key)
            old_initialized = key in initialized
            # 每个文件单独兜。异常只回滚这个文件的暂存状态，其余文件照常读。
            try:
                offset = offsets.get(key, 0)
                if offset and key in prefixes:
                    current_prefix = self._prefix(path, min(offset, 256))
                    if current_prefix != prefixes[key]:
                        # 等长或更长的原地轮转：size 没有缩小，只能比文件头。
                        offset = 0
                        initialized.discard(key)
                new_events, new_offset = read_new_transcript_events(
                    path, offset, include_final_text=self.capture_final_text,
                    final_replies=final_replies)
                offsets[key] = new_offset
                mtimes[key] = snapshot.mtime_ns
                if new_offset:
                    prefixes[key] = self._prefix(path, min(new_offset, 256))
                events.extend(new_events)
            except OSError as exc:
                if old_offset is None:
                    offsets.pop(key, None)
                else:
                    offsets[key] = old_offset
                if old_prefix is None:
                    prefixes.pop(key, None)
                else:
                    prefixes[key] = old_prefix
                if old_mtime is None:
                    mtimes.pop(key, None)
                else:
                    mtimes[key] = old_mtime
                if old_initialized:
                    initialized.add(key)
                else:
                    initialized.discard(key)
                # 被删/被移走/被锁/权限不够都落到这儿。只跳过这一个，
                # 其余文件照常读。这一行是"少播了一条"的唯一痕迹。
                self._logger.warning(
                    "转录文件读取失败（{}），已跳过：{}", type(exc).__name__, exc)
        # 补 cwd 放在返回之前，但只改暂存副本；commit 前最终缓存不变。
        # 跨文件按事件时间排序，mtime 只用于发现文件，不代表事件先后。
        filled = cwd.fill(sort_events_chronologically(events))
        committed = False

        def commit() -> None:
            nonlocal committed
            if committed:
                return
            self._offsets = offsets
            self._prefixes = prefixes
            self._mtimes = mtimes
            self._initialized = initialized
            self._cwd = cwd
            self._file_window = window
            committed = True

        return PollBatch(filled, commit, final_replies=final_replies)
