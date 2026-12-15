"""计划与文件工具审核：不得回退成“未识别命令”。"""
from __future__ import annotations

import html as html_module
import json
import re
import socket
import threading
import time
from types import SimpleNamespace

from plugin.plugins.agent_deskmate.approval import (
    DECIDED_BY_TERMINAL,
    ApprovalGateway,
    _HookHandler,
    build_card_html,
    build_explain_html,
    build_request,
    plan_review_explanation,
    tool_action_explanation,
    tool_action_summary,
)


class _Logger:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def _log(self, level: str, message: str, *args: object) -> None:
        self.lines.append((level, message.format(*args) if args else message))

    def info(self, message: str, *args: object) -> None:
        self._log("info", message, *args)

    def warning(self, message: str, *args: object) -> None:
        self._log("warning", message, *args)

    def error(self, message: str, *args: object) -> None:
        self._log("error", message, *args)


def _visible(markup: str) -> str:
    return html_module.unescape(re.sub(r"<[^>]+>", "", markup))


def test_plan_explanation_summarizes_plan_and_options_without_command_language() -> None:
    plan = """# 发布 v0.6.139

目标是修复审核说明，并完成真机验证。

1. 跑全量测试
2. 打包安装
3. 观察计划卡与文件编辑卡
"""
    explanation = plan_review_explanation(
        plan=plan, agent="claude-code", working_directory=r"D:\demo",
        session_id="sess-12345678", timeout_seconds=570,
    )
    markup = build_explain_html(explanation)
    visible = _visible(markup)
    assert explanation["plan_review"] == "yes"
    assert "发布 v0.6.139" in visible
    assert "跑全量测试" in visible
    assert "三个选项分别意味着什么" in visible
    assert "批准计划不等于批量批准计划中的所有命令" in visible
    for bad in ("它想运行", "完整命令", "未识别的命令", "未识别指令"):
        assert bad not in visible


def test_empty_plan_explanation_fails_safe() -> None:
    explanation = plan_review_explanation(
        plan="", agent="claude-code", working_directory=None,
    )
    visible = _visible(build_explain_html(explanation))
    assert "没有附带可核对计划" in visible
    assert "拒绝并继续规划" in visible


def test_edit_explanation_uses_file_change_semantics() -> None:
    tool_input = {
        "file_path": r"D:\demo\agent.py",
        "old_string": "old = 1",
        "new_string": "old = 2",
        "replace_all": False,
    }
    explanation = tool_action_explanation(
        tool_name="Edit", tool_input=tool_input, agent="claude-code",
        working_directory=r"D:\demo", session_id="sess-12345678",
    )
    markup = build_explain_html(explanation)
    visible = _visible(markup)
    assert explanation["tool_review"] == "yes"
    assert "修改文件" in visible
    assert "旧内容（预览）" in visible
    assert "新内容（预览）" in visible
    assert "允许这一次不等于批量批准后续操作" in visible
    for bad in ("它想运行", "完整命令", "未识别的命令", "未识别指令"):
        assert bad not in visible


def test_edit_main_card_is_not_a_command_card() -> None:
    tool_input = {"file_path": r"D:\demo\agent.py", "old_string": "a", "new_string": "b"}
    markup = build_card_html(
        subject="claude-code", tool_summary="Edit: D:\\demo\\agent.py",
        session_id="s", working_directory=r"D:\demo", tool_name="Edit",
        command="", command_request=False,
        tool_action=tool_action_summary("Edit", tool_input),
    )
    visible = _visible(markup)
    assert "想修改文件" in visible
    assert "工具调用 · 仅限这一次" in visible
    assert "修改文件" in visible
    for bad in ("它准备执行", "未识别的命令", "要运行 1 条命令"):
        assert bad not in visible


def test_build_request_keeps_file_input_out_of_command_field() -> None:
    request = build_request({
        "session_id": "s",
        "tool_name": "Edit",
        "tool_input": {"file_path": r"D:\demo\agent.py", "old_string": "a", "new_string": "b"},
    })
    assert request.has_command is False
    assert request.full_command == ""
    assert request.tool_input["file_path"] == r"D:\demo\agent.py"


