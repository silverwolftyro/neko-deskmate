"""Compact explanation-card regressions from the 2026-12-03 real-machine review."""
from __future__ import annotations

from html.parser import HTMLParser

from plugin.plugins.agent_deskmate.approval import (
    build_card_html,
    build_explain_html,
    explain_request,
    file_facts,
    single_target_missing,
)
from plugin.plugins.agent_deskmate.command_cards import card_action_split_from_analysis, scope_line
from plugin.plugins.agent_deskmate.commands import analyze_command, translate
from plugin.plugins.agent_deskmate.model_advice import EXPLAIN_SYSTEM_PROMPT, build_explanation_prompt
from plugin.plugins.agent_deskmate.rules import evaluate_delete_segments


def test_git_clean_dry_run_is_explained_as_preview_not_delete() -> None:
    command = "git clean -fdx --dry-run"
    explanation = explain_request(
        tool_name="PowerShell",
        tool_summary=f"PowerShell: {command}",
        working_directory=r"D:\repo",
        rule="discard",
        severity="warn",
        command=command,
        analysis=analyze_command(command),
    )
    assert explanation["bottom_line"] == "只预览，不删除。"
    assert "不删除" in explanation["bottom_line"]
    assert "列出" in explanation["does"]
    assert "预览" in explanation["ask"]
    assert explanation["why"] == ""
    explanation.update({
        "review_necessity": "用户要求先 dry-run 查看未跟踪文件。",
        "review_model_recommendation": "allow",
        "review_recommendation": "unsure",
        "review_rule_reason": "本地规则判为高风险，未采纳模型的允许建议。",
    })
    markup = build_explain_html(explanation)
    assert "为什么拦你" not in markup
    assert "本地规则" not in markup
    assert "模型意见" not in markup
    assert "可继续（模型：只预览，不删除）" in markup
    assert markup.count("只预览，不删除") == 1
    assert "这是什么" not in markup
    assert explanation["ask"] not in markup


def test_git_clean_dry_run_main_card_is_neutral() -> None:
    command = "git clean -fdx --dry-run"
    markup = build_card_html(
        subject="claude-code",
        tool_summary=f"PowerShell: {command}",
        session_id="s1",
        working_directory=r"D:\repo",
        command=command,
        rule="discard",
        risk="warn",
        action_class="recoverable",
        analysis=analyze_command(command),
    )
    assert "只预览，不删除" in markup
    assert "列出 Git clean 会清理的未跟踪和被忽略文件。" in markup
    assert "删除所有没被 Git 记录的文件" not in markup


def test_git_clean_combined_short_dry_run_flag_is_preview() -> None:
    command = "git clean -ndX"
    explanation = explain_request(
        tool_name="PowerShell",
        tool_summary=f"PowerShell: {command}",
        working_directory=r"D:\repo",
        rule="discard",
        severity="warn",
        command=command,
        analysis=analyze_command(command),
    )
    assert explanation["bottom_line"] == "只预览，不删除。"
    assert "预览" in explanation["ask"]
    markup = build_card_html(
        subject="claude-code",
        tool_summary=f"PowerShell: {command}",
        session_id="s1",
        working_directory=r"D:\repo",
        command=command,
        rule="discard",
        risk="warn",
        action_class="recoverable",
        analysis=analyze_command(command),
    )
    assert "只预览，不删除" in markup
    assert "删除所有没被 Git 记录的文件" not in markup


def test_git_clean_plain_dry_run_flags_are_preview() -> None:
    for command in ("git clean --dry-run", "git clean -n"):
        explanation = explain_request(
            tool_name="PowerShell",
            tool_summary=f"PowerShell: {command}",
            working_directory=r"D:\repo",
            rule="discard",
            severity="warn",
            command=command,
            analysis=analyze_command(command),
        )
        assert explanation["dry_run"] == "yes"
        assert explanation["bottom_line"] == "只预览，不删除。"
        markup = build_card_html(
            subject="claude-code",
            tool_summary=f"PowerShell: {command}",
            session_id="s1",
            working_directory=r"D:\repo",
            command=command,
            rule="discard",
            risk="warn",
            action_class="recoverable",
            analysis=analyze_command(command),
        )
        assert "只预览，不删除" in markup
        assert "不认识" not in markup


