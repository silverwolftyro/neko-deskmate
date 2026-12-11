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
from typing import Any, Callable

try:
    from input_guard import (
        allow_once_response,
        canonical_tool_input_digest,
        deny_stop_response,
        detect_input_control,
        prompt_mentions_input_control,
    )
except Exception:  # noqa: BLE001 - missing detector must fail closed
    allow_once_response = None  # type: ignore[assignment]
    canonical_tool_input_digest = None  # type: ignore[assignment]
    deny_stop_response = None  # type: ignore[assignment]
    detect_input_control = None  # type: ignore[assignment]
    prompt_mentions_input_control = None  # type: ignore[assignment]

try:
    from security_alert import (
        REASON_DETECTOR_UNAVAILABLE,
        REASON_GATEWAY_UNAVAILABLE,
        REASON_INVALID_PAYLOAD,
        REASON_INVALID_RESPONSE,
        REASON_LOCAL_ERROR,
        REASON_SKILL_BLOCKED,
        SECURITY_ALERT_PATH,
        SECURITY_ALERT_SPOOL_FILENAME,
        append_spool,
        build_relay_alert,
        summary_for,
    )
except Exception:  # noqa: BLE001 - alert loss must not disable detection
    REASON_DETECTOR_UNAVAILABLE = ""  # type: ignore[assignment]
    REASON_GATEWAY_UNAVAILABLE = ""  # type: ignore[assignment]
    REASON_INVALID_PAYLOAD = ""  # type: ignore[assignment]
    REASON_INVALID_RESPONSE = ""  # type: ignore[assignment]
    REASON_LOCAL_ERROR = ""  # type: ignore[assignment]
    REASON_SKILL_BLOCKED = ""  # type: ignore[assignment]
    SECURITY_ALERT_PATH = ""  # type: ignore[assignment]
    SECURITY_ALERT_SPOOL_FILENAME = ""  # type: ignore[assignment]
    append_spool = None  # type: ignore[assignment]
    build_relay_alert = None  # type: ignore[assignment]
    summary_for = None  # type: ignore[assignment]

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
REPORT_TIMEOUT = 0.5


def _emit(payload: dict[str, Any]) -> None:
    os.write(1, json.dumps(payload, ensure_ascii=True).encode("ascii") + b"\n")


def _stderr(message: str) -> None:
    try:
        os.write(2, (str(message) + "\n").encode("utf-8", errors="replace"))
    except OSError:
        pass


def _report_local_denial(
    port: str,
    token: str,
    payload: Any,
    reason_code: str,
    *,
    rule: str = "",
) -> str:
    """Best-effort safe alert delivery; never changes the deny decision."""

    if not callable(build_relay_alert) or not callable(append_spool):
        _stderr("[N.E.K.O 安全告警] 告警模块不可用；Hub 未收到，本地暂存也失败。")
        return "failed"
    source = payload if isinstance(payload, dict) else {}
    digest = ""
    if callable(canonical_tool_input_digest) and isinstance(source, dict):
        try:
            digest = canonical_tool_input_digest(source.get("tool_input"))
        except Exception:
            digest = ""
    try:
        alert = build_relay_alert(
            source, reason_code, rule=rule, input_digest=digest, delivery="direct")
    except Exception:
        _stderr("[N.E.K.O 安全告警] 告警元数据无效；Hub 未收到，本地暂存也失败。")
        return "failed"
    response = _post(
        port, token, SECURITY_ALERT_PATH, alert, timeout=REPORT_TIMEOUT)
    if isinstance(response, dict) and response.get("ok") is True:
        return "direct"
    alert["delivery"] = "spool"
    spool = Path(__file__).with_name(SECURITY_ALERT_SPOOL_FILENAME)
    if append_spool(spool, alert):
        summary = summary_for(alert) if callable(summary_for) else "安全告警"
        _stderr(f"[N.E.K.O 安全告警] Hub 未收到：{summary}。已本地暂存，恢复后将补报。")
        return "spooled"
    _stderr("[N.E.K.O 安全告警] Hub 未收到，本地暂存也失败；请检查同桌猫插件与数据目录。")
    return "failed"