def test_terminal_takeover_settles_pending_without_sending_a_decision() -> None:
    gateway = ApprovalGateway(_Logger(), port=0, timeout_seconds=5)
    checks = 0

    def disconnect_check() -> bool:
        nonlocal checks
        checks += 1
        return checks >= 2

    result = gateway.submit(
        {
            "session_id": "sess-terminal",
            "tool_name": "Bash",
            "tool_input": {"command": "echo ok"},
        },
        disconnect_check=disconnect_check,
    )
    assert result is None
    rows = gateway.snapshot()
    assert len(rows) == 1
    assert rows[0]["state"] == "settled"
    assert rows[0]["decided_by"] == DECIDED_BY_TERMINAL
    assert rows[0]["tool_did_not_run"] is False
    assert gateway.stats()["terminal"] == 1


def test_tool_result_settles_unique_pending_plan_without_disconnect() -> None:
    """终端批准 Plan 后 socket 可能不关闭；转录 tool_result 仍须收尾卡片。"""
    gateway = ApprovalGateway(_Logger(), port=0, timeout_seconds=10)
    result_box: list[object] = []

    def submit() -> None:
        result_box.append(gateway.submit({
            "session_id": "sess-plan-outcome",
            "tool_name": "ExitPlanMode",
            "tool_input": {"plan": "先检查，再修改。"},
        }))

    thread = threading.Thread(target=submit, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            rows = gateway.snapshot()
            if rows and rows[0]["state"] == "pending":
                break
            time.sleep(0.01)
        else:
            raise AssertionError("pending Plan was not registered")

        assert gateway.note_terminal_outcome(
            "plan-tool-use", agent="claude-code", session="sess-plan-outcome")
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert result_box == [None]
        rows = gateway.snapshot()
        assert rows[0]["state"] == "settled"
        assert rows[0]["decided_by"] == DECIDED_BY_TERMINAL
        assert rows[0]["decision"] is None
        assert gateway.stats()["terminal"] == 1
        from plugin.plugins.agent_deskmate.waiting_view import session_cards
        assert session_cards(
            approvals=gateway.snapshot(), sessions=[], now=time.time()) == ()
    finally:
        gateway.stop()
        thread.join(timeout=2)


def test_tool_result_uses_exact_request_id_before_plan_fallback() -> None:
    gateway = ApprovalGateway(_Logger(), port=0, timeout_seconds=10)
    result_box: list[object] = []

    def submit() -> None:
        result_box.append(gateway.submit({
            "session_id": "sess-exact-outcome",
            "tool_name": "Bash",
            "tool_input": {"command": "echo ok"},
            "tool_use_id": "tool-exact",
        }))

    thread = threading.Thread(target=submit, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if gateway.snapshot():
                break
            time.sleep(0.01)
        else:
            raise AssertionError("pending request was not registered")
        assert gateway.note_terminal_outcome(
            "tool-exact", agent="claude-code", session="sess-exact-outcome")
        thread.join(timeout=2)
        assert result_box == [None]
        assert gateway.snapshot()[0]["decided_by"] == DECIDED_BY_TERMINAL
        assert gateway.stats()["terminal"] == 1
    finally:
        gateway.stop()
        thread.join(timeout=2)


def test_client_disconnect_detection_sees_a_closed_socket() -> None:
    left, right = socket.socketpair()
    try:
        handler = SimpleNamespace(connection=left)
        assert _HookHandler._client_disconnected(handler) is False
        right.close()
        assert _HookHandler._client_disconnected(handler) is True
    finally:
        left.close()
        right.close()


def test_real_http_disconnect_marks_the_pending_request_terminal() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    gateway = ApprovalGateway(_Logger(), port=port, timeout_seconds=10)
    assert gateway.start()
    try:
        payload = json.dumps({
            "session_id": "sess-http-terminal",
            "tool_name": "Bash",
            "tool_input": {"command": "echo ok"},
        }).encode("utf-8")
        request = (
            b"POST /hook/permission HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(payload)}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
            + payload
        )
        client = socket.create_connection(("127.0.0.1", port), timeout=2)
        client.sendall(request)
        client.close()

        deadline = time.monotonic() + 5
        rows = []
        while time.monotonic() < deadline:
            rows = gateway.snapshot()
            if rows and rows[0]["state"] == "settled":
                break
            time.sleep(0.05)
        assert rows and rows[0]["decided_by"] == DECIDED_BY_TERMINAL
        assert gateway.stats()["terminal"] == 1
    finally:
        gateway.stop()