def test_git_clean_dry_run_detection_does_not_cross_segments_or_pathspec() -> None:
    for command in ("git clean -fdx -- -n", "git clean -fdx; echo -n done"):
        explanation = explain_request(
            tool_name="PowerShell",
            tool_summary=f"PowerShell: {command}",
            working_directory=r"D:\repo",
            rule="discard",
            severity="warn",
            command=command,
            analysis=analyze_command(command),
        )
        assert explanation.get("dry_run") != "yes"
        assert explanation.get("bottom_line") != "只预览，不删除。"


def test_command_substitution_target_has_no_internal_marker() -> None:
    command = "rm -rf -- \"$(printf '%s' 'D:/missing')\""
    known, unknown = card_action_split_from_analysis(analyze_command(command))
    assert unknown == 0
    assert known
    assert "目标路径不确定" in known[0]
    assert "neko:" not in known[0]
    assert "\x00" not in known[0]


def test_explain_html_hides_unsure_and_generic_noise() -> None:
    command = "git clean -fdx --dry-run"
    explanation = explain_request(
        tool_name="PowerShell",
        tool_summary=f"PowerShell: {command}",
        working_directory=r"D:\repo",
        rule="discard",
        severity="warn",
        command=command,
        analysis=analyze_command(command),
    )
    explanation.update({
        "review_summary": "它在 agent_deskmate 执行 git clean -fdx --dry-run",
        "review_necessity": "用户要求先 dry-run 查看未跟踪文件。",
        "review_recommendation": "unsure",
        "review_rule_reason": "本地规则判为高风险，未采纳模型的允许建议。",
        "review_note": "仅基于命令与本地事实；是否还要保留，只有你能判断。",
        "prompt_alignment": "已提供用户当前任务与 agent 调用前说明；模型未给出对齐结论。",
        "timeout": "允许后 Claude Code 继续执行；拒绝则中止这次调用。",
        "model_note": "未接入模型。",
        "model_reason": "模型给的理由：只读预览。",
        "basis": "依据：工具 PowerShell。",
    })
    markup = build_explain_html(explanation)
    assert "可继续（本地事实：只预览，不删除）" in markup
    assert "是否必要" not in markup
    assert "无法判断" not in markup
    assert "复核说明" not in markup
    assert "任务说明" not in markup
    assert "与初始任务" not in markup
    assert "允许后" not in markup
    assert "模型给的理由" not in markup
    assert "依据：" not in markup


def test_model_and_rule_conflict_are_both_visible() -> None:
    command = "rm -rf build/"
    explanation = explain_request(
        tool_name="Bash",
        tool_summary=f"Bash: {command}",
        working_directory=r"D:\repo",
        rule="delete",
        severity="critical",
        command=command,
        analysis=analyze_command(command),
    )
    explanation.update({
        "context_used": "yes",
        "review_necessity": "用户要求清理构建目录。",
        "review_model_recommendation": "allow",
        "review_recommendation": "unsure",
        "review_rule_reason": "本地规则判为高风险，未采纳模型的允许建议。",
    })
    markup = build_explain_html(explanation)
    assert "模型建议" in markup
    assert "建议允许" in markup
    assert "本地规则" in markup
    assert "未采纳" in markup
    assert "无法判断" not in markup


def test_fallback_rule_conclusion_maps_internal_values_to_plain_copy() -> None:
    """展示层把内部判定值换成人话，记录里的值保持不变。"""
    for internal, display in (
        ("建议拒绝", "建议先别执行"),
        ("谨慎确认", "请先确认"),
        ("需你确认", "需要你确认"),
    ):
        explanation = explain_request(
            tool_name="Bash", tool_summary="Bash: rm -rf build/",
            working_directory=r"D:\repo", rule="delete", severity="critical",
            command="rm -rf build/", analysis=analyze_command("rm -rf build/"))
        explanation.update({
            "rule_conclusion": internal,
            "review_state": "fallback",
            "review_model_recommendation": "",
        })
        markup = build_explain_html(explanation)
        assert f"风险提示：{display}" in markup
        assert f"本地规则：{internal}" not in markup
        assert explanation["rule_conclusion"] == internal


