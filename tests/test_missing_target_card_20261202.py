"""目标不存在时，审批卡只讲当前事实，不再制造高风险矛盾或模型废话。"""
from __future__ import annotations

import asyncio

from plugin.plugins.agent_deskmate.approval import (
    ACTION_CLASS_IRREVERSIBLE,
    WARNING_BANNER,
    ApprovalRequest,
    PendingApproval,
    build_card_html,
    build_explain_html,
    explain_request,
    file_facts,
    single_target_missing,
)
from plugin.plugins.agent_deskmate.commands import analyze_command
from plugin.plugins.agent_deskmate.waiting_view import (
    ApprovalRow,
    SessionCard,
    WaitingState,
    build_waiting_html,
)


def _missing_command(tmp_path) -> str:
    return f'rm -rf "{tmp_path / "does-not-exist"}"'


def test_missing_target_card_leads_with_fact_and_has_no_generic_outcome(tmp_path) -> None:
    command = _missing_command(tmp_path)
    html = build_card_html(
        subject="codex", tool_summary=f"Bash: {command}", session_id="s1",
        working_directory=str(tmp_path), command=command, rule="delete",
        risk="critical", action_class=ACTION_CLASS_IRREVERSIBLE,
    )
    assert "提交时目标不存在" in html
    assert "目标当前不存在" in html
    assert WARNING_BANNER not in html
    assert "允许 → 执行这次操作" not in html
    assert "拒绝 → 这次调用不执行" not in html
    assert "工作目录之外" not in html
    assert "当前目录之外" not in html
    assert "不可恢复" not in html


def test_missing_target_explanation_is_short_and_has_no_model_panel(tmp_path) -> None:
    command = _missing_command(tmp_path)
    explanation = explain_request(
        tool_name="Bash", tool_summary=f"Bash: {command}",
        working_directory=str(tmp_path), rule="delete", severity="critical",
        command=command, full_command=command,
        conclusion="建议拒绝", advice_state="ready",
    )
    assert explanation["target_missing"] == "yes"
    assert explanation["why"] == ""
    assert explanation["also"] == ""
    assert "空操作" in explanation["ask"]
    html = build_explain_html(explanation)
    assert "检查时目标不存在" in html
    assert "为什么拦你" not in html
    assert "模型复核" not in html
    assert "还要保留" not in html
    assert "细节" in html


def test_multi_target_delete_does_not_get_false_reassurance(tmp_path) -> None:
    missing = tmp_path / "missing"
    existing = tmp_path / "existing.txt"
    existing.write_text("keep", encoding="utf-8")
    command = f'rm -rf "{missing}" "{existing}"'
    assert file_facts(command) == ""
    assert single_target_missing(command) is False
    html = build_card_html(
        subject="codex", tool_summary=f"Bash: {command}", session_id="s1",
        working_directory=str(tmp_path), command=command, rule="delete",
        risk="critical", action_class=ACTION_CLASS_IRREVERSIBLE,
    )
    assert "风险提示：建议先别执行" in html


def test_hub_missing_target_uses_neutral_badge_not_high_risk_banner() -> None:
    row = ApprovalRow(
        request_id="r1", text="Bash: rm -rf missing", working_directory=r"D:\demo",
        risk="critical", rule="delete", action_class=ACTION_CLASS_IRREVERSIBLE,
        target_missing=True,
    )
    state = WaitingState(cards=(SessionCard(
        agent="codex", session="s1", status="waiting", elapsed=0,
        summary="", approvals=(row,),
    ),), notices=())
    html = build_waiting_html(state)
    assert "目标不存在" in html
    assert "高风险" not in html


def test_approval_explain_skips_model_when_target_is_missing(tmp_path) -> None:
    from plugin.plugins.agent_deskmate import AgentDeskmatePlugin

    command = _missing_command(tmp_path)
    request = ApprovalRequest(
        request_id="r1", session_id="s1", tool_name="Bash",
        tool_summary=f"Bash: {command}", full_command=command,
        working_directory=str(tmp_path), agent="codex",
    )
    pending = PendingApproval(request)
    pending.rule = "delete"
    pending.severity = "critical"
    pending.action_class = ACTION_CLASS_IRREVERSIBLE
    pending.analysis = analyze_command(command, str(tmp_path))
    pending.target_missing = True

    class Gateway:
        timeout_seconds = 10.0

        def find(self, request_id):
            return pending if request_id == "r1" else None

    class Logger:
        def info(self, *_args):
            pass

        def warning(self, *_args):
            pass

    host = object.__new__(AgentDeskmatePlugin)
    host._approval = Gateway()
    host._advisor = None
    host._last_config = {}
    host.logger = Logger()
    captured = {}

    async def show(_pending, explanation):
        captured.update(explanation)

    host._show_explain_card = show
    asyncio.run(host.approval_explain("r1", {}))
    assert captured["target_missing"] == "yes"
    assert not captured.get("review_summary")
    assert not captured.get("prompt_alignment")
