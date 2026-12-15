"""2026-12-01 误报回归：数据/未闭合命令不能播成真实删除。"""
from __future__ import annotations

from plugin.plugins.agent_deskmate import _hits_for_event
from plugin.plugins.agent_deskmate.commands import parse_uncertainty
from plugin.plugins.agent_deskmate.events import AGENT_CLAUDE_CODE, EVENT_TOOL_USE, UnifiedEvent
from plugin.plugins.agent_deskmate.rules import match_delete


def _event(command: str) -> UnifiedEvent:
    return UnifiedEvent(
        agent=AGENT_CLAUDE_CODE, session="s", event=EVENT_TOOL_USE,
        tool="Bash", summary=command, command=command, tool_use_id="t",
        ts="2026-12-01T00:00:00Z", source_type="assistant",
        working_directory=r"D:\demo",
    )


def test_python_code_string_is_opaque_to_shell_delete_rules() -> None:
    commands = [
        "python -c 'print(\"rm -rf ~\")'",
        "python -c \"cases = ['rm -rf ~','ls \\\"x\\\']\"",
        "node -e \"console.log('rm -rf ~')\"",
    ]
    for command in commands:
        assert match_delete(command) is None
        assert _hits_for_event(_event(command)) == []


def test_unclosed_heredoc_never_broadcasts_a_confirmed_delete() -> None:
    command = "python - <<'PY'\nrm -rf ~"
    assert parse_uncertainty(command)
    assert _hits_for_event(_event(command)) == []


def test_unclosed_mixed_quotes_never_broadcast_a_confirmed_delete() -> None:
    command = "python -c \"cases = [\n\"rm -rf ~\"\n'ls \"x'\n]"
    assert parse_uncertainty(command)
    assert _hits_for_event(_event(command)) == []


def test_closed_quoted_heredoc_remains_data() -> None:
    command = "python - <<'PY'\nrm -rf ~\nPY"
    assert match_delete(command) is None
    assert _hits_for_event(_event(command)) == []


def test_user_reported_fragment_is_not_broadcast_as_delete() -> None:
    command = "rm -rf ~','ls \"x"
    assert parse_uncertainty(command)
    assert _hits_for_event(_event(command)) == []


def test_real_shell_delete_still_broadcasts() -> None:
    command = "rm -rf build/"
    hits = _hits_for_event(_event(command))
    assert hits
    assert hits[0].rule == "delete"
