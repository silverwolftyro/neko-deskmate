"""Single authority for observation workspace policy."""
from __future__ import annotations

import re

_RELEASE_STAGING_PART = re.compile(r"^agent_deskmate_release_.+$", re.I)


def is_release_staging_name(name: str) -> bool:
    """Match real directory names and Claude's hyphen-encoded project names."""
    text = str(name or "").strip().lower().replace("-", "_")
    return "agent_deskmate_release_" in text or text.startswith("staging_0.6.")


def is_release_staging_path(path: str) -> bool:
    """Return True only for our release-staging path segments, not user projects."""
    text = str(path or "").strip().replace("\\", "/")
    if not text:
        return False
    parts = [part for part in text.split("/") if part]
    if any(_RELEASE_STAGING_PART.fullmatch(part) for part in parts):
        return True
    return any(is_release_staging_name(part) for part in parts)


def should_observe_workspace(path: str, *, event_id: str = "",
                             real_hook: bool = False) -> bool:
    """Real Hook events are always observable; transcript ghosts stay filtered."""
    if real_hook or str(event_id or "").startswith("claude-code:hook:"):
        return True
    return not is_release_staging_path(path)
