"""2026-12-01 第二轮巡检：审批门与允许规则回归。"""
from __future__ import annotations

from plugin.plugins.agent_deskmate.allowrules import rule_key
from plugin.plugins.agent_deskmate.approval import (
    ACTION_CLASS_IRREVERSIBLE,
    AUTH_SCOPE_REVIEW,
    assess_risk,
    auto_review_gate,
)
from plugin.plugins.agent_deskmate.commands import parse_uncertainty, translate
from plugin.plugins.agent_deskmate.rules import l2_readonly_allowed


def test_irreversible_action_class_blocks_auto_review_even_at_warn() -> None:
    eligible, why = auto_review_gate(
        severity="warn", rule="delete", risk_tier="normal",
        action_class=ACTION_CLASS_IRREVERSIBLE, enabled=True,
        authorized_scopes=(AUTH_SCOPE_REVIEW,), command="rm -rf .git")
    assert eligible is False
    assert "不可恢复" in why


def test_output_redirect_cannot_inherit_a_delete_allow_rule() -> None:
    assert rule_key("rm -rf build/", action_class="recoverable",
                    working_directory=r"D:\demo") is not None
    assert rule_key("rm -rf build/ > important.txt", action_class="recoverable",
                    working_directory=r"D:\demo") is None


def test_escaped_command_name_is_uncertain_and_still_recognized_as_delete() -> None:
    command = r"r\m -rf .git"
    assert parse_uncertainty(command)
    assert assess_risk("Bash", {"command": command}, r"D:\demo")[1] == "delete"


def test_git_config_execution_hooks_are_not_readonly() -> None:
    for command in (
        "git -c core.fsmonitor=/tmp/pwn status",
        "git -c diff.external=/tmp/pwn diff",
    ):
        assert l2_readonly_allowed(command) is False
        facts = translate(command)
        assert facts.known is True
        assert facts.irreversible is True
