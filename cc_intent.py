"""Claude Code 审批复核上下文的兼容入口。

实际读取与解析在 ``agent_intent.py``；本模块保留旧 API 与可 monkeypatch 的
``CLAUDE_ROOT``，避免破坏既有调用方和测试。
"""
from __future__ import annotations

from pathlib import Path

from .agent_intent import DEFAULT_TIMEOUT_SECONDS, TAIL_BYTES, read_agent_intent

CLAUDE_ROOT = Path.home() / ".claude"


def read_cc_intent(transcript_path: str, max_chars: int = 500, *,
                   tool_use_id: str = "", tool_name: str = "", command: str = "",
                   tool_input_digest: str = "",
                   timeout: float = DEFAULT_TIMEOUT_SECONDS,
                   reason_out: list[str] | None = None) -> dict[str, str] | None:
    return read_agent_intent(
        "claude-code", transcript_path, max_chars,
        tool_use_id=tool_use_id, tool_name=tool_name, command=command,
        tool_input_digest=tool_input_digest, timeout=timeout,
        claude_root=CLAUDE_ROOT, reason_out=reason_out,
    )


__all__ = ["CLAUDE_ROOT", "TAIL_BYTES", "read_cc_intent"]
