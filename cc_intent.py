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


def _read_intent(transcript_path: str, max_chars: int) -> dict[str, str] | None:
    path = Path(transcript_path)
    with path.open("rb") as handle:
        handle.seek(0, 2)
        size = handle.tell()
        start = max(0, size - TAIL_BYTES)
        handle.seek(start)
        data = handle.read(TAIL_BYTES)
    if start:
        # 尾部可能从一行中间开始；第一段不完整，直接丢掉。
        data = data.partition(b"\n")[2]
    lines = data.decode("utf-8", errors="replace").splitlines()

    user_task = ""
    agent_lead = ""
    tool_seen = False
    for raw in reversed(lines):
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(line, dict) or line.get("isMeta") or line.get("isSidechain"):
            continue
        kind = line.get("type")
        if kind == "user" and not user_task:
            user_task = _user_text(line)
        elif kind == "assistant":
            message = line.get("message")
            if not isinstance(message, dict):
                continue
            for block in reversed(_content_blocks(message.get("content"))):
                block_type = block.get("type")
                if block_type == "tool_use":
                    tool_seen = True
                    continue
                if block_type == "text" and tool_seen and not agent_lead:
                    agent_lead = str(block.get("text") or "").strip()
        if user_task and agent_lead:
            break
    if not user_task and not agent_lead:
        return None
    return {
        "user_task": _clip(user_task, max_chars),
        "agent_lead": _clip(agent_lead, max_chars),
    }


def read_cc_intent(transcript_path: str, max_chars: int = 500,
                   *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> dict[str, str] | None:
    """返回 ``{"user_task": …, "agent_lead": …}``；任何失败返回 ``None``。

    读取放在守护线程里并限时等待，避免异常路径或网络盘卡住审批入口。
    日志只记错误类型，不记录路径或任何对话内容。
    """
    if not transcript_path or max_chars < 1:
        return None
    result: queue.Queue[dict[str, str] | None] = queue.Queue(maxsize=1)

    def worker() -> None:
        try:
            result.put(_read_intent(str(transcript_path), max_chars))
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
