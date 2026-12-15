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
_MCP_READ_ONLY_ACTION = re.compile(
    r"^(?:screenshot|capture|read_screen|get_screenshot|snapshot|read|get|list|"
    r"observe|inspect|status|describe|query)$",
    re.IGNORECASE,
)
_MCP_INPUT_ACTION = re.compile(
    r"(?:click|double_click|right_click|left_click|type|type_text|press|key|mouse|"
    r"move|drag|scroll|input|send|inject)",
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
            r"\b(?:invokepattern|valuepattern)\b[^\n]{0,160}\.(?:invoke|setvalue)\s*\(|"
            r"\.(?:invoke|setvalue)\s*\([^\n]{0,160}\b(?:invokepattern|valuepattern)\b",
            re.I,
        ),
        "检测到 UI 自动化命令",
        "UI 自动化点击 / 输入",
    ),
    (
        "windows_forms",
        re.compile(
            r"\bsystem\.windows\.forms\.sendkeys\b|"
            r"\bcursor\.position\s*=",
            re.I,
        ),
        "检测到 Windows 键鼠控制命令",
        "Windows 键盘 / 鼠标控制",
    ),
    (
        "python_gui",
        re.compile(
            r"\bpyautogui\s*\.\s*(?:click|doubleclick|move|drag|scroll|typewrite|write|"
            r"press|hotkey|keydown|keyup|mousedown|mouseup)\s*\(|"
            r"\b(?:keyboard|mouse|controller)\s*\.\s*(?:click|double_click|move|drag|scroll|"
            r"type|write|press|release|keydown|keyup|mousedown|mouseup|hotkey)\s*\(",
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
)

_POWERSHELL_BLOCK_COMMENT = re.compile(r"<#.*?#>", re.S)
_WRITE_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_PRINT_ONLY = re.compile(
    r"^\s*(?:echo|printf|cat|grep|rg|head|tail|sed\s+-n)\b", re.I)
_COMMAND_SEPARATOR = re.compile(r"(?:&&|\|\||;|\||\$\(|`)")
_PYTHON_C = re.compile(
    r"\bpython(?:3(?:\.\d+)?)?(?:\.exe)?\b[^\r\n]*?\s-c\s+"
    r"(?:'((?:\\.|[^'\\])*)'|\"((?:\\.|[^\"\\])*)\")",
    re.S,
)
_PYTHON_HEREDOC = re.compile(
    r"\bpython(?:3(?:\.\d+)?)?(?:\.exe)?\b[^\r\n]*?<<-?\s*"
    r"(?P<quote>['\"]?)(?P<marker>[A-Za-z_][A-Za-z0-9_]*)(?P=quote)"
    r"[^\r\n]*\r?\n(?P<body>.*?)(?:\r?\n)[ \t]*(?P=marker)[ \t]*(?:\r?\n|$)",
    re.S,
)
_PYTHON_STRING = re.compile(
    r"(?<![A-Za-z0-9_])(?:[rRuUbB]{0,2})"
    r"(?:\"\"\".*?\"\"\"|'''.*?'''|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\")",
    re.S,
)
_PYTHON_DYNAMIC_EXECUTION = re.compile(
    r"\b(?:os\.system|os\.popen|subprocess|eval|exec|__import__|getattr|importlib)\b",
    re.I,
)
_READ_ONLY_SHELL = frozenset({
    "echo", "printf", "cat", "grep", "rg", "head", "tail", "sed", "ls",
    "stat", "file", "wc", "sort", "uniq", "cut", "tr", "pwd", "cd",
})
_READ_ONLY_POWERSHELL = frozenset({
    "get-content", "get-childitem", "get-item", "get-location", "get-process", "test-path",
    "resolve-path", "select-string", "where-object", "format-list",
    "format-table", "measure-object", "out-string", "write-output", "write-host",
    "select-object", "sort-object", "compare-object", "pwd", "cd",
})
_READ_ONLY_GIT = frozenset({"status", "diff", "show", "log", "grep", "ls-files"})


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
    return (
        bool(_PRINT_ONLY.match(text))
        and not bool(_COMMAND_SEPARATOR.search(text))
        and not bool(re.search(r"[<>]", text))
    )


def _blank_python_strings(text: str) -> str:
    """Hide literal data while keeping executable identifiers visible."""

    if _PYTHON_DYNAMIC_EXECUTION.search(text):
        return text

    def replace(match: re.Match[str]) -> str:
        return "".join("\n" if char == "\n" else " " for char in match.group(0))

    masked = _PYTHON_STRING.sub(replace, text)
    return re.sub(
        r"#[^\r\n]*",
        lambda match: " " * len(match.group(0)),
        masked,
    )


def _mask_python_command_strings(text: str) -> str:
    """Mask Python literals even when the shell command contains other stages."""

    masked = text
    for match in _PYTHON_HEREDOC.finditer(masked):
        body = match.group("body")
        replacement = _blank_python_strings(body)
        if replacement != body:
            masked = masked[:match.start("body")] + replacement + masked[match.end("body"):]
    for match in _PYTHON_C.finditer(masked):
        group = 1 if match.group(1) is not None else 2
        code = match.group(group) or ""
        replacement = _blank_python_strings(code)
        if replacement != code:
            masked = masked[:match.start(group)] + replacement + masked[match.end(group):]
    return masked


def _split_read_only_segments(text: str) -> list[str] | None:
    """Split simple shell chains while respecting quotes.

    ``None`` means the command contains syntax that this deliberately small
    read-only recognizer will not approve (redirection, command substitution,
    background execution, or an unbalanced quote).
    """

    segments: list[str] = []
    start = 0
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if quote == "'" and char == "'":
                quote = ""
            elif quote == '"':
                if char == "\\":
                    index += 2
                    continue
                if char == '"':
                    quote = ""
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char in {"`", "&"}:
            if char == "&" and index + 1 < len(text) and text[index + 1] == "&":
                segment = text[start:index].strip()
                if segment:
                    segments.append(segment)
                index += 2
                start = index
                continue
            return None
        if char in {";", "\r", "\n", "|"}:
            segment = text[start:index].strip()
            if segment:
                segments.append(segment)
            if char == "|" and index + 1 < len(text) and text[index + 1] == "|":
                index += 1
            index += 1
            start = index
            continue
        index += 1
    if quote:
        return None
    segment = text[start:].strip()
    if segment:
        segments.append(segment)
    return segments


def _is_read_only_segment(segment: str, tool_name: str) -> bool:
    if "$(" in segment or "`" in segment:
        return False
    match = re.match(r"\s*([A-Za-z][A-Za-z0-9_-]*)", segment)
    if match is None:
        return False
    command = match.group(1).lower()
    allowed = (
        _READ_ONLY_POWERSHELL
        if tool_name in {"powershell", "pwsh"}
        else _READ_ONLY_SHELL
    )
    if command in allowed:
        if command == "sed" and not re.match(r"\s*sed\s+-n\b", segment, re.I):
            return False
        return True
    if command == "git":
        second = re.match(r"\s*git\s+([A-Za-z0-9_-]+)", segment, re.I)
        return second is not None and second.group(1).lower() in _READ_ONLY_GIT
    return False


def _is_read_only_pipeline(text: str, tool_name: str) -> bool:
    """Allow pure inspection pipelines and chains, never executable stages."""

    segments = _split_read_only_segments(text)
    if not segments:
        return False
    return all(_is_read_only_segment(segment, tool_name) for segment in segments)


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


def _is_test_fixture_path(path: str) -> bool:
    normalized = str(path or "").replace("\\", "/").lower()
    parts = [part for part in normalized.split("/") if part]
    if "tests" not in parts or not parts:
        return False
    return parts[-1].startswith("test_") or "corpus" in parts


def _mcp_action(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return ""
    return str(tool_input.get("action") or tool_input.get("type") or "").strip()


def _mcp_read_only(tool_input: Any) -> bool:
    return bool(_MCP_READ_ONLY_ACTION.fullmatch(_mcp_action(tool_input)))


def _mcp_input_call(name: str, tool_input: Any) -> bool:
    """Require an explicit input action; generic computer tools may be read-only."""
    action = _mcp_action(tool_input)
    return bool(_MCP_INPUT_ACTION.search(name) or _MCP_INPUT_ACTION.search(action))


def detect_input_control(tool_name: str, tool_input: Any) -> InputControlMatch | None:
    """Return a high-confidence input-control match, or ``None``.

    The detector is deliberately conservative about read-only operations and
    obvious print-only shell commands.  It is not a PowerShell/Python parser;
    obfuscation and dynamic invocation remain documented blind spots.
    """

    name = str(tool_name or "")
    lowered = name.lower()
    # Writing or editing source text does not itself inject keyboard/mouse input.
    # Actual execution is inspected when Bash/PowerShell/MCP runs it.
    if lowered in _WRITE_TOOLS:
        return None
    target = ""
    if isinstance(tool_input, dict) and lowered in _WRITE_TOOLS:
        target = str(tool_input.get("file_path") or "")
        if _is_test_fixture_path(target):
            return None

    if _MCP_INPUT_TOOL.search(name) and _mcp_read_only(tool_input):
        return None

    for raw in _tool_texts(name, tool_input):
        text = _strip_comments(raw, lowered)
        if not text.strip():
            continue
        if lowered in _SHELL_TOOLS:
            text = _mask_python_command_strings(text)
            if _is_print_only(text) or _is_read_only_pipeline(text, lowered):
                continue
        for rule, pattern, summary, action in _RULES:
            if pattern.search(text):
                return InputControlMatch(
                    rule=rule,
                    summary=summary,
                    action=action,
                    target=target or "当前桌面 / 活动窗口",
                )

    if _MCP_INPUT_TOOL.search(name) and _mcp_input_call(name, tool_input):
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
    if not message.startswith(("插件拒绝", "用户拒绝")):
        message = f"插件拒绝：{message}"
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": message,
        },
        "continue": False,
        "stopReason": message,
    }
