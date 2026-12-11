"""A2619 deterministic keyboard/mouse input-control detection.

This module is intentionally standalone: the installed hook relay copies it next
to itself and imports it without the plugin package.  Keep it pure stdlib and
free of host/plugin imports.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

RULE_INPUT_CONTROL = "input_control"
SEVERITY_CRITICAL = "critical"

_WRITE_TOOLS = frozenset({"write", "edit", "multiedit", "notebookedit"})
_SHELL_TOOLS = frozenset({"bash", "powershell", "pwsh"})
_MCP_INPUT_TOOL = re.compile(
    r"(?:^|__)(?:computer|computer_use|desktop|keyboard|mouse|input)(?:__|$)",
    re.IGNORECASE,
)

# High-confidence API names.  Read-only cursor/screenshot APIs are deliberately
# absent.  Each rule carries a safe, non-command summary for cards and audits.
_RULES: tuple[tuple[str, re.Pattern[str], str, str], ...] = (
    (
        "send_keys",
        re.compile(r"\bsendkeys\b|\bsend_input\b|\bkeybd_event\b|\bmouse_event\b", re.I),
        "检测到键鼠注入命令",
        "键盘 / 鼠标输入注入",
    ),
    (
        "win32_input",
        re.compile(
            r"\bsetcursorpos\b|\bsetkeyboardstate\b|\bswapmousebutton\b|"
            r"\binjecttouchinput\b|\bpostmessage[^\n]{0,160}\bwm_(?:key|mouse|lbutton|rbutton|mbutton|wheel|touch)\b|"
            r"\bsendmessage[^\n]{0,160}\bwm_(?:key|mouse|lbutton|rbutton|mbutton|wheel|touch)\b",
            re.I | re.S,
        ),
        "检测到 Win32 键鼠控制命令",
        "Win32 键盘 / 鼠标 / 触控注入",
    ),
    (
        "ui_automation",
        re.compile(
            r"\buiautomation(?:client|types)?\b|\bsystem\.windows\.automation\b|"
            r"\bautomationelement\b|\binvokepattern\b|\bvaluepattern\b|\bwindowpattern\b",
            re.I,
        ),
        "检测到 UI 自动化命令",
        "UI 自动化点击 / 输入",
    ),
    (
        "windows_forms",
        re.compile(
            r"\bsystem\.windows\.forms\.sendkeys\b|\bwscript\.shell\b|"
            r"\bcursor\.position\s*=",
            re.I,
        ),
        "检测到 Windows 键鼠控制命令",
        "Windows 键盘 / 鼠标控制",
    ),
    (
        "python_gui",
        re.compile(
            r"\bpyautogui\b|\bpynput\b|"
            r"\b(?:keyboard|mouse|controller)\.(?:click|double_click|move|drag|scroll|type|write|press|release|keydown|keyup|mousedown|mouseup|hotkey)\b",
            re.I,
        ),
        "检测到 Python 键鼠控制代码",
        "Python 键盘 / 鼠标控制",
    ),
    (
        "autoit_ahk",
        re.compile(
            r"\b(?:controlclick|controlsend|mousemove|mouseclick|runwait\s+autohotkey|ahk\s+)\b|"
            r"\bautohotkey\b|\bautoit\b",
            re.I,
        ),
        "检测到自动化脚本键鼠控制",
        "AutoIt / AutoHotkey 键鼠控制",
    ),
    (
        "linux_input",
        re.compile(r"\b(?:xdotool|ydotool|wtype|cliclick|dotool)\b", re.I),
        "检测到 Linux 键鼠控制命令",
        "Linux 键盘 / 鼠标控制",
    ),
    (
        "cdp_input",
        re.compile(
            r"\binput\.dispatch(?:key|mouse)event\b|\binput\.inserttext\b|"
            r"\bdispatch(?:key|mouse)event\b",
            re.I,
        ),
        "检测到浏览器输入注入",
        "CDP 键盘 / 鼠标注入",
    ),
)

_POWERSHELL_BLOCK_COMMENT = re.compile(r"<#.*?#>", re.S)
_WRITE_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_PRINT_ONLY = re.compile(
    r"^\s*(?:echo|printf|cat|grep|rg|head|tail|sed\s+-n)\b", re.I)
_COMMAND_SEPARATOR = re.compile(r"(?:&&|\|\||;|\||\$\(|`)")


@dataclass(frozen=True)
class InputControlMatch:
    rule: str
    summary: str
    action: str
    target: str = ""

    @property
    def severity(self) -> str:
        return SEVERITY_CRITICAL


def _strip_comments(text: str, tool_name: str = "") -> str:
    text = str(text or "")
    # Shell globs such as /a/*/b are not C comments.  Only source-writing
    # tools may treat /*...*/ as a comment; PowerShell alone uses <#...#>.
    if tool_name == "prompt":
        text = _POWERSHELL_BLOCK_COMMENT.sub("", text)
        text = _WRITE_BLOCK_COMMENT.sub("", text)
    elif tool_name in {"powershell", "pwsh"}:
        text = _POWERSHELL_BLOCK_COMMENT.sub("", text)
    elif tool_name in _WRITE_TOOLS:
        text = _WRITE_BLOCK_COMMENT.sub("", text)
    kept: list[str] = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("#", "//", ";", "--", "*", "*/")):
            continue
        kept.append(line)
    return "\n".join(kept)


def _is_print_only(text: str) -> bool:
    if chr(10) in text or chr(13) in text:
        return False
    return bool(_PRINT_ONLY.match(text)) and not bool(_COMMAND_SEPARATOR.search(text))


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _tool_texts(tool_name: str, tool_input: Any) -> list[str]:
    name = str(tool_name or "").lower()
    if name in _SHELL_TOOLS:
        command = tool_input.get("command") if isinstance(tool_input, dict) else tool_input
        return [str(command or "")]
    if name in _WRITE_TOOLS:
        if not isinstance(tool_input, dict):
            return [str(tool_input or "")]
        texts = [
            str(tool_input.get(key) or "")
            for key in ("content", "new_string", "new_source")
        ]
        # MultiEdit carries replacements in edits[]; old_string is not code
        # being written and must not turn a quoted removal into a false hit.
        edits = tool_input.get("edits")
        if isinstance(edits, list):
            texts.extend(
                str(edit.get("new_string") or "")
                for edit in edits if isinstance(edit, dict)
            )
        return texts
    return [str(item) for item in _strings(tool_input)]


def _mcp_screenshot_only(tool_input: Any) -> bool:
    if not isinstance(tool_input, dict):
        return False
    action = str(tool_input.get("action") or tool_input.get("type") or "").lower()
    return action in {"screenshot", "capture", "read_screen", "get_screenshot"}


def detect_input_control(tool_name: str, tool_input: Any) -> InputControlMatch | None:
    """Return a high-confidence input-control match, or ``None``.

    The detector is deliberately conservative about read-only operations and
    obvious print-only shell commands.  It is not a PowerShell/Python parser;
    obfuscation and dynamic invocation remain documented blind spots.
    """

    name = str(tool_name or "")
    lowered = name.lower()
    target = ""
    if isinstance(tool_input, dict) and lowered in _WRITE_TOOLS:
        target = str(tool_input.get("file_path") or "")

    if _MCP_INPUT_TOOL.search(name) and _mcp_screenshot_only(tool_input):
        return None

    for raw in _tool_texts(name, tool_input):
        text = _strip_comments(raw, lowered)
        if not text.strip():
            continue
        if lowered in _SHELL_TOOLS and _is_print_only(text):
            continue
        for rule, pattern, summary, action in _RULES:
            if pattern.search(text):
                return InputControlMatch(
                    rule=rule,
                    summary=summary,
                    action=action,
                    target=target or "当前桌面 / 活动窗口",
                )

    if _MCP_INPUT_TOOL.search(name):
        return InputControlMatch(
            rule="mcp_input_tool",
            summary="检测到键鼠接管工具调用",
            action="MCP 键盘 / 鼠标控制",
            target=target or "当前桌面 / 活动窗口",
        )
    return None


def canonical_tool_input_digest(tool_input: Any) -> str:
    """Stable digest for binding one authorization to one exact tool input."""

    try:
        payload = json.dumps(
            tool_input, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        payload = repr(tool_input).encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()


def prompt_mentions_input_control(prompt: Any) -> bool:
    """Best-effort context only; never grants authorization."""

    text = _strip_comments(str(prompt or ""), "prompt")
    return any(pattern.search(text) for _rule, pattern, _summary, _action in _RULES)


def allow_once_response() -> dict[str, Any]:
    """Official PreToolUse allow response for one already-approved call."""

    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
        }
    }


def deny_stop_response(reason: str) -> dict[str, Any]:
    """Deny the tool and stop the whole turn on PreToolUse."""

    message = str(reason or "输入控制操作未获授权")
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": message,
        },
        "continue": False,
        "stopReason": message,
    }