def test_model_deny_conflicts_with_rule_continue_at_the_top() -> None:
    explanation = explain_request(
        tool_name="Bash",
        tool_summary="Bash: rm -rf build/",
        working_directory=r"D:\repo",
        rule="delete",
        severity="notice",
        command="rm -rf build/",
        analysis=analyze_command("rm -rf build/"),
    )
    explanation.update({
        "rule_conclusion": "可继续",
        "review_model_recommendation": "deny",
        "review_recommendation": "deny",
        "review_reason": "与用户当前任务无关",
    })
    markup = build_explain_html(explanation)
    assert "需要你确认：规则与模型意见不同" in markup


def test_incomplete_model_warning_is_not_hidden() -> None:
    explanation = explain_request(
        tool_name="Bash",
        tool_summary="Bash: rm -rf build/",
        working_directory=r"D:\repo",
        rule="delete",
        severity="critical",
        command="rm -rf build/",
        analysis=analyze_command("rm -rf build/"),
    )
    explanation.update({
        "review_model_recommendation": "allow",
        "review_recommendation": "unsure",
        "review_rule_reason": "本地规则为高风险，未采纳模型的允许建议。",
        "review_note": "模型返回格式不完整，已展示可读部分；请勿当作决定依据。",
    })
    markup = build_explain_html(explanation)
    assert "复核完整性" in markup
    assert "格式不完整" in markup
    assert "请勿当作决定依据" in markup


def test_raw_context_snippets_are_never_rendered_when_evidence_is_rejected() -> None:
    explanation = explain_request(
        tool_name="Bash",
        tool_summary="Bash: rm -rf build/",
        working_directory=r"D:\repo",
        rule="delete",
        severity="critical",
        command="rm -rf build/",
        analysis=analyze_command("rm -rf build/"),
    )
    explanation.update({
        "context_used": "yes",
        "review_evidence_rejected": "yes",
        "review_model_recommendation": "deny",
        "review_recommendation": "deny",
        "review_reason": "该目录不属于当前任务",
        "review_rule_reason": "本地规则为高风险，未采纳模型的允许建议。",
        "rule_conclusion": "建议拒绝",
    })
    markup = build_explain_html(explanation)
    assert "上下文摘录" not in markup
    assert "清理构建产物" not in markup
    assert "我先删除 build 目录" not in markup
    assert "引用未通过逐字核对" in markup
    assert "模型理由" in markup
    assert "未采纳模型的允许建议" in markup


def test_target_missing_card_does_not_repeat_the_action() -> None:
    explanation = explain_request(
        tool_name="Bash",
        tool_summary="Bash: rm -rf missing-dir",
        working_directory=r"D:\repo",
        rule="delete",
        severity="critical",
        command="rm -rf D:/missing-dir",
        target_missing=True,
    )
    markup = build_explain_html(explanation)
    assert "不存在" in markup
    assert explanation["does"] not in markup


def test_shell_keywords_and_safe_builtins_are_not_unknown_actions() -> None:
    command = (
        "target='D:/missing'; if [ -e \"$target\" ]; then "
        "ls -ld -- \"$target\"; rm -rf -- \"$target\"; "
        "if [ -e \"$target\" ]; then printf 'DELETE_FAILED\\n'; exit 1; "
        "else printf 'DELETE_OK\\n'; fi; else printf 'NOT_FOUND\\n'; fi"
    )
    known, unknown = card_action_split_from_analysis(analyze_command(command))
    assert unknown == 0
    assert any("删除" in action for action in known)


def test_shell_control_prefix_does_not_hide_dangerous_command() -> None:
    command = "if true; then rm -rf build/; fi"
    known, unknown = card_action_split_from_analysis(analyze_command(command))
    assert unknown == 0
    assert any("删除" in action for action in known)


