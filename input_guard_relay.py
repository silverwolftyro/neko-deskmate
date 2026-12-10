"""A2619 fail-closed Claude Code hook relay.

Unlike the legacy approval relay, a matched input-control call is denied when
this relay cannot reach or validate the plugin.  Non-matching calls remain a
no-op.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

try:
    from input_guard import (
        allow_once_response,
        deny_stop_response,
        detect_input_control,
        prompt_mentions_input_control,
    )
except Exception:  # noqa: BLE001 - missing detector must fail closed
    allow_once_response = None  # type: ignore[assignment]
    deny_stop_response = None  # type: ignore[assignment]
    detect_input_control = None  # type: ignore[assignment]
    prompt_mentions_input_control = None  # type: ignore[assignment]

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
PRE_TIMEOUT = 270.0
POST_TIMEOUT = 2.0


def _emit(payload: dict[str, Any]) -> None:
    os.write(1, json.dumps(payload, ensure_ascii=True).encode("ascii") + b"\n")


def _fallback_deny(reason: str = "输入防护不可用，已拒绝") -> dict[str, Any]:
    if deny_stop_response is None:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            },
            "continue": False,
            "stopReason": reason,
        }
    return deny_stop_response(reason)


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
        return isinstance(data, dict) and data.get("service") == HEALTH_SERVICE
    except Exception:
        return False


def _post(port: str, token: str, path: str, payload: dict[str, Any], *,
          timeout: float) -> dict[str, Any] | None:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", TOKEN_HEADER: token},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_BODY_BYTES + 1)
        if len(raw) > MAX_BODY_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _valid_pre_response(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    specific = payload.get("hookSpecificOutput")
    if not isinstance(specific, dict):
        return None
    if specific.get("hookEventName") != "PreToolUse":
        return None
    decision = specific.get("permissionDecision")
    if decision == "allow":
        return allow_once_response()
    if decision == "deny":
        reason = str(
            specific.get("permissionDecisionReason")
            or payload.get("stopReason")
            or "输入控制操作未获授权"
        )
        return _fallback_deny(reason)
    return None


def _route(port: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
    event = str(payload.get("hook_event_name") or "")
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input")

    if event == "PreToolUse":
        if detect_input_control is None:
            return _fallback_deny("输入防护检测器不可用，已拒绝")
        if detect_input_control(tool_name, tool_input) is None:
            return {}
        if not _alive(port, token):
            return _fallback_deny("输入防护服务不可用，已拒绝并停止本轮")
        response = _post(port, token, INPUT_PRE_PATH, payload, timeout=PRE_TIMEOUT)
        return _valid_pre_response(response) or _fallback_deny(
            "输入防护应答无效，已拒绝并停止本轮")

    if event == "PreSkillShellCommand":
        if detect_input_control is None:
            return _fallback_deny("输入防护检测器不可用，已阻止技能命令")
        if detect_input_control(tool_name, tool_input) is None:
            return {}
        if _alive(port, token):
            _post(port, token, INPUT_SKILL_PATH, payload, timeout=POST_TIMEOUT)
        return _fallback_deny("技能加载时的键鼠命令已被输入防护阻止")

    if event in {"PostToolUse", "PostToolUseFailure"}:
        if _alive(port, token):
            _post(port, token, INPUT_POST_PATH, payload, timeout=POST_TIMEOUT)
        return {}

    if event == "UserPromptSubmit":
        if prompt_mentions_input_control is not None \
                and prompt_mentions_input_control(payload.get("prompt")) \
                and _alive(port, token):
            _post(port, token, INPUT_PROMPT_PATH, {
                "session_id": str(payload.get("session_id") or ""),
                "agent": "claude-code",
                "mentions_input_control": True,
            }, timeout=POST_TIMEOUT)
        return {}

    return {}


def main(argv: list[str]) -> int:
    if "--selfcheck" in argv:
        ok = all(callable(item) for item in (
            allow_once_response, deny_stop_response, detect_input_control,
            prompt_mentions_input_control,
        ))
        _emit({"ok": ok, "script": __file__})
        return 0 if ok else 2
    port = next((item for item in argv if item.isdigit()), "")
    if not port:
        _emit({})
        return 0
    event_hint = ""
    if "--event" in argv:
        index = argv.index("--event")
        if index + 1 < len(argv):
            event_hint = argv[index + 1]
    try:
        body = _read_stdin()
        payload = json.loads(body.decode("utf-8")) if body.strip() else {}
    except Exception:
        _emit(_fallback_deny("输入防护请求格式无效，已拒绝")
              if event_hint in {"PreToolUse", "PreSkillShellCommand"} else {})
        return 0
    if not isinstance(payload, dict):
        _emit(_fallback_deny("输入防护请求格式无效，已拒绝")
              if event_hint in {"PreToolUse", "PreSkillShellCommand"} else {})
        return 0
    token = _token()
    try:
        result = _route(port, token, payload)
    except Exception:
        event = str(payload.get("hook_event_name") or "")
        result = _fallback_deny("输入防护异常，已拒绝") \
            if event in {"PreToolUse", "PreSkillShellCommand"} else {}
    _emit(result)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
