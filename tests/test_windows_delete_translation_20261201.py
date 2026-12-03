"""2026-12-01：PowerShell/cmd 删除命令必须与风险判定同一套事实。"""
from __future__ import annotations

from plugin.plugins.agent_deskmate.approval import (
    assess_risk,
    build_card_html,
    build_request,
    explain_request,
    file_facts,
)
from plugin.plugins.agent_deskmate.commands import (
    _split_windows_tokens,
    fact_line,
    translate,
)
from plugin.plugins.agent_deskmate.rules import match_delete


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


def test_windows_tokenizer_preserves_paths_quotes_and_empty_arguments() -> None:
    assert _split_windows_tokens(
        'del /f /q "D:\\folder with spaces\\report (final).docx" ""') == [
            "del", "/f", "/q", r"D:\folder with spaces\report (final).docx", ""]
    assert _split_windows_tokens('rd /s /q "D:\\dir\\"') == [
        "rd", "/s", "/q", "D:\\dir\\"]
    assert _split_windows_tokens("'a''b' e^f") == ["a'b", "e^f"]
    assert _split_windows_tokens("'unclosed") == []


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


def test_remove_item_recurse_boolean_forms_are_not_misrepresented() -> None:
    command = r"Remove-Item -LiteralPath 'D:\outside\build' -Recurse:$true -Force"
    facts = translate(command)
    assert facts.action == "删除目录及其全部内容"
    assert "不递归" not in fact_line(command=command, working_directory=r"D:\outside")

    command = r"Remove-Item -LiteralPath 'D:\outside\build' -Recurse:$false -Force"
    facts = translate(command)
    assert facts.action == "删除文件"
    assert "不递归" in fact_line(command=command, working_directory=r"D:\outside")


def test_whatif_false_is_a_real_delete() -> None:
    command = r"Remove-Item -LiteralPath 'D:\outside\build' -Recurse -WhatIf:$false"
    assert translate(command).known is True
    assert match_delete(command) is not None


def test_cmd_del_and_rd_are_translated() -> None:
    assert translate("del /f /q D:\\outside\\x.txt").action == "删除文件"
    assert translate("rd /s /q D:\\outside\\build").action == "删除目录及其全部内容"


def test_powershell_wrapper_is_unwrapped() -> None:
    facts = translate(
        "powershell -NoProfile -Command \"Remove-Item -LiteralPath 'D:\\outside\\x.txt' -Force\"")
    assert facts.known is True
    assert facts.action == "删除文件"


def test_remove_item_quoted_path_with_spaces_and_parentheses(
    tmp_path,
) -> None:
    target = tmp_path / "folder with spaces" / "report (final).docx"
    target.parent.mkdir()
    target.write_bytes(b"x")
    command = f"Remove-Item -LiteralPath '{target}' -Force"

    facts = translate(command)
    assert facts.raw_targets == (str(target),)
    assert file_facts(command) == "1 B"


def test_remove_item_double_quoted_path_stays_one_target(tmp_path) -> None:
    target = tmp_path / "folder with spaces" / "report (final).docx"
    command = f'Remove-Item -LiteralPath "{target}" -Force'

    assert translate(command).raw_targets == (str(target),)


def test_powershell_wrapper_keeps_quoted_target_intact(tmp_path) -> None:
    target = tmp_path / "folder with spaces" / "report (final).docx"
    command = (
        "powershell -NoProfile -Command "
        f"\"Remove-Item -LiteralPath '{target}' -Force\""
    )

    assert translate(command).raw_targets == (str(target),)


def test_main_card_no_longer_says_unknown_for_remove_item() -> None:
    request, severity, _rule = _request(
        "Remove-Item -LiteralPath 'D:\\outside\\report.docx' -Force")
    html = build_card_html(
        subject="你", tool_summary=request.tool_summary,
        session_id=request.session_id, working_directory=request.working_directory,
        command=request.full_command, risk=severity, action_class="delete",
        agent="codex", target_missing=False,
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
        advice_state="ready", agent=request.agent, target_missing=False,
    )
    assert "未识别" not in explanation["does"]
    assert "这个文件删掉" in explanation["does"]
    assert "不进回收站" in explanation["does"]
