"""Claude Code 审批复核的轻量对话上下文读取。

只使用 hook 载荷给出的 ``transcript_path``，只读文件尾部 256 KiB。
不猜目录、不读环境变量、不缓存、不写盘；任何失败都退化为 ``None``。
"""
from __future__ import annotations

import json
import logging
import queue
import threading
from pathlib import Path
from typing import Any

LOG = logging.getLogger(__name__)
TAIL_BYTES = 256 * 1024
DEFAULT_TIMEOUT_SECONDS = 1.0
CLAUDE_ROOT = Path.home() / ".claude"


def _clip(text: str, max_chars: int) -> str:
    value = str(text or "").strip()
    if len(value) <= max_chars:
        return value
    return value[: max_chars - 1] + "…"


def _content_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [block for block in content if isinstance(block, dict)]
    return []


def _user_text(line: dict[str, Any]) -> str:
    if line.get("isMeta") or line.get("isSidechain"):
        return ""
    message = line.get("message")
    if not isinstance(message, dict):
        return ""
    if message.get("isMeta") or message.get("isSidechain"):
        return ""
    parts: list[str] = []
    for block in _content_blocks(message.get("content")):
        if block.get("type") != "text":
            continue
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        lowered = text.lower()
        if "<system-reminder" in lowered or lowered.startswith("system:"):
            continue
        parts.append(text)
    return "\n".join(parts).strip()


def _assistant_blocks(line: dict[str, Any]) -> list[dict[str, Any]]:
    message = line.get("message")
    if line.get("type") != "assistant" or not isinstance(message, dict):
        return []
    return _content_blocks(message.get("content"))


def _tool_use_command(block: dict[str, Any]) -> str:
    tool_input = block.get("input")
    if not isinstance(tool_input, dict):
        return ""
    return str(tool_input.get("command") or "").strip()


def _pre_tool_text(line: dict[str, Any], tool_index: int) -> str:
    """只取同一条 assistant 消息中、目标 tool_use 之前的文本。"""
    parts: list[str] = []
    for block in _assistant_blocks(line)[:tool_index]:
        if block.get("type") != "text":
            continue
        text = str(block.get("text") or "").strip()
        lowered = text.lower()
        if text and "<system-reminder" not in lowered and not lowered.startswith("system:"):
            parts.append(text)
    return "\n".join(parts).strip()


def _latest_user_task(lines: list[dict[str, Any]]) -> str:
    for line in reversed(lines):
        if line.get("type") == "user":
            text = _user_text(line)
            if text:
                return text
    return ""


def _validated_transcript_path(transcript_path: str) -> Path | None:
    """只接受 `~/.claude` 内的 `.jsonl` 文件；解析符号链接后仍须在根内。"""
    try:
        root = CLAUDE_ROOT.resolve()
        path = Path(transcript_path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if path.suffix.lower() != ".jsonl" or not path.is_relative_to(root):
        return None
    return path if path.is_file() else None


def _read_intent(transcript_path: str, max_chars: int, *,
                 tool_use_id: str = "", command: str = "") -> dict[str, str] | None:
    path = _validated_transcript_path(transcript_path)
    if path is None:
        return None
    with path.open("rb") as handle:
        handle.seek(0, 2)
        size = handle.tell()
        start = max(0, size - TAIL_BYTES)
        handle.seek(start)
        data = handle.read(TAIL_BYTES)
    if start:
        # 尾部可能从一行中间开始；第一段不完整，直接丢掉。
        data = data.partition(b"\n")[2]
    lines: list[dict[str, Any]] = []
    for raw in data.decode("utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if (isinstance(line, dict) and not line.get("isMeta")
                and not line.get("isSidechain")):
            lines.append(line)

    # 最近一条 tool_result 是上一轮已经完成的边界。不能越过它去借更早
    # assistant 的说明，否则会把旧调用当成当前待审命令的任务依据。
    boundary = 0
    for index, line in enumerate(lines):
        message = line.get("message")
        if (line.get("type") == "user" and isinstance(message, dict)
                and any(block.get("type") == "tool_result"
                        for block in _content_blocks(message.get("content")))):
            boundary = index + 1
    # 当前调用只可能出现在最近 tool_result 之后；这里为空说明转录尚未
    # 落下当前 tool_use，不能拿边界之前的旧调用冒充。
    candidates = lines[boundary:]

    target: tuple[int, int] | None = None
    if tool_use_id:
        for line_index in range(len(candidates) - 1, -1, -1):
            for block_index, block in enumerate(_assistant_blocks(candidates[line_index])):
                if (block.get("type") == "tool_use"
                        and str(block.get("id") or "") == tool_use_id):
                    target = (boundary + line_index, block_index)
                    break
            if target:
                break
    elif command:
        for line_index in range(len(candidates) - 1, -1, -1):
            for block_index, block in enumerate(_assistant_blocks(candidates[line_index])):
                if (block.get("type") == "tool_use"
                        and _tool_use_command(block) == command.strip()):
                    target = (boundary + line_index, block_index)
                    break
            if target:
                break
    else:
        # 没有 hook id/命令时，只接受最近工具结果之前、最新 assistant 的
        # tool_use；同消息没有前置文本就留空，不再向更早消息借说明。
        for line_index in range(len(candidates) - 1, -1, -1):
            blocks = _assistant_blocks(candidates[line_index])
            tool_indices = [index for index, block in enumerate(blocks)
                            if block.get("type") == "tool_use"]
            if tool_indices:
                block_index = tool_indices[-1]
                if _pre_tool_text(candidates[line_index], block_index):
                    target = (boundary + line_index, block_index)
                    break

    user_task = _latest_user_task(lines[:target[0]] if target else lines)
    agent_lead = _pre_tool_text(lines[target[0]], target[1]) if target else ""
    if not user_task:
        return None
    return {
        "user_task": _clip(user_task, max_chars),
        "agent_lead": _clip(agent_lead, max_chars),
    }

def read_cc_intent(transcript_path: str, max_chars: int = 500, *,
                   tool_use_id: str = "", command: str = "",
                   timeout: float = DEFAULT_TIMEOUT_SECONDS) -> dict[str, str] | None:
    """返回 ``{"user_task": …, "agent_lead": …}``；任何失败返回 ``None``。

    读取放在守护线程里并限时等待，避免异常路径或网络盘卡住审批入口。
    日志只记错误类型，不记录路径或任何对话内容。
    """
    if not transcript_path or max_chars < 1:
        return None
    if _validated_transcript_path(transcript_path) is None:
        return None
    result: queue.Queue[dict[str, str] | None] = queue.Queue(maxsize=1)

    def worker() -> None:
        try:
            result.put(_read_intent(str(transcript_path), max_chars,
                                    tool_use_id=tool_use_id, command=command))
        except Exception as exc:  # noqa: BLE001  读取失败绝不能影响审批
            LOG.debug("read_cc_intent failed (%s)", type(exc).__name__)
            result.put(None)

    thread = threading.Thread(target=worker, name="cc-intent-read", daemon=True)
    thread.start()
    thread.join(max(0.0, float(timeout)))
    if thread.is_alive():
        LOG.debug("read_cc_intent timeout")
        return None
    try:
        return result.get_nowait()
    except queue.Empty:
        return None
