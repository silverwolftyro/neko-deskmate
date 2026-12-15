"""2026-12-02：统一 CommandAnalysis 与不确定性展示回归。"""
from __future__ import annotations

from plugin.plugins.agent_deskmate.approval import (
    ApprovalRequest,
    PendingApproval,
    build_card_html,
    classify_command,
    explain_request,
)
from plugin.plugins.agent_deskmate.commands import analyze_command
from plugin.plugins.agent_deskmate.waiting_view import (
    ApprovalRow,
    SessionCard,
    WaitingState,
    _card_action_id,
    build_waiting_actions,
    build_waiting_html,
)


def test_analyze_command_collects_actions_delete_and_discard() -> None:
    analysis = analyze_command("rm -rf build/ && git reset --hard", r"D:\demo")
    assert analysis.certain
    assert analysis.has_delete
    assert analysis.delete_segments
    assert analysis.actions
    assert any(fact.irreversible for fact in analysis.discard_actions)


def test_analyze_command_marks_uncertainty_without_losing_actions() -> None:
    analysis = analyze_command("PATH=. rm -rf ~", r"D:\demo")
    assert not analysis.certain
    assert "dangerous_assignment" in analysis.reasons
    assert analysis.has_delete
    assert analysis.actions


def test_classify_command_reuses_supplied_analysis() -> None:
    analysis = analyze_command("rm -rf build/", r"D:\demo")
    classified = classify_command("rm -rf build/", r"D:\demo", analysis)
    assert classified.analysis is analysis
    assert classified.rule == "delete"


def test_pending_snapshot_exposes_uncertainty_to_hub() -> None:
    pending = PendingApproval(ApprovalRequest(
        request_id="r1", session_id="s1", tool_name="Bash",
        tool_summary="Bash: rm -rf ~", full_command="PATH=. rm -rf ~",
        working_directory=r"D:\demo",
    ))
    classified = classify_command(pending.request.full_command,
                                  pending.request.working_directory)
    pending.severity = classified.severity
    pending.rule = classified.rule
    pending.action_class = classified.action_class
    pending.risk_tier = classified.tier
    pending.analysis = classified.analysis
    row = pending.as_dict()
    assert row["uncertain"] is True
    assert row["uncertainty_reasons"] == ["dangerous_assignment"]
    assert row["actions"]


def test_card_and_explanation_show_uncertainty_without_hiding_actions() -> None:
    command = "PATH=. rm -rf ~"
    analysis = analyze_command(command, r"D:\demo")
    card = build_card_html(
        subject="Codex", tool_summary="Bash: rm -rf ~", session_id="s1",
        working_directory=r"D:\demo", command=command,
        uncertainty_reasons=analysis.reasons, analysis=analysis,
    )
    assert "命令解析不确定" in card
    assert "动作清单可能不完整" in card
    explanation = explain_request(
        tool_name="Bash", tool_summary="Bash: rm -rf ~",
        working_directory=r"D:\demo", rule="delete", severity="critical",
        command=command, uncertainty_reasons=analysis.reasons,
        analysis=analysis,
    )
    assert "解析不确定" in explanation["uncertainty_note"]


def test_discard_rule_is_shown_as_high_risk_without_changing_class() -> None:
    card = build_card_html(
        subject="Codex", tool_summary="git reset --hard", session_id="s1",
        working_directory=r"D:\demo", risk="warn",
        action_class="recoverable", rule="discard",
        command="git reset --hard",
    )
    assert "风险提示：建议先别执行" in card
    row = ApprovalRow(
        request_id="r1", text="git reset --hard", working_directory=r"D:\demo",
        risk="warn", rule="discard", action_class="recoverable",
    )
    state = WaitingState(cards=(SessionCard(
        agent="codex", session="s1", status="waiting", elapsed=1,
        summary="", approvals=(row,),
    ),), notices=())
    assert "风险提示：建议先别执行" in build_waiting_html(state)


def test_hub_keeps_allow_deny_explain_and_flags_uncertainty() -> None:
    row = ApprovalRow(
        request_id="r1", text="Bash: rm -rf ~", working_directory=r"D:\demo",
        risk="critical", action_class="irreversible", command_length=20,
        uncertain=True, uncertainty_reasons=("dangerous_assignment",),
        actions=("⚠️ 它要删除目录及其全部内容 ~",),
    )
    state = WaitingState(cards=(SessionCard(
        agent="codex", session="s1", status="waiting", elapsed=1,
        summary="", approvals=(row,),
    ),), notices=())
    assert set(build_waiting_actions(state)) == {
        "once_r1", "deny_r1", "explain_r1", _card_action_id(state.cards[0], "toggle")}
    markup = build_waiting_html(state)
    assert "解析不确定" in markup
    assert "允许这一次" in markup
    assert "它要删除目录及其全部内容" in markup