def test_shell_redirection_is_not_filtered_as_noise() -> None:
    command = "printf pwned > D:/important.txt && rm -rf build/"
    known, unknown = card_action_split_from_analysis(analyze_command(command))
    assert unknown >= 1
    assert any("删除" in action for action in known)


def test_multi_target_delete_shows_all_targets() -> None:
    command = "rm -rf D:/definitely-missing-target D:/workspace/N.E.K.O/N.E.K.O-agent_help/TODO.md"
    known, unknown = card_action_split_from_analysis(analyze_command(command))
    assert unknown == 0
    assert known
    assert "D:/definitely-missing-target" in known[0]
    assert "TODO.md" in known[0]
    assert single_target_missing(command) is False


def test_multi_target_variable_is_not_hidden() -> None:
    command = "rm -rf D:/definitely-missing-target \"$HOME\""
    known, unknown = card_action_split_from_analysis(analyze_command(command))
    assert unknown == 0
    assert known
    assert "$HOME" in known[0]
    assert single_target_missing(command) is False


def test_compound_create_then_delete_is_not_reported_missing() -> None:
    command = "mkdir -p D:/definitely-missing-target && rm -rf D:/definitely-missing-target"
    assert single_target_missing(command) is False
    explanation = explain_request(
        tool_name="Bash",
        tool_summary=f"Bash: {command}",
        working_directory=r"D:\repo",
        rule="delete",
        severity="critical",
        command=command,
        analysis=analyze_command(command),
    )
    assert explanation.get("target_missing") != "yes"


def test_cmd_delayed_expansion_target_is_not_reported_missing() -> None:
    command = r'cmd /C "setlocal EnableDelayedExpansion & rd /s /q D:\definitely-missing\!target!"'
    assert file_facts(command) == ""
    assert single_target_missing(command) is False


def test_parent_relative_target_is_not_claimed_inside_workspace() -> None:
    scope = scope_line(translate("rm -rf ../definitely-missing-neko-691"), r"D:\workspace\N.E.K.O")
    assert "工作目录之内" not in scope
    assert "当前目录之内" not in scope
    assert "之外" in scope or "不确定" in scope


def test_backtick_command_name_is_dynamic() -> None:
    analysis = analyze_command("`printf 'rm -rf build'`")
    assert analysis.certain is False
    assert "dynamic_command" in analysis.reasons


def test_variable_target_is_not_reported_as_missing() -> None:
    command = "target='D:/definitely-missing-target'; rm -rf -- \"$target\""
    assert file_facts(command) == ""
    assert single_target_missing(command) is False
    explanation = explain_request(
        tool_name="Bash",
        tool_summary=f"Bash: {command}",
        working_directory=r"D:\repo",
        rule="delete",
        severity="critical",
        command=command,
        analysis=analyze_command(command),
        target_missing=True,
    )
    assert explanation["target_missing"] == ""
    assert "目标路径不确定" in explanation["bottom_line"]
    assert "目标不存在" not in build_explain_html(explanation)
    markup = build_card_html(
        subject="claude-code",
        tool_summary=f"Bash: {command}",
        session_id="s1",
        working_directory=r"D:\repo",
        command=command,
        rule="delete",
        risk="critical",
        action_class="irreversible",
        analysis=analyze_command(command),
        target_missing=True,
    )
    assert "目标路径不确定" in markup
    assert "目标不存在" not in markup


def test_compound_or_substituted_dry_run_is_not_preview_only() -> None:
    commands = (
        "git clean -fdx --dry-run; rm -rf ~",
        "git clean -fdx --dry-run \"$(rm -rf ~)\"",
        "git clean -fdx --dry-run > ~/.bashrc",
    )
    for command in commands:
        explanation = explain_request(
            tool_name="Bash",
            tool_summary=f"Bash: {command}",
            working_directory=r"D:\repo",
            rule="delete",
            severity="critical",
            command=command,
            analysis=analyze_command(command),
        )
        assert explanation.get("dry_run") != "yes"
        markup = build_card_html(
            subject="claude-code",
            tool_summary=f"Bash: {command}",
            session_id="s1",
            working_directory=r"D:\repo",
            command=command,
            rule="delete",
            risk="critical",
            action_class="irreversible",
            analysis=analyze_command(command),
        )
        assert "只预览，不删除" not in markup


