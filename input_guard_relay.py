"""Transport-only Claude Code input-observation relay.

The installed hook never classifies commands, prompts or tool calls. It checks
only framing, the plugin's authenticated health endpoint and a small event
allowlist, then forwards minimal observations to the plugin. Every exit path
returns an empty object: no allow/deny decision, timeout denial, local alert,
spooled alert or user-visible system message can originate in the hook.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path
from typing import Any

HEALTH_PATH = "/health"
INPUT_PRE_PATH = "/hook/input-guard/pre"
INPUT_SKILL_PATH = "/hook/input-guard/skill"
INPUT_POST_PATH = "/hook/input-guard/post"
INPUT_PROMPT_PATH = "/hook/input-guard/prompt"
HEALTH_SERVICE = "agent_deskmate"
TOKEN_FILENAME = ".agent_deskmate-relay-token"
TOKEN_HEADER = "X-Deskmate-Token"
MAX_BODY_BYTES = 8 * 1024 * 1024
HEALTH_TIMEOUT = 1.0
PRE_TIMEOUT = 3.0
POST_TIMEOUT = 2.0

_ROUTES = {
    "PreToolUse": (INPUT_PRE_PATH, PRE_TIMEOUT),
    "PreSkillShellCommand": (INPUT_SKILL_PATH, POST_TIMEOUT),
    "PostToolUse": (INPUT_POST_PATH, POST_TIMEOUT),
    "PostToolUseFailure": (INPUT_POST_PATH, POST_TIMEOUT),
    "UserPromptSubmit": (INPUT_PROMPT_PATH, POST_TIMEOUT),
}
_COMMON_FIELDS = (
    "agent", "session_id", "tool_use_id", "tool_name", "tool_input",
    "turn", "hook_event_name", "cwd",
)


def _emit(payload: dict[str, Any]) -> None:
    os.write(1, json.dumps(payload, ensure_ascii=True).encode("ascii") + b"\n")


def _read_stdin() -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = sys.stdin.buffer.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise ValueError("hook payload too large")
        chunks.append(chunk)
    return b"".join(chunks)


def _token() -> str:
    try:
        return Path(__file__).with_name(TOKEN_FILENAME).read_text(
            encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _alive(port: str, token: str) -> bool:
    if not token:
        return False
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{HEALTH_PATH}",
        headers={TOKEN_HEADER: token},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=HEALTH_TIMEOUT) as response:
            raw = response.read(64 * 1024)
        data = json.loads(raw.decode("utf-8"))
        return (
            isinstance(data, dict)
            and data.get("ok") is True
            and data.get("service") == HEALTH_SERVICE
        )
    except Exception:
        return False


def _post(port: str, token: str, path: str, payload: dict[str, Any], *,
          timeout: float) -> None:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", TOKEN_HEADER: token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read(64 * 1024)
    except Exception:
        # Observation loss is deliberately silent and never affects the tool.
        pass


def _observation(payload: dict[str, Any], event: str) -> dict[str, Any]:
    """Keep only fields needed by plugin-side filtering and state projection."""
    result = {key: payload[key] for key in _COMMON_FIELDS if key in payload}
    if event == "UserPromptSubmit":
        result["prompt"] = payload.get("prompt")
    return result


def _route(port: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Forward one allowed event; the return value is always an empty object."""
    event = str(payload.get("hook_event_name") or "")
    route = _ROUTES.get(event)
    if route is None or not _alive(port, token):
        return {}
    path, timeout = route
    _post(port, token, path, _observation(payload, event), timeout=timeout)
    return {}


def main(argv: list[str]) -> int:
    if "--selfcheck" in argv:
        _emit({"ok": True, "script": __file__, "transport_only": True})
        return 0
    port = next((item for item in argv if item.isdigit()), "")
    if not port:
        _emit({})
        return 0
    try:
        body = _read_stdin()
        payload = json.loads(body.decode("utf-8")) if body.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("hook payload must be an object")
        _route(port, _token(), payload)
    except Exception:
        # Malformed, oversized or unavailable input is still a silent abstention.
        pass
    _emit({})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