def _local_deny(
    reason: str,
    reporter: Callable[[dict[str, Any], str, str], str] | None,
    payload: Any,
    reason_code: str,
    *,
    rule: str = "",
) -> dict[str, Any]:
    if reporter is None:
        return _fallback_deny(reason)
    status = reporter(payload, reason_code, rule)
    if status == "spooled":
        reason += "；安全告警未送达 Hub，已本地暂存"
    elif status == "failed":
        reason += "；安全告警未送达 Hub，本地暂存也失败"
    return _fallback_deny(reason)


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
    # An explicit empty object means the plugin is disabled and abstains;
    # Claude Code must keep its own native permission flow.
    if payload == {}:
        return {}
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


def _route(
    port: str,
    token: str,
    payload: dict[str, Any],
    *,
    report_local_denial: Callable[[dict[str, Any], str, str], str] | None = None,
) -> dict[str, Any]:
    event = str(payload.get("hook_event_name") or "")
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input")

    if event == "PreToolUse":
        if detect_input_control is None:
            return _local_deny(
                "输入防护检测器不可用，已拒绝", report_local_denial,
                payload, REASON_DETECTOR_UNAVAILABLE)
        if detect_input_control(tool_name, tool_input) is None:
            return {}
        if not _alive(port, token):
            return _local_deny(
                "输入防护服务不可用，已拒绝并停止本轮", report_local_denial,
                payload, REASON_GATEWAY_UNAVAILABLE)
        response = _post(port, token, INPUT_PRE_PATH, payload, timeout=PRE_TIMEOUT)
        valid = _valid_pre_response(response)
        if valid is not None:
            return valid
        return _local_deny(
            "输入防护应答无效，已拒绝并停止本轮", report_local_denial,
            payload, REASON_INVALID_RESPONSE)

    if event == "PreSkillShellCommand":
        if detect_input_control is None:
            return _local_deny(
                "输入防护检测器不可用，已阻止技能命令", report_local_denial,
                payload, REASON_DETECTOR_UNAVAILABLE)
        match = detect_input_control(tool_name, tool_input)
        if match is None:
            return {}
        if _alive(port, token):
            _post(port, token, INPUT_SKILL_PATH, payload, timeout=POST_TIMEOUT)
        return _local_deny(
            "技能加载时的键鼠命令已被输入防护阻止", report_local_denial,
            payload, REASON_SKILL_BLOCKED, rule=match.rule)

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


def _invalid_payload_result(port: str, token: str, event_hint: str) -> dict[str, Any]:
    if event_hint not in {"PreToolUse", "PreSkillShellCommand"}:
        return {}
    payload = {"hook_event_name": event_hint}
    status = _report_local_denial(port, token, payload, REASON_INVALID_PAYLOAD)
    reason = "输入防护请求格式无效，已拒绝"
    if status == "spooled":
        reason += "；安全告警未送达 Hub，已本地暂存"
    elif status == "failed":
        reason += "；安全告警未送达 Hub，本地暂存也失败"
    return _fallback_deny(reason)


def main(argv: list[str]) -> int:
    if "--selfcheck" in argv:
        ok = all(callable(item) for item in (
            allow_once_response, deny_stop_response, detect_input_control,
            prompt_mentions_input_control, build_relay_alert, append_spool,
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
        _emit(_invalid_payload_result(port, _token(), event_hint))
        return 0
    if not isinstance(payload, dict):
        _emit(_invalid_payload_result(port, _token(), event_hint))
        return 0
    token = _token()

    def reporter(alert_payload: dict[str, Any], code: str, rule: str) -> str:
        return _report_local_denial(
            port, token, alert_payload, code, rule=rule)

    try:
        result = _route(
            port, token, payload, report_local_denial=reporter)
    except Exception:
        event = str(payload.get("hook_event_name") or "")
        if event in {"PreToolUse", "PreSkillShellCommand"}:
            status = _report_local_denial(
                port, token, payload, REASON_LOCAL_ERROR)
            reason = "输入防护异常，已拒绝"
            if status == "spooled":
                reason += "；安全告警未送达 Hub，已本地暂存"
            elif status == "failed":
                reason += "；安全告警未送达 Hub，本地暂存也失败"
            result = _fallback_deny(reason)
        else:
            result = {}
    _emit(result)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
