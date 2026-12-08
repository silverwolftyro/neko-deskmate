"""Hook input-boundary and interpreter-resolution regressions."""
from __future__ import annotations

import subprocess
from pathlib import Path

from plugin.plugins.agent_deskmate import hook_relay, hooksetup


def test_invalid_utf8_decision_is_rejected_instead_of_replaced() -> None:
    assert hook_relay._valid_decision(b"\xff") is None


def test_invalid_utf8_request_is_forwarded_unchanged() -> None:
    body = b'{"tool_name":"Bash","tool_input":{"command":"\xff"}}'
    assert hook_relay._with_upstream(body) == body


def test_parse_relay_command_recognizes_python_executable_names() -> None:
    command = hooksetup.relay_command_for(
        r"C:\Python311\python.exe", r"D:\a b\hook_relay.py", 48921)
    parsed = hooksetup.parse_relay_command(command)
    assert parsed["script"] == r"D:\a b\hook_relay.py"
    assert parsed["port"] == 48921

    versioned = hooksetup.relay_command_for(
        "/usr/bin/python3.11", "/tmp/hook_relay.py", 48922)
    parsed = hooksetup.parse_relay_command(versioned)
    assert parsed["script"] == "/tmp/hook_relay.py"
    assert parsed["port"] == 48922


def test_selfcheck_uses_the_same_resolved_interpreter(monkeypatch, tmp_path: Path) -> None:
    script = tmp_path / "hook_relay.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    monkeypatch.setattr(hooksetup, "resolve_relay_interpreter", lambda: "resolved-python")
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(hooksetup.subprocess, "run", fake_run)
    assert hooksetup.selfcheck(script) == (True, "")
    assert captured["argv"][0] == "resolved-python"


def test_default_data_dir_is_shared_and_explicit() -> None:
    settings = Path(r"D:\demo\.claude\settings.json")
    assert hooksetup.default_data_dir(settings) == settings.parent / "agent_deskmate-data"
