"""Claude Code 审批复核上下文的兼容入口。

实际读取与解析在 ``agent_intent.py``；本模块保留旧 API 与可 monkeypatch 的
``CLAUDE_ROOT``，避免破坏既有调用方和测试。
"""
from __future__ import annotations

from pathlib import Path

from .agent_intent import DEFAULT_TIMEOUT_SECONDS, TAIL_BYTES, read_agent_intent

CLAUDE_ROOT = Path.home() / ".claude"


def read_cc_intent(transcript_path: str, max_chars: int = 500, *,
                   tool_use_id: str = "", command: str = "",
                   timeout: float = DEFAULT_TIMEOUT_SECONDS) -> dict[str, str] | None:
    return read_agent_intent(
        "claude-code", transcript_path, max_chars,
        tool_use_id=tool_use_id, command=command, timeout=timeout,
        claude_root=CLAUDE_ROOT,
    )


__all__ = ["CLAUDE_ROOT", "TAIL_BYTES", "read_cc_intent"]
