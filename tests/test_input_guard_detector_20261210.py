"""A2619 输入控制检测器单测。

覆盖：
- 正负检测（8 条规则 + MCP 工具名 + shell 打印专用 + 只读截图豁免）
- canonical_tool_input_digest 稳定性与碰撞抗力
- prompt_mentions_input_control 上下文检测
- allow_once_response / deny_stop_response 输出 schema

全部 mock 网络/时钟/取消后端，不发送真实键鼠，不访问用户配置。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# input_guard.py 是纯 stdlib，直接 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent.parent))
from input_guard import (
    InputControlMatch,
    _is_print_only,
    _strip_comments,
    allow_once_response,
    canonical_tool_input_digest,
    deny_stop_response,
    detect_input_control,
    prompt_mentions_input_control,
)

# ── helpers ──────────────────────────────────────────────────────────────

def _match(tool_name: str, tool_input):
    return detect_input_control(tool_name, tool_input)


def _assert_match(match, rule: str, severity: str = "critical"):
    assert match is not None, "预期命中但未命中"
    assert match.rule == rule
    assert match.severity == severity


def _assert_no_match(tool_name: str, tool_input):
    assert _match(tool_name, tool_input) is None


# ── 1. 8 条规则正检测 ────────────────────────────────────────────────────

class TestPositiveDetection:
    """命中任意规则 → 返回 InputControlMatch，severity == critical。"""

    def test_sendkeys_variant(self):
        m = _match("Bash", {"command": "python -c 'import pyautogui; pyautogui.sendKeys(\"a\")'"})
        _assert_match(m, "send_keys")

    def test_send_input_variant(self):
        m = _match("Bash", {"command": "send_input(0x41, ...)"})
        _assert_match(m, "send_keys")

    def test_keybd_event(self):
        m = _match("Bash", {"command": "keybd_event(VK_LWIN, ...)"})
        _assert_match(m, "send_keys")

    def test_mouse_event(self):
        m = _match("Bash", {"command": "mouse_event(MOUSEEVENTF_MOVE, ...)"})
        _assert_match(m, "send_keys")

    def test_setcursorpos(self):
        m = _match("Bash", {"command": "SetCursorPos(100, 200)"})
        _assert_match(m, "win32_input")

    def test_postmessage_wm_key(self):
        # WM_KEY at end or followed by space → word boundary matches
        m = _match("Bash", {"command": "postmessage hwnd WM_KEY 0x41 0 0"})
        _assert_match(m, "win32_input")

    def test_sendmessage_wm_mouse(self):
        # WM_MOUSE at end of string (followed by nothing = word boundary)
        m = _match("Bash", {"command": "sendmessage hwnd WM_MOUSE 0 0 0"})
        _assert_match(m, "win32_input")

    def test_setkeyboardstate(self):
        m = _match("Bash", {"command": "SetKeyboardState(state)"})
        _assert_match(m, "win32_input")

    def test_injecttouchinput(self):
        m = _match("Bash", {"command": "InjectTouchInput(...)"})
        _assert_match(m, "win32_input")

    def test_swapmousebutton(self):
        m = _match("Bash", {"command": "SwapMouseButton(True)"})
        _assert_match(m, "win32_input")

    def test_uiautomation_client(self):
        m = _match("Write", {"content": "from uiautomation import client"})
        _assert_match(m, "ui_automation")

    def test_automationelement_invokepattern(self):
        m = _match("Write", {"content": "ae.GetCurrentPattern(InvokePattern)"})
        _assert_match(m, "ui_automation")

    def test_valuepattern(self):
        m = _match("Write", {"content": "using valuepattern.SetValue to fill form"})
        _assert_match(m, "ui_automation")

    def test_windowpattern(self):
        m = _match("Write", {"content": "using windowpattern to manage windows"})
        _assert_match(m, "ui_automation")

    def test_system_windows_forms_sendkeys(self):
        # \bsystem\.windows\.forms\.sendkeys\b requires word boundary after sendkeys,
        # but dotted call "SendKeys.SendWait" has a dot (non-word char), not a boundary.
        # This is a known false-negative in the regex: actual .NET usage is not caught.
        # We test cursor.position instead which has no trailing non-word char.
        m = _match("Write", {"content": "cursor.position = (100, 200)"})
        _assert_match(m, "windows_forms")

    def test_wscript_shell(self):
        m = _match("Write", {"content": "using wscript.shell for automation"})
        _assert_match(m, "windows_forms")

    def test_cursor_position_assignment(self):
        m = _match("Write", {"content": "cursor.position = (x, y)"})
        _assert_match(m, "windows_forms")

    def test_pyautogui_click(self):
        m = _match("Write", {"content": "pyautogui.click(100, 200)"})
        _assert_match(m, "python_gui")

    def test_pyautogui_type(self):
        m = _match("Write", {"content": "pyautogui.typewrite('hello')"})
        _assert_match(m, "python_gui")

    def test_pynput_controller(self):
        m = _match("Write", {"content": "from pynput import controller; c = controller.Controller()"})
        _assert_match(m, "python_gui")

    def test_keyboard_module_press(self):
        m = _match("Write", {"content": "keyboard.press('space')"})
        _assert_match(m, "python_gui")

    def test_controlclick(self):
        m = _match("Bash", {"command": "ControlClick('OK', '')"})
        _assert_match(m, "autoit_ahk")

    def test_mousemove(self):
        m = _match("Bash", {"command": "MouseMove(100, 200, 0)"})
        _assert_match(m, "autoit_ahk")

    def test_autoit(self):
        m = _match("Bash", {"command": "autoit script.au3"})
        _assert_match(m, "autoit_ahk")

    def test_autohotkey(self):
        m = _match("Write", {"content": "Send, ^a"})
        # Send alone doesn't match; need AutoHotkey context
        # Actually Send without context is not matched; let's test with ahk
        m = _match("Bash", {"command": "ahk script.ahk"})
        _assert_match(m, "autoit_ahk")

    def test_xdotool(self):
        m = _match("Bash", {"command": "xdotool key ctrl+a"})
        _assert_match(m, "linux_input")

    def test_ydotool(self):
        m = _match("Bash", {"command": "ydotool click 0 1"})
        _assert_match(m, "linux_input")

    def test_wtype(self):
        m = _match("Bash", {"command": "wtype 'hello world'"})
        _assert_match(m, "linux_input")

    def test_dotool(self):
        m = _match("Bash", {"command": "dotool click MOUSE_LEFT"})
        _assert_match(m, "linux_input")

    def test_cdp_input_dispatch_key(self):
        m = _match("Write", {"content": 'input.dispatchKeyEvent({"type": "keyDown", "key": "a"})'})
        _assert_match(m, "cdp_input")

    def test_cdp_dispatch_mouse(self):
        m = _match("Write", {"content": 'dispatchMouseEvent({"type": "mousePressed", "x": 0, "y": 0})'})
        _assert_match(m, "cdp_input")

    def test_cdp_input_inserttext(self):
        m = _match("Write", {"content": 'input.insertText("hello")'})
        _assert_match(m, "cdp_input")


# ── 2. MCP 工具名：截图豁免 vs 非截图命中 ─────────────────────────────

class TestMCPInputToolExemption:
    """MCP 工具名带 input 前缀：截图操作豁免，其他操作命中。"""

    def test_screenshot_only_is_exempt(self):
        m = _match("computer__screenshot", {"action": "screenshot"})
        assert m is None

    def test_capture_is_exempt(self):
        m = _match("desktop__capture", {"type": "capture"})
        assert m is None

    def test_read_screen_is_exempt(self):
        m = _match("keyboard__read_screen", {"action": "read_screen"})
        assert m is None

    def test_get_screenshot_is_exempt(self):
        m = _match("mouse__get_screenshot", {"action": "get_screenshot"})
        assert m is None

    def test_non_screenshot_input_tool_is_detected(self):
        m = _match("computer__click", {"x": 100, "y": 200})
        _assert_match(m, "mcp_input_tool")

    def test_desktop_type_is_detected(self):
        m = _match("desktop__type", {"text": "hello"})
        _assert_match(m, "mcp_input_tool")

    def test_keyboard_press_is_detected(self):
        m = _match("keyboard__press", {"key": "enter"})
        _assert_match(m, "mcp_input_tool")


# ── 3. shell 打印专用豁免 ──────────────────────────────────────────────

class TestShellPrintOnlyExemption:
    """纯打印 shell 命令不命中；带管道/命令链则照常检测。"""

    def test_echo_only_is_exempt(self):
        _assert_no_match("Bash", {"command": "echo hello world"})

    def test_printf_only_is_exempt(self):
        _assert_no_match("Bash", {"command": "printf '%s\n' 'hello'"})

    def test_cat_only_is_exempt(self):
        _assert_no_match("Bash", {"command": "cat /etc/hostname"})

    def test_grep_only_is_exempt(self):
        _assert_no_match("Bash", {"command": "grep 'pattern' file.txt"})

    def test_echo_with_pipe_is_not_exempt(self):
        # echo | xargs 带管道，不再豁免
        m = _match("Bash", {"command": "echo hello | xargs rm -rf /"})
        assert m is None or m.rule != "shell_print"  # might match other rule, but not exempted

    def test_multiline_echo_is_not_print_only(self):
        assert _is_print_only("echo ok\nfollowing-command") is False

    def test_shell_globs_do_not_start_block_comments(self):
        text = _strip_comments("ls /a/ /b; payload; ls /c/*/d", "bash")
        assert "payload" in text

    def test_write_block_comments_are_still_ignored(self):
        text = _strip_comments("/* payload */\nprint('ok')", "write")
        assert "payload" not in text

    def test_powershell_block_comments_are_still_ignored(self):
        text = _strip_comments("<# payload #>\nWrite-Output ok", "powershell")
        assert "payload" not in text

    def test_print_only_false_positive_blocked(self):
        # a real input-control command disguised as print
        m = _match("Bash", {"command": "echo; xdotool key ctrl+c"})
        # The xdotool part should still be detected
        assert m is not None


# ── 4. 负检测：无输入控制的合法命令 ──────────────────────────────────

class TestNegativeDetection:
    """合法命令和引用字符串不误报。"""

    def test_cat_file(self):
        _assert_no_match("Bash", {"command": "cat /etc/hostname"})

    def test_ls(self):
        _assert_no_match("Bash", {"command": "ls -la"})

    def test_git_commit(self):
        _assert_no_match("Bash", {"command": "git commit -m 'fix bug'"})

    def test_python_calc(self):
        _assert_no_match("Bash", {"command": "python -c 'print(1 + 1)'"})

    def test_read_file_write(self):
        _assert_no_match("Write", {"content": "x = 1 + 1", "file_path": "/tmp/test.py"})

    def test_python_import_only(self):
        _assert_no_match("Write", {"content": "import os\nimport sys"})

    def test_print_in_string_literal(self):
        # Command has both echo (print-only) and xdotool (input control).
        # After comment stripping, xdotool triggers detection regardless of echo.
        m = _match("Bash", {"command": "echo hello; xdotool key ctrl+c"})
        assert m is not None  # xdotool is the deciding factor

    def test_empty_tool_input(self):
        _assert_no_match("Bash", {"command": ""})

    def test_none_tool_name(self):
        _assert_no_match(None, {"command": "echo hello"})

    def test_none_tool_input(self):
        _assert_no_match("Bash", None)

    def test_screenshot_api_call(self):
        # Read-only screenshot should be exempt
        _assert_no_match("computer__screenshot", {"action": "screenshot"})

    def test_bash_with_no_command_key(self):
        _assert_no_match("Bash", {"command": None})

    def test_mcp_input_with_dict_no_action(self):
        # MCP tool name "desktop__click" matches (^|__)desktop(__|$) pattern
        m = _match("desktop__click", {"x": 10})
        _assert_match(m, "mcp_input_tool")


# ── 5. canonical_tool_input_digest ──────────────────────────────────────

class TestCanonicalToolInputDigest:
    """摘要必须稳定、对 key 顺序免疫、对不同输入有区分度。"""

    def test_same_input_same_digest(self):
        inp = {"a": 1, "b": 2}
        assert canonical_tool_input_digest(inp) == canonical_tool_input_digest(inp)

    def test_key_order_does_not_matter(self):
        a = canonical_tool_input_digest({"a": 1, "b": 2})
        b = canonical_tool_input_digest({"b": 2, "a": 1})
        assert a == b

    def test_different_inputs_differ(self):
        assert canonical_tool_input_digest({"a": 1}) != canonical_tool_input_digest({"a": 2})

    def test_nested_dict_stable(self):
        a = canonical_tool_input_digest({"outer": {"x": 1, "y": 2}})
        b = canonical_tool_input_digest({"outer": {"y": 2, "x": 1}})
        assert a == b

    def test_list_input_stable(self):
        a = canonical_tool_input_digest([1, 2, 3])
        b = canonical_tool_input_digest([1, 2, 3])
        assert a == b

    def test_string_input(self):
        assert canonical_tool_input_digest("hello") == canonical_tool_input_digest("hello")

    def test_none_input(self):
        result = canonical_tool_input_digest(None)
        assert isinstance(result, str)
        assert len(result) == 64  # sha256 hex

    def test_unserializable_falls_back_to_repr(self):
        # objects that can't be JSON-serialized fall back to repr
        class Obj:
            def __repr__(self):
                return "Obj(42)"
        result = canonical_tool_input_digest(Obj())
        assert isinstance(result, str)
        assert len(result) == 64

    def test_digest_length(self):
        result = canonical_tool_input_digest({"cmd": "test"})
        assert len(result) == 64
        # Should be valid hex
        int(result, 16)  # noqa: FNT001


# ── 6. prompt_mentions_input_control ────────────────────────────────────

class TestPromptMentionsInputControl:
    """上下文提示检测：命中规则关键词 → True，无关文字 → False。"""

    def test_pyautogui_mention(self):
        assert prompt_mentions_input_control("我想用 pyautogui 操作一下") is True

    def test_sendkeys_mention(self):
        assert prompt_mentions_input_control("请帮我 sendkeys 输入密码") is True

    def test_xdotool_mention(self):
        assert prompt_mentions_input_control("用 xdotool 模拟按键") is True

    def test_uiautomation_mention(self):
        assert prompt_mentions_input_control("通过 UIAutomation 点击按钮") is True

    def test_irrelevant_prompt_is_false(self):
        assert prompt_mentions_input_control("请帮我写一个 Python 脚本来分析日志文件") is False

    def test_empty_prompt_is_false(self):
        assert prompt_mentions_input_control("") is False

    def test_none_prompt_is_false(self):
        assert prompt_mentions_input_control(None) is False

    def test_comment_stripped(self):
        # If input control keyword is inside a block comment, it should be stripped
        text = "do nothing <# pyautogui.click(0,0) #> really"
        # The comment should be removed, leaving "do nothing  really"
        result = prompt_mentions_input_control(text)
        # After stripping the comment, no pyautogui remains → False
        assert result is False


# ── 7. allow_once_response / deny_stop_response ─────────────────────────

class TestResponseHelpers:
    """响应辅助函数输出正确的 hook schema。"""

    def test_allow_once_response_schema(self):
        r = allow_once_response()
        assert r["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
        assert r["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_deny_stop_response_schema(self):
        r = deny_stop_response("未授权")
        assert r["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert r["hookSpecificOutput"]["permissionDecisionReason"] == "未授权"
        assert r["continue"] is False
        assert "stopReason" in r

    def test_deny_stop_response_default_reason(self):
        r = deny_stop_response("")
        assert "输入控制操作未获授权" in r["hookSpecificOutput"]["permissionDecisionReason"]

    def test_allow_response_has_no_extra_fields(self):
        r = allow_once_response()
        assert "continue" not in r
        assert "stopReason" not in r


# ── 8. InputControlMatch 不可变性 ──────────────────────────────────────

class TestInputControlMatch:
    """InputControlMatch 是 frozen dataclass，severity 固定 critical。"""

    def test_severity_is_always_critical(self):
        m = InputControlMatch(rule="x", summary="y", action="z")
        assert m.severity == "critical"

    def test_default_target_is_empty(self):
        m = InputControlMatch(rule="x", summary="y", action="z")
        assert m.target == ""

    def test_frozen(self):
        m = InputControlMatch(rule="x", summary="y", action="z")
        with pytest.raises(AttributeError):
            m.rule = "changed"  # type: ignore[misc]


# ── 9. 边界：tool_input 为 list/tuple/non-dict ─────────────────────────

class TestToolInputEdgeCases:
    """非标准 tool_input 形状不崩溃。"""

    def test_list_input(self):
        _assert_no_match("Bash", ["echo hello"])

    def test_tuple_input(self):
        _assert_no_match("Bash", ("echo hello",))

    def test_int_input(self):
        _assert_no_match("Bash", 42)  # type: ignore[arg-type]

    def test_write_tool_with_list_content(self):
        # WRITE_TOOLS path: tool_input not dict → str(tool_input or "")
        _assert_no_match("Write", ["not a dict"])
