"""Agent TUI 交互工具不得进入插件审批。"""

from __future__ import annotations

import logging

import pytest

from plugin.plugins.agent_deskmate.approval import (
    ApprovalGateway,
    is_user_interaction_tool,
)


@pytest.mark.parametrize("payload", [
    {"tool_name": "AskUserQuestion"},
    {"tool_name": " AskUserQuestion ", "tool_input": {"question": "rm -rf ~"}},
    {"tool_name": "AskUserQuestion", "tool_input": {"answers": {"x": "allow"}}},
])
def test_user_interaction_tool_is_recognized(payload: dict) -> None:
    assert is_user_interaction_tool(payload) is True


@pytest.mark.parametrize("payload", [
    None,
    {},
    {"tool_name": "Bash"},
    {"tool_name": "askuserquestion"},
    {"tool_name": "Write"},
    {"tool_name": "Edit"},
    {"tool_name": "UnknownTool"},
])
def test_other_tools_are_not_passthrough(payload: object) -> None:
    assert is_user_interaction_tool(payload) is False


def test_gateway_does_not_create_pending_for_user_interaction_tool() -> None:
    gateway = ApprovalGateway(logging.getLogger(__name__), timeout_seconds=0.1)
    assert gateway.submit({
        "tool_name": "AskUserQuestion",
        "tool_input": {"question": "Continue?"},
        "session_id": "s1",
    }) is None
    assert gateway.snapshot() == []
    assert gateway.undecided_count() == 0


def test_cleanup_returns_legacy_interaction_pending_without_a_decision() -> None:
    from plugin.plugins.agent_deskmate.approval import ApprovalRequest, PendingApproval

    gateway = ApprovalGateway(logging.getLogger(__name__), timeout_seconds=0.1)
    record = PendingApproval(ApprovalRequest(
        request_id="legacy", session_id="s1", tool_name="AskUserQuestion",
    ))
    gateway._records[record.key] = record  # noqa: SLF001
    assert gateway.cleanup_user_interaction_pending() == 1
    assert record.decided_by == "expired"
    assert record.decision is None
    assert record.event.is_set()
    assert gateway.undecided_count() == 0
    assert gateway.audit_rows() == []
