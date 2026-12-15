"""Single authority for session timing and waiting-state policy."""
from __future__ import annotations

IDLE_AFTER_SECONDS = 300.0
RECENT_ACTION_TTL_SECONDS = 120.0
DEFAULT_BACKGROUND_SILENCE_SECONDS = 1800.0

BLOCKING_WAITING_KINDS = frozenset({"plan_review", "question", "approval"})
INTERACTIVE_WAITING_KINDS = frozenset({"plan_review", "question"})
INPUT_WAITING_KIND = "input"
