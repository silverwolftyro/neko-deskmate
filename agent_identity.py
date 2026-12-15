"""Shared Agent display names and user-visible attribution prefixes."""

from __future__ import annotations

from .events import AGENT_CLAUDE_CODE, AGENT_CODEX, AGENT_DSH

AGENT_DISPLAY_NAMES = {
    AGENT_CLAUDE_CODE: "Claude Code",
    AGENT_CODEX: "Codex",
    AGENT_DSH: "DSH",
}


def agent_display(agent: str) -> str:
    """Return a trustworthy display name; unknown ids remain visible as-is."""
    text = str(agent or "").strip()
    return AGENT_DISPLAY_NAMES.get(text) or text or "未知 Agent"


def with_agent_prefix(agent: str, text: str) -> str:
    """Prefix short or long user-visible text with exactly one Agent label."""
    value = str(text or "").strip()
    if not value:
        return value
    prefix = f"[{agent_display(agent)}]"
    if value.startswith(prefix):
        return value
    return f"{prefix} {value}"