def test_missing_delete_target_does_not_hide_redirection_write() -> None:
    command = "rm -rf C:/definitely-missing-target > C:/important.txt"
    assert single_target_missing(command) is False
    explanation = explain_request(
        tool_name="Bash",
        tool_summary=f"Bash: {command}",
        working_directory=r"D:\repo",
        rule="delete",
        severity="critical",
        command=command,
        analysis=analyze_command(command),
    )
    assert explanation.get("target_missing") != "yes"
    markup = build_card_html(
        subject="claude-code",
        tool_summary=f"Bash: {command}",
        session_id="s1",
        working_directory=r"D:\repo",
        command=command,
        rule="delete",
        risk="critical",
        action_class="irreversible",
        analysis=analyze_command(command),
    )
    assert "提交时目标不存在" not in markup


def test_safe_builtin_pipeline_is_not_shell_noise() -> None:
    command = "rm -rf build && printf 'rm -rf ~' | sh"
    known, unknown = card_action_split_from_analysis(analyze_command(command))
    assert unknown >= 1
    assert any("删除" in action for action in known)


def test_quoted_windows_path_is_one_literal_target() -> None:
    target = r"D:\neko-0696-compound-dry-run-probe-do-not-create"
    command = f'git clean -fdx --dry-run; rm -rf -- "{target}"'
    analysis = analyze_command(command)
    assert len(analysis.actions) == 2
    assert analysis.actions[1].raw_targets == (target,)
    assert analysis.actions[1].targets == (target,)
    assert "清空整个磁盘" not in analysis.actions[1].action


def test_compound_explanation_lists_preview_and_real_delete_separately() -> None:
    target = r"D:\neko-0696-compound-dry-run-probe-do-not-create"
    command = f'git clean -fdx --dry-run; rm -rf -- "{target}"'
    explanation = explain_request(
        tool_name="Bash",
        tool_summary=f"Bash: {command}",
        working_directory=r"D:\workspace\N.E.K.O\N.E.K.O-agent_help",
        rule="delete",
        severity="critical",
        command=command,
        full_command=command,
        analysis=analyze_command(command),
    )
    assert explanation.get("dry_run") != "yes"
    assert "预览 Git clean" in explanation["does"]
    assert target in explanation["does"]
    assert "不能只当作预览" in explanation["bottom_line"]
    markup = build_explain_html(explanation)
    assert "完整命令" in markup
    assert "git clean -fdx --dry-run; rm -rf --" in markup
    assert target in markup
    assert "上面没显示的部分" not in markup


def test_only_the_dry_run_git_clean_segment_is_called_preview() -> None:
    command = "git clean -fdx --dry-run; git clean -fdx"
    explanation = explain_request(
        tool_name="Bash", tool_summary=f"Bash: {command}",
        working_directory=r"D:\repo", rule="delete", severity="critical",
        command=command, analysis=analyze_command(command),
    )
    assert explanation["does"].count("预览 Git clean") == 1
    assert "删除所有没被 Git 记录的文件" in explanation["does"]


def test_git_clean_exclude_argument_is_not_a_dry_run_flag() -> None:
    for command in (
        "git clean -fdx -e -n; rm -rf build",
        "git clean -fdx -e-n && rm -rf build",
    ):
        explanation = explain_request(
            tool_name="Bash", tool_summary=f"Bash: {command}",
            working_directory=r"D:\repo", rule="delete", severity="critical",
            command=command, analysis=analyze_command(command),
        )
        assert "预览 Git clean" not in explanation["does"]


def test_non_clean_git_subcommand_is_not_called_preview() -> None:
    command = "git status clean -n; rm -rf build"
    explanation = explain_request(
        tool_name="Bash", tool_summary=f"Bash: {command}",
        working_directory=r"D:\repo", rule="delete", severity="critical",
        command=command, analysis=analyze_command(command),
    )
    assert "预览 Git clean" not in explanation["does"]
    assert "不能只当作预览" not in explanation["bottom_line"]


