"""Single authority for approval transport paths, limits, and defaults."""
from __future__ import annotations

HOOKS_DEFAULT_PORT = 48921
HOOK_TIMEOUT_SECONDS = 600
DEFAULT_TIMEOUT_SECONDS = 570.0
DEFAULT_RETENTION_SECONDS = 3600.0

HOOK_PATH = "/hook/permission"
SESSION_END_PATH = "/hook/session-end"
STOP_PATH = "/hook/stop"
AGENT_EVENT_PATH = "/hook/agent-event"
INPUT_PRE_PATH = "/hook/input-guard/pre"
INPUT_SKILL_PATH = "/hook/input-guard/skill"
INPUT_POST_PATH = "/hook/input-guard/post"
INPUT_PROMPT_PATH = "/hook/input-guard/prompt"
HEALTH_PATH = "/health"

MAX_BODY_BYTES = 256 * 1024
MAX_INFLIGHT = 32
