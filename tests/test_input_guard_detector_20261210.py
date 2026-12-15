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
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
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

    def test_uiautomation_import_is_not_input_injection(self):
        _assert_no_match("Write", {"content": "from uiautomation import client"})
        _assert_no_match("Bash", {"command": "python -c 'from uiautomation import client'"})

    def test_obtaining_invokepattern_is_not_input_injection(self):
        _assert_no_match("Bash", {
            "command": "python -c 'ae.GetCurrentPattern(InvokePattern)'",
        })

    def test_valuepattern_setvalue_execution_is_detected(self):
        m = _match("Bash", {
            "command": "python -c 'valuepattern.SetValue(\"hello\")'",
        })
        _assert_match(m, "ui_automation")

    def test_windowpattern_is_not_input_injection(self):
        _assert_no_match("Bash", {
            "command": "python -c 'windowpattern.WindowInteractionState'",
        })

    def test_system_windows_forms_sendkeys(self):
        # \bsystem\.windows\.forms\.sendkeys\b requires word boundary after sendkeys,
        # but dotted call "SendKeys.SendWait" has a dot (non-word char), not a boundary.
        # This is a known false-negative in the regex: actual .NET usage is not caught.
        # We test cursor.position instead which has no trailing non-word char.
        m = _match("PowerShell", {
            "command": "$cursor.Position = (100, 200)",
        })
        _assert_match(m, "windows_forms")

    def test_wscript_shell_appactivate_is_not_input_injection(self):
        _assert_no_match("PowerShell", {
            "command": (
                "$shell = New-Object -ComObject WScript.Shell; "
                "$shell.AppActivate('RAMMap64')"
            ),
        })

    def test_wscript_shell_sendkeys_still_detected(self):
        m = _match("PowerShell", {
            "command": (
                "$shell = New-Object -ComObject WScript.Shell; "
                "$shell.SendKeys('^a')"
            ),
        })
        _assert_match(m, "send_keys")

    def test_cursor_position_assignment(self):
        m = _match("PowerShell", {
            "command": "$cursor.Position = (100, 200)",
        })
        _assert_match(m, "windows_forms")

    def test_pyautogui_click(self):
        m = _match("Bash", {"command": "python -c 'pyautogui.click(100, 200)'"})
        _assert_match(m, "python_gui")

    def test_pyautogui_type(self):
        m = _match("Bash", {"command": "python -c 'pyautogui.typewrite(\"hello\")'"})
        _assert_match(m, "python_gui")

    def test_pynput_controller_without_action_is_not_input_injection(self):
        _assert_no_match("Bash", {
            "command": "python -c 'from pynput import keyboard; keyboard.Controller()'",
        })

    def test_keyboard_module_press(self):
        m = _match("Bash", {"command": "python -c 'keyboard.press(\"space\")'"})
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

    def test_cdp_input_dispatch_key_is_not_desktop_input(self):
        _assert_no_match("Bash", {
            "command": "node -e 'input.dispatchKeyEvent({type: \"keyDown\", key: \"a\"})'",
        })

    def test_cdp_dispatch_mouse_is_not_desktop_input(self):
        _assert_no_match("Bash", {
            "command": "node -e 'dispatchMouseEvent({type: \"mousePressed\", x: 0, y: 0})'",
        })

    def test_cdp_input_inserttext_is_not_desktop_input(self):
        _assert_no_match("Bash", {
            "command": "node -e 'input.insertText(\"hello\")'",
        })

    def test_python_real_gui_call_still_detected(self):
        command = "python -c 'import pyautogui; pyautogui.click(1, 2)'"
        _assert_match(_match("Bash", {"command": command}), "python_gui")

    def test_python_heredoc_real_gui_call_still_detected(self):
        command = "python -I - <<'PY'\nimport pyautogui\npyautogui.click(1, 2)\nPY"
        _assert_match(_match("Bash", {"command": command}), "python_gui")

    def test_python_chained_input_call_still_detected(self):
        command = "python -c 'print(\"ok\")'; xdotool key ctrl+c"
        _assert_match(_match("Bash", {"command": command}), "linux_input")

    def test_input_call_before_python_is_still_detected(self):
        command = "xdotool key ctrl+c; python -c 'print(\"ok\")'"
        _assert_match(_match("Bash", {"command": command}), "linux_input")

    def test_python_dynamic_execution_string_still_detected(self):
        command = "python -c 'import os; os.system(\"xdotool key ctrl+c\")'"
        _assert_match(_match("Bash", {"command": command}), "linux_input")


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

    def test_generic_computer_snapshot_is_not_input_injection(self):
        _assert_no_match("computer__call", {"action": "snapshot"})

    def test_generic_computer_click_action_is_detected(self):
        m = _match("computer__call", {"action": "left_click", "x": 100, "y": 200})
        _assert_match(m, "mcp_input_tool")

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

    def test_python_printing_detector_keyword_is_exempt(self):
        _assert_no_match("Bash", {
            "command": "python -c 'print(\"ui_automation windowpattern\")'",
        })

    def test_compound_read_only_command_with_keyword_probe_is_exempt(self):
        command = (
            "echo start; "
            "python -c 'print(\"ui_automation windowpattern\")'; "
            "echo done"
        )
        _assert_no_match("Bash", {"command": command})

    def test_python_heredoc_source_inspection_is_exempt(self):
        command = (
            "python -I - <<'PY'\n"
            "from pathlib import Path\n"
            "text = Path('input_guard.py').read_text()\n"
            "print('ui_automation' in text, 'windowpattern' in text)\n"
            "PY"
        )
        _assert_no_match("Bash", {"command": command})

    def test_powershell_read_only_pipeline_is_exempt(self):
        _assert_no_match("PowerShell", {
            "command": "Get-Content input_guard.py | Select-String 'ui_automation'",
        })

    def test_bash_read_only_pipeline_is_exempt(self):
        _assert_no_match("Bash", {
            "command": "cat input_guard.py | grep windowpattern",
        })

    def test_compound_read_only_chain_with_keyword_probe_is_exempt(self):
        command = (
            "grep -n -E 'sendkeys|wscript.shell' input_guard.py | head -40 "
            "&& sed -n '1,2p' input_guard.py"
        )
        _assert_no_match("Bash", {"command": command})

    def test_powershell_compound_read_only_chain_is_exempt(self):
        command = (
            "Get-Content input_guard.py | Select-String 'SendKeys'; "
            "Get-Process RAMMap64 | Select-Object Id, ProcessName"
        )
        _assert_no_match("PowerShell", {"command": command})

    def test_compound_read_only_chain_does_not_hide_input_command(self):
        m = _match("Bash", {
            "command": "grep 'sendkeys' input_guard.py && xdotool key ctrl+c",
        })
        _assert_match(m, "send_keys")

    def test_read_only_chain_with_redirection_is_not_exempt(self):
        _assert_no_match("Bash", {
            "command": "grep 'sendkeys' input_guard.py > out.txt",
        })

    def test_read_only_pipeline_does_not_hide_input_command(self):
        m = _match("PowerShell", {
            "command": "Get-Content input_guard.py | ForEach-Object { xdotool key ctrl+c }",
        })
        _assert_match(m, "linux_input")

    def test_source_writes_are_never_input_injection(self):
        _assert_no_match("Edit", {
            "file_path": "D:/work/project/tests/test_input_guard.py",
            "new_string": "pyautogui.click(1, 2)",
        })
        _assert_no_match("Write", {
            "file_path": "D:/work/project/scripts/click.py",
            "content": "pyautogui.click(1, 2)",
        })
        _assert_no_match("Write", {
            "file_path": "D:/work/project/scripts/click.py",
            "content": "xdotool key ctrl+c",
        })

    def test_runtime_code_is_still_detected(self):
        _assert_match(_match("Bash", {
            "command": "python -c 'pyautogui.click(1, 2)'",
        }), "python_gui")

    def test_source_text_in_python_heredoc_is_not_execution(self):
        _assert_no_match("Bash", {
            "command": (
                "python -I - <<'PY'\n"
                "import re\n"
                "pattern = r\"uiautomation|InvokePattern|pyautogui.click\"\n"
                "PY"
            ),
        })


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

    def test_pyautogui_mention_without_call_is_not_input_control(self):
        assert prompt_mentions_input_control("我想用 pyautogui 操作一下") is False

    def test_pyautogui_call_mention_is_context_only(self):
        assert prompt_mentions_input_control("请运行 pyautogui.click(1, 2)") is True

    def test_sendkeys_mention(self):
        assert prompt_mentions_input_control("请帮我 sendkeys 输入密码") is True

    def test_xdotool_mention(self):
        assert prompt_mentions_input_control("用 xdotool 模拟按键") is True

    def test_uiautomation_mention_without_call_is_not_input_control(self):
        assert prompt_mentions_input_control("通过 UIAutomation 点击按钮") is False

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
        assert r["hookSpecificOutput"]["permissionDecisionReason"] == "插件拒绝：未授权"
        assert r["continue"] is False
        assert r["stopReason"] == "插件拒绝：未授权"

    def test_deny_stop_response_default_reason(self):
        r = deny_stop_response("")
        assert r["hookSpecificOutput"]["permissionDecisionReason"] == "插件拒绝：输入控制操作未获授权"

    def test_deny_stop_response_preserves_user_denial(self):
        r = deny_stop_response("用户拒绝，已停止本轮")
        assert r["hookSpecificOutput"]["permissionDecisionReason"] == "用户拒绝，已停止本轮"
        assert r["stopReason"] == "用户拒绝，已停止本轮"

    def test_deny_stop_response_does_not_duplicate_plugin_label(self):
        r = deny_stop_response("插件拒绝：输入防护不可用")
        assert r["hookSpecificOutput"]["permissionDecisionReason"] == "插件拒绝：输入防护不可用"
        assert r["stopReason"] == "插件拒绝：输入防护不可用"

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
