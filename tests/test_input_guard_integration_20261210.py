"""A2619 cross-module regressions: Hook, Hub, settings and command facts."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

from plugin.plugins.agent_deskmate import hooksetup
from plugin.plugins.agent_deskmate.approval import classify_command
from plugin.plugins.agent_deskmate.command_facts import analyze_command
from plugin.plugins.agent_deskmate.command_types import SAFETY_INPUT_CONTROL
from plugin.plugins.agent_deskmate.hookhealth import (
    OK,
    classify_input_guard_hook,
)
from plugin.plugins.agent_deskmate.input_control_guard import InputControlGuard
from plugin.plugins.agent_deskmate.input_control_store import InputControlStore
from plugin.plugins.agent_deskmate.waiting_view import (
    InputGuardRow,
    WaitingState,
    build_waiting_actions,
    build_waiting_html,
)

ROOT = Path(__file__).resolve().parents[1]


def test_guard_hook_events_are_installed_and_removed(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    backups = tmp_path / "backups"
    data = tmp_path / "data"
    installed = hooksetup.install_hook(
        ROOT, 48921, settings=settings, backup_dir=backups, data_dir=data)
    assert installed["ok"] is True
    payload = json.loads(settings.read_text(encoding="utf-8"))
    hooks = payload["hooks"]
    pre = next(
        hook for group in hooks[hooksetup.PRE_TOOL_EVENT_NAME]
        for hook in group["hooks"]
        if hooksetup.INPUT_GUARD_MARKER in hook["command"]
    )
    skill = next(
        hook for group in hooks[hooksetup.PRE_SKILL_EVENT_NAME]
        for hook in group["hooks"]
        if hooksetup.INPUT_GUARD_MARKER in hook["command"]
    )
    assert any(group.get("matcher") == ".*" and pre in group["hooks"]
               for group in hooks[hooksetup.PRE_TOOL_EVENT_NAME])
    assert pre["onFailure"] == "continue"
    assert skill["onFailure"] == "continue"
    assert hooksetup.INPUT_GUARD_MARKER in pre["command"]
    assert hooksetup.INPUT_GUARD_MARKER in skill["command"]
    assert f"--event {hooksetup.PRE_TOOL_EVENT_NAME}" in pre["command"]
    assert f"--event {hooksetup.PRE_SKILL_EVENT_NAME}" in skill["command"]
    for event in (hooksetup.POST_TOOL_EVENT_NAME,
                  hooksetup.POST_TOOL_FAILURE_EVENT_NAME,
                  hooksetup.USER_PROMPT_EVENT_NAME):
        assert hooksetup.INPUT_GUARD_MARKER in hooks[event][0]["hooks"][0]["command"]
    assert (data / hooksetup.INPUT_GUARD_POLICY_NAME).read_bytes() == (
        ROOT / hooksetup.INPUT_GUARD_POLICY_NAME).read_bytes()
    removed = hooksetup.uninstall_hook(settings=settings, backup_dir=backups)
    assert removed["ok"] is True
    assert removed["removed"] == 8


def test_guard_health_requires_skill_command_hook(tmp_path: Path) -> None:
    script = tmp_path / "input_guard_relay.py"
    script.write_text("# stub", encoding="utf-8")
    installed = {
        "script": str(script), "port": 48921,
        "command": f"python {script} 48921 # {hooksetup.INPUT_GUARD_MARKER}",
    }
    health = classify_input_guard_hook(
        installed, target="settings.json", expected_port=48921,
        version_supported=True, script_current=True,
        require_skill=True, skill_installed=None,
    )
    assert health.state != OK
    assert health.action == "hook_install"


def test_timeout_layers_fail_open_quickly() -> None:
    from plugin.plugins.agent_deskmate.input_guard_relay import PRE_TIMEOUT

    assert PRE_TIMEOUT <= 3
    assert PRE_TIMEOUT < hooksetup.INPUT_GUARD_TIMEOUT_SECONDS <= 15


def test_hub_renders_guard_without_session_cards() -> None:
    row = InputGuardRow(
        incident_id="inc1", agent="claude-code", session="s1",
        state="unconfirmed", summary="检测到键鼠注入命令",
        action="键盘 / 鼠标输入注入", target="当前桌面",
        created_at=1.0, updated_at=2.0, input_digest="a" * 64,
        cancel_result="unconfirmed",
    )
    state = WaitingState(cards=(), notices=(), input_guard=(row,))
    html = build_waiting_html(state)
    assert 'class="input-guard unconfirmed"' in html
    assert "N.E.K.O 同桌猫 · 检测到键鼠相关调用（未阻断）" in html
    assert "插件只告警，不自动阻止" in html
    assert "input_guard_allow_inc1" not in html
    assert "撤销后续授权" not in html
    assert "已知晓，收起警示" in html


def test_hub_ack_action_binds_incident():
    row = InputGuardRow(
        incident_id="inc1b", agent="claude-code", session="s1",
        state="unconfirmed", summary="检测到键鼠注入命令",
        action="键盘 / 鼠标输入注入", target="当前桌面",
        created_at=1.0, updated_at=2.0, input_digest="a" * 64,
        cancel_result="unconfirmed",
    )
    state = WaitingState(cards=(), notices=(), input_guard=(row,))
    action = build_waiting_actions(state)["input_guard_ack_inc1b"]
    assert action["entry"] == "input_guard_ack"
    assert action["args"] == {"incident_id": "inc1b"}


def test_hub_does_not_offer_automatic_authorization_actions() -> None:
    row = InputGuardRow(
        incident_id="inc2", agent="claude-code", session="s1",
        state="pending", summary="检测到键鼠注入命令",
        action="键盘 / 鼠标输入注入", target="当前桌面",
        created_at=1.0, updated_at=2.0, input_digest="b" * 64,
    )
    state = WaitingState(cards=(), notices=(), input_guard=(row,))
    actions = build_waiting_actions(state)
    assert "input_guard_allow_inc2" not in actions
    assert "input_guard_deny_inc2" not in actions


def test_input_control_command_fact_is_critical() -> None:
    command = "python -c 'import pyautogui; pyautogui.click(1, 2)'"
    analysis = analyze_command(command)
    assert any(fact.safety_rule == SAFETY_INPUT_CONTROL for fact in analysis.actions)
    result = classify_command(command, None, analysis=analysis)
    assert result.severity == "critical"
    assert result.rule == SAFETY_INPUT_CONTROL


def test_session_end_preserves_unconfirmed_stop(tmp_path: Path) -> None:
    guard = InputControlGuard(InputControlStore(tmp_path / "incidents.json"))
    guard.store.upsert({
        "incident_id": "inc3", "agent": "claude-code", "session_id": "s1",
        "tool_use_id": "tu3", "state": "revoked", "decision": "deny",
        "cancel_result": "unconfirmed", "created_at": 1.0, "updated_at": 1.0,
    })
    guard.session_end("claude-code", "s1")
    row = guard.store.get("inc3")
    assert row is not None
    assert row["state"] == "revoked"
    assert row["cancel_result"] == "unconfirmed"


def test_allow_action_rejects_foreign_view() -> None:
    from plugin.plugins.agent_deskmate import AgentDeskmatePlugin

    host = object.__new__(AgentDeskmatePlugin)
    host._waiting_view_id = "current"
    host._input_guard = MagicMock()
    result = asyncio.run(host.input_guard_decide(
        "inc4", "allow", "c" * 64, {"view_id": "other"}))
    assert "当前任务卡视图" in str(result)
    host._input_guard.authorize_once.assert_not_called()


def test_relay_selfcheck_confirms_transport_only(monkeypatch) -> None:
    from plugin.plugins.agent_deskmate import input_guard_relay as relay

    emitted: list[dict] = []
    monkeypatch.setattr(relay, "_emit", emitted.append)
    assert relay.main(["--selfcheck"]) == 0
    assert emitted[0]["transport_only"] is True


def test_input_guard_settings_validate_bounds() -> None:
    import pytest
    from plugin.plugins.agent_deskmate import HubCardSettingsUpdate
    from pydantic import ValidationError

    HubCardSettingsUpdate(
        input_guard_timeout_seconds=1,
        input_guard_active_lease_seconds=3600,
    )
    with pytest.raises(ValidationError):
        HubCardSettingsUpdate(input_guard_timeout_seconds=241)
    with pytest.raises(ValidationError):
        HubCardSettingsUpdate(input_guard_active_lease_seconds=3601)


def test_saving_hub_settings_updates_live_guard() -> None:
    from types import SimpleNamespace

    from plugin.plugins.agent_deskmate import AgentDeskmatePlugin, HubCardSettingsUpdate

    class Config:
        def __init__(self) -> None:
            self.values: dict[str, object] = {}

        async def set(self, key: str, value: object, *, timeout: float) -> None:
            self.values[key] = value

    host = object.__new__(AgentDeskmatePlugin)
    host.config = Config()
    host._last_config = {"progress": {}}
    host._input_guard = SimpleNamespace(
        enabled=True, timeout_seconds=120.0, active_lease_seconds=600.0)
    host.logger = MagicMock()
    result = asyncio.run(host.settings_set_hub_cards(HubCardSettingsUpdate(
        input_guard_timeout_seconds=60,
        input_guard_active_lease_seconds=300,
        input_guard_emergency_backend="off",
    )))
    assert "已保存" in str(result)
    assert host._input_guard.timeout_seconds == 60.0
    assert host._input_guard.active_lease_seconds == 300.0


def test_panel_state_surfaces_unresolved_guard() -> None:
    from plugin.plugins.agent_deskmate.panel_state import build_panel_state

    state = build_panel_state(
        running=True, hook={"state": "ok"}, roots=["D:/work"], api_key_set=False,
        auto_review_enabled=False, authorized_scopes=[], explain_verbosity="brief",
        warning_emphasis="all", warning_first_n=3, sessions=[], approvals=[],
        now=1.0, input_guard=[{"state": "active"}],
    )
    assert any(item["tone"] == "danger" and "键鼠接管防护" in item["title"]
               for item in state["attention"])
