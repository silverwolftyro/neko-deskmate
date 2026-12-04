"""2026-12-04 上架前深审回归：文档、hook 兜底、B9 与敏感路径。"""
from __future__ import annotations

import json
import socket
import subprocess
from pathlib import Path

import pytest

from plugin.plugins.agent_deskmate.approval import (
    AUTH_SCOPE_REVIEW,
    ApprovalGateway,
    ApprovalRequest,
    PendingApproval,
)
from plugin.plugins.agent_deskmate.auto_review import (
    DECISION_ALLOW,
    OUTCOME_AUTO_ALLOW,
    RISK_LOW,
    Review,
)
from plugin.plugins.agent_deskmate.hooksetup import parse_relay_command, relay_command
from plugin.plugins.agent_deskmate.sensitive_paths import classify_sensitive_path

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def test_readme_has_user_quick_start() -> None:
    text = (PLUGIN_DIR / "README.md").read_text(encoding="utf-8")
    assert "Describe what this plugin does" not in text
    for heading in ("安装", "启动", "装配", "重启", "自检", "卸载"):
        assert heading in text


def test_relay_command_uses_failopen_runner(tmp_path: Path) -> None:
    script = tmp_path / "hook_relay.py"
    command = relay_command(script, 48921)
    assert " -c " in command
    parsed = parse_relay_command(command)
    assert parsed["script"] == str(script)
    assert parsed["port"] == 48921


def test_relay_command_missing_script_exits_zero(tmp_path: Path) -> None:
    command = relay_command(tmp_path / "missing_hook_relay.py", 48921)
    proc = subprocess.run(
        command, shell=True, input=b"{}", capture_output=True, timeout=15,
        check=False,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout.decode("utf-8")) == {}


class _Logger:
    def info(self, *_args):
        return

    def warning(self, *_args):
        return

    def error(self, *_args):
        return


class _Reviewer:
    enabled = True

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def review(self, **kwargs):
        self.calls.append(kwargs)
        return Review(OUTCOME_AUTO_ALLOW, risk=RISK_LOW,
                      decision=DECISION_ALLOW, reason="ok", model="m1")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_b9_never_reviews_non_shell_tools(tmp_path: Path) -> None:
    reviewer = _Reviewer()
    gateway = ApprovalGateway(
        _Logger(), port=_free_port(), reviewer=reviewer,
        authorization_path=tmp_path / "authorization.json",
    )
    gateway.grant_authorization((AUTH_SCOPE_REVIEW,))
    request = ApprovalRequest(
        session_id="s1", request_id="r1", tool_name="Write",
        tool_summary="Write: C:/Users/x/.claude/settings.json",
        full_command="C:/Users/x/.claude/settings.json",
        working_directory="D:/demo", has_command=False,
    )
    record = PendingApproval(request)
    record.severity = "notice"
    record.rule = ""
    record.action_class = "recoverable"
    record.risk_tier = "unknown"
    assert gateway._maybe_auto_allow(record) is False  # noqa: SLF001
    assert reviewer.calls == []


@pytest.mark.parametrize(
    ("target", "kind"),
    [
        ("~/.codex/auth.json", "credential"),
        (".credentials.json", "credential"),
        (".git-credentials", "credential"),
        ("~/.kube/config", "credential"),
        ("~/.docker/config.json", "credential"),
        ("~/.config/gh/hosts.yml", "credential"),
        ("~/.gnupg/secring.gpg", "credential"),
        ("~/.pgpass", "credential"),
        ("/tmp/server.key", "credential"),
        ("/tmp/server.pem", "credential"),
        ("~/.bash_history", "sensitive"),
        ("~/.zsh_history", "sensitive"),
        ("~/.envrc", "sensitive"),
    ],
)
def test_sensitive_paths_cover_review_gaps(target: str, kind: str) -> None:
    result = classify_sensitive_path(target, access="read")
    assert result is not None
    assert result.kind == kind


@pytest.mark.parametrize(
    "target",
    [
        "C:/Users/x/AppData/Local/N.E.K.O/plugins/agent_deskmate/data/hook_relay.py",
        "C:/Users/x/AppData/Local/N.E.K.O/plugins/agent_deskmate/data/.agent_deskmate-relay-token",
        "C:/Users/x/AppData/Local/N.E.K.O/plugins/agent_deskmate/data/authorization.json",
        "~/.claude/settings.json",
        "~/.codex/config.toml",
        ".mcp.json",
        "~/.claude/commands/review.md",
        "~/.claude/agents/helper.md",
    ],
)
def test_self_protection_covers_agent_and_plugin_state(target: str) -> None:
    result = classify_sensitive_path(target, access="write")
    assert result is not None
    assert result.kind == "self_protect"
