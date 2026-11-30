"""2026-12-01：PowerShell/cmd 删除命令必须与风险判定同一套事实。"""
from __future__ import annotations

from plugin.plugins.agent_deskmate.approval import (
    assess_risk,
    build_card_html,
    build_request,
    explain_request,
)
from plugin.plugins.agent_deskmate.commands import translate


def _request(command: str) -> tuple:
    payload = {
        "session_id": "sess-12345678",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": r"D:\demo\proj",
        "deskmate_agent": "codex",
    }
    request = build_request(payload)
    severity, rule, _ = assess_risk(request.tool_name, payload["tool_input"],
                                    request.working_directory)
    return request, severity, rule


def test_remove_item_file_is_translated_like_rm() -> None:
    facts = translate(
        "Remove-Item -LiteralPath 'D:\\outside\\report.docx' -Force")
    assert facts.known is True
    assert facts.action == "删除文件"
    assert facts.irreversible is True
    assert facts.raw_targets == (r"D:\outside\report.docx",)


def test_remove_item_recurse_is_translated_as_recursive_delete() -> None:
    facts = translate("Remove-Item -LiteralPath 'D:\\outside\\build' -Recurse -Force")
    assert facts.known is True
    assert facts.action == "删除目录及其全部内容"
    assert facts.raw_targets == (r"D:\outside\build",)


def test_cmd_del_and_rd_are_translated() -> None:
    assert translate("del /f /q D:\\outside\\x.txt").action == "删除文件"
    assert translate("rd /s /q D:\\outside\\build").action == "删除目录及其全部内容"


def test_powershell_wrapper_is_unwrapped() -> None:
    facts = translate(
        "powershell -NoProfile -Command \"Remove-Item -LiteralPath 'D:\\outside\\x.txt' -Force\"")
    assert facts.known is True
    assert facts.action == "删除文件"


def test_main_card_no_longer_says_unknown_for_remove_item() -> None:
    request, severity, _rule = _request(
        "Remove-Item -LiteralPath 'D:\\outside\\report.docx' -Force")
    html = build_card_html(
        subject="你", tool_summary=request.tool_summary,
        session_id=request.session_id, working_directory=request.working_directory,
        command=request.full_command, risk=severity, action_class="delete",
        agent="codex",
    )
    assert "删除文件" in html
    assert "不认识" not in html


def test_explain_card_uses_the_same_delete_facts() -> None:
    request, severity, rule = _request(
        "Remove-Item -LiteralPath 'D:\\outside\\report.docx' -Force")
    explanation = explain_request(
        tool_name=request.tool_name, tool_summary=request.tool_summary,
        working_directory=request.working_directory, rule=rule,
        severity=severity, command=request.full_command,
        full_command=request.full_command, conclusion="建议拒绝",
        advice_state="ready", agent=request.agent,
    )
    assert "未识别" not in explanation["does"]
    assert "这个文件删掉" in explanation["does"]
    assert "不进回收站" in explanation["does"]