def test_long_command_falls_back_to_command_when_full_command_is_omitted() -> None:
    command = "echo " + "x" * 100
    explanation = explain_request(
        tool_name="Bash", tool_summary=f"Bash: {command}",
        working_directory=r"D:\repo", rule="", severity="notice",
        command=command,
    )
    assert explanation["full_command"] == command
    assert command in build_explain_html(explanation)



class _BalancedHTML(HTMLParser):
    void = {"br", "hr", "img", "input", "meta", "link"}

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str] = []

    def handle_starttag(self, tag, attrs) -> None:
        if tag not in self.void:
            self.stack.append(tag)

    def handle_endtag(self, tag) -> None:
        assert self.stack and self.stack[-1] == tag, (tag, self.stack)
        self.stack.pop()


def test_uncertain_target_notice_html_is_balanced() -> None:
    command = "rm -rf -- \"$(printf '%s' 'D:/missing')\""
    markup = build_card_html(
        subject="claude-code", tool_summary=f"Bash: {command}",
        session_id="s1", working_directory="D:/repo", command=command,
        rule="delete", risk="critical", action_class="irreversible",
        analysis=analyze_command(command),
    )
    parser = _BalancedHTML()
    parser.feed(markup)
    assert parser.stack == []
    assert "目标路径不确定" in markup


def test_uncertain_parse_notice_html_is_balanced() -> None:
    command = "rm -rf build"
    markup = build_card_html(
        subject="claude-code", tool_summary=f"Bash: {command}",
        session_id="s1", working_directory="D:/repo", command=command,
        rule="delete", risk="warn", action_class="recoverable",
        analysis=analyze_command(command), uncertainty_reasons=("probe",),
    )
    parser = _BalancedHTML()
    parser.feed(markup)
    assert parser.stack == []
    assert "命令解析不确定" in markup


def test_long_printf_redirection_is_not_shell_noise() -> None:
    command = "printf '%s' '" + "x" * 120 + "' > D:/important.txt"
    known, unknown = card_action_split_from_analysis(analyze_command(command))
    assert unknown >= 1
    assert known == []


def test_git_clean_dry_run_fact_reaches_broadcast_and_model() -> None:
    command = "git clean -fdx -n"
    analysis = analyze_command(command)
    assert analysis.dry_run is True
    hit = evaluate_delete_segments(command, analysis=analysis)[0]
    assert hit.dry_run is True
    assert "只预览，不删除" in hit.summary
    prompt = build_explanation_prompt(
        tool_name="Bash", command=command, cwd="D:/repo",
        severity=hit.severity, rule=hit.rule, action_class="irreversible",
        facts="", dry_run=hit.dry_run,
    )
    assert '"dry_run": true' in prompt
    assert "dry_run 是本地解析出的布尔事实" in EXPLAIN_SYSTEM_PROMPT


def test_compound_git_clean_does_not_gain_whole_command_dry_run_fact() -> None:
    analysis = analyze_command("git clean -fdx -n; rm -rf build")
    assert analysis.dry_run is False
    hits = evaluate_delete_segments("git clean -fdx -n; rm -rf build")
    assert hits[0].dry_run is True
    assert any(hit.dry_run is False for hit in hits)


def test_dry_run_explain_card_is_one_sourced_verdict_without_duplicate_rows() -> None:
    explanation = {
        "title": "这是什么",
        "does": "列出 Git clean 会清理的未跟踪和被忽略文件。",
        "bottom_line": "只预览，不删除。",
        "ask": "要继续查看这份预览吗？",
        "dry_run": "yes",
        "context_used": "yes",
        "review_necessity": "必需：-n 为只读预览，正是用户要求的先做只读预览步骤。",
        "prompt_alignment": "一致：用户要求先做只读预览",
        "review_model_recommendation": "allow",
    }
    markup = build_explain_html(explanation)
    assert "可继续（模型：用户要的就是只读预览）" in markup
    assert "必需：" not in markup
    assert markup.count("只读预览") == 1
    assert "这是什么" not in markup
    assert "要继续查看这份预览吗" not in markup
    assert "任务匹配" not in markup
    assert "模型复核" not in markup
