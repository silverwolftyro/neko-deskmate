"""0.6.136 设置页简化：静态结构与隐私回归。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

ROOT = Path(__file__).parents[1]


def test_settings_panel_uses_compact_structure_and_one_key_field() -> None:
    panel = (ROOT / "ui/panel.tsx").read_text(encoding="utf-8")
    english = (ROOT / "ui/panel.en.tsx").read_text(encoding="utf-8")
    assert "settings_set_model_connection" in panel
    assert "settings_set_notifications" in panel
    assert "PasswordInput" in panel
    assert "Accordion" in panel
    settings = panel.split("  const settingsTab = (", 1)[1].split("  const onAttentionAction =", 1)[0]
    assert settings.count("<Accordion") == 2
    assert settings.count("open={false}") == 2
    assert "去上面填 key" not in panel
    assert "去下面填 key" not in panel
    assert "panel.settings.elsewhere" not in panel
    assert 'const [apiKeyDraft, setApiKeyDraft] = useState("")' in panel
    assert english.endswith(panel)


def test_new_settings_copy_exists_in_both_locales() -> None:
    keys = (
        "panel.settings.notifications",
        "panel.settings.ai",
        "panel.settings.model_configured",
        "panel.settings.model_unconfigured",
        "panel.settings.model_key",
        "panel.settings.advanced",
        "panel.settings.debug",
    )
    for locale in ("zh-CN.json", "en.json"):
        data = json.loads((ROOT / "i18n" / locale).read_text(encoding="utf-8"))
        for key in keys:
            assert data.get(key), f"{locale} missing {key}"


# ── 任务卡 Hub 设置（stopped_retention）─────────────────────────────────────


def test_claude_hook_management_is_only_in_the_top_tab() -> None:
    panel = (ROOT / "ui" / "panel.tsx").read_text(encoding="utf-8")
    english = (ROOT / "ui" / "panel.en.tsx").read_text(encoding="utf-8")
    assert "panel.settings.claude_hooks" not in panel
    assert "PermissionRequest" in panel
    assert "SessionEnd" in panel
    assert '"Stop"' in panel
    assert 'hasAction("hook_manage_status")' in panel
    assert 'setTab("hooks")' not in panel
    assert "打开 Hook 管理" not in panel
    assert '"hook_manage_save"' in panel
    assert "panel.tab.hooks" in panel
    assert english.endswith(panel)


def test_claude_hook_status_i18n_exists_in_both_locales() -> None:
    keys = (
        "panel.settings.claude_hooks",
        "panel.settings.claude_hooks_help",
        "panel.hook.connection.approval",
        "panel.hook.connection.session_end",
        "panel.hook.connection.stop",
        "panel.hook.connected",
        "panel.hook.missing",
        "panel.hook.reconnect_required",
        "panel.hook.unknown",
        "panel.hook.reconnect",
        "panel.hook.connect_or_repair",
        "panel.hook.uninstall",
        "panel.hook.uninstall_title",
    )
    for locale in ("zh-CN.json", "en.json"):
        data = json.loads((ROOT / "i18n" / locale).read_text(encoding="utf-8"))
        for key in keys:
            assert data.get(key), f"{locale} missing {key}"


def test_hub_card_settings_action_exists_in_panel() -> None:
    panel = (ROOT / "ui/panel.tsx").read_text(encoding="utf-8")
    assert "settings_set_hub_cards" in panel


def test_hub_card_four_input_fields_exist() -> None:
    panel = (ROOT / "ui/panel.tsx").read_text(encoding="utf-8")
    assert "closedUserExitDraft" in panel
    assert "closedSessionClearDraft" in panel
    assert "closedUnknownDraft" in panel
    assert "backgroundSilenceDraft" in panel


def test_hub_card_i18n_keys_exist_in_both_locales() -> None:
    keys = (
        "panel.settings.hub_cards",
        "panel.settings.hub_cards_help",
        "panel.settings.closed_user_exit_seconds",
        "panel.settings.closed_session_clear_seconds",
        "panel.settings.closed_unknown_seconds",
        "panel.settings.background_silence_seconds",
        "panel.settings.background_silence_help",
        "panel.settings.hub_cards_invalid",
        "panel.settings.save_hub_cards",
        "entry.settings_set_hub_cards.name",
        "entry.settings_set_hub_cards.description",
    )
    for locale in ("zh-CN.json", "en.json"):
        data = json.loads((ROOT / "i18n" / locale).read_text(encoding="utf-8"))
        for key in keys:
            assert data.get(key), f"{locale} missing {key}"


# ── settings_set_hub_cards action 回归 ───────────────────────────────────────


class _Config:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}

    async def set(self, key: str, value: object, timeout: float = 0) -> None:
        self.values[key] = value


class _Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, message, *args) -> None:
        self.lines.append(message.format(*args))

    def error(self, message, *args) -> None:
        self.lines.append(message.format(*args))


def test_settings_set_hub_cards_partial_save() -> None:
    """只传 user_exit → 只写 user_exit，其余 progress 字段不受影响。"""
    from plugin.plugins.agent_deskmate import (
        AgentDeskmatePlugin,
        HubCardSettingsUpdate,
    )

    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = {"progress": {"voice": True, "failure_profile": "light"}}
    synced: list[dict] = []

    async def plugin_config():
        return host._last_config

    host._plugin_config = plugin_config
    host._sync_tracker_config = lambda cfg: synced.append(cfg)
    host.logger = _Logger()

    result = asyncio.run(host.settings_set_hub_cards(HubCardSettingsUpdate(
        closed_user_exit_seconds=30,
    )))
    assert "已保存" in str(result)
    assert host.config.values == {
        "agent_deskmate.progress.closed_user_exit_seconds": 30,
    }
    # 其余 progress 字段保留
    assert host._last_config["progress"]["voice"] is True
    assert host._last_config["progress"]["failure_profile"] == "light"
    # _sync_tracker_config 不调（只同步 _last_config）
    assert synced == []


def test_settings_set_hub_cards_rejects_out_of_range() -> None:
    """ge=0 / le=86400 由 Pydantic 兜住；越界值不写配置、返回错误。"""
    from plugin.plugins.agent_deskmate import (
        AgentDeskmatePlugin,
        HubCardSettingsUpdate,
    )
    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = {"progress": {}}

    async def plugin_config():
        return host._last_config

    host._plugin_config = plugin_config
    host.logger = _Logger()

    with pytest.raises(ValidationError):
        asyncio.run(host.settings_set_hub_cards(HubCardSettingsUpdate(
            closed_user_exit_seconds=99999,
        )))
    assert host.config.values == {}


def test_settings_set_hub_cards_rejects_negative() -> None:
    from plugin.plugins.agent_deskmate import (
        AgentDeskmatePlugin,
        HubCardSettingsUpdate,
    )
    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = {"progress": {}}

    async def plugin_config():
        return host._last_config

    host._plugin_config = plugin_config
    host.logger = _Logger()

    with pytest.raises(ValidationError):
        asyncio.run(host.settings_set_hub_cards(HubCardSettingsUpdate(
            closed_user_exit_seconds=-1,
        )))
    assert host.config.values == {}


def test_settings_set_hub_cards_rejects_non_integer_string() -> None:
    """strict=True 使字符串 "30" 也报错，只有整数通过。"""
    from plugin.plugins.agent_deskmate import (
        AgentDeskmatePlugin,
        HubCardSettingsUpdate,
    )
    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = {"progress": {}}

    async def plugin_config():
        return host._last_config

    host._plugin_config = plugin_config
    host.logger = _Logger()

    with pytest.raises(ValidationError):
        asyncio.run(host.settings_set_hub_cards(HubCardSettingsUpdate(
            closed_user_exit_seconds="30",  # type: ignore[arg-type]
        )))
    assert host.config.values == {}


def test_settings_set_hub_cards_does_not_rebuild_tracker() -> None:
    """保存任务卡设置只同步 _last_config，不重建 tracker。"""
    from plugin.plugins.agent_deskmate import (
        AgentDeskmatePlugin,
        HubCardSettingsUpdate,
    )

    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = {"progress": {}}
    synced: list[dict] = []

    async def plugin_config():
        return host._last_config

    host._plugin_config = plugin_config
    host._sync_tracker_config = lambda cfg: synced.append(cfg)
    host.logger = _Logger()

    result = asyncio.run(host.settings_set_hub_cards(HubCardSettingsUpdate(
        closed_user_exit_seconds=30,
        closed_session_clear_seconds=120,
        closed_unknown_seconds=600,
        background_silence_seconds=900,
    )))
    assert "已保存" in str(result)
    assert host.config.values["agent_deskmate.progress.background_silence_seconds"] == 900
    assert synced == [], "_sync_tracker_config must NOT be called for hub card settings"


def test_final_reply_selector_and_locales() -> None:
    panel = (ROOT / "ui/panel.tsx").read_text(encoding="utf-8")
    english = (ROOT / "ui/panel.en.tsx").read_text(encoding="utf-8")
    assert "panel.settings.final_reply_mode" in panel
    assert "final_reply_mode: value" in panel
    assert 'onRequestAuthorization("final_reply_cloud")' in panel
    assert "watchingFinalReplyAuth" not in panel
    assert "setTimeout(refresh, 2000)" not in panel
    switch = panel[panel.index("checked={state.notifications?.final_reply_completion"):]
    switch = switch[:switch.index("/>")]
    assert "disabled={!running || savingNotifications}" in switch
    assert "!state.final_reply?.signed" not in switch
    assert panel.index("panel.settings.final_reply_authorize") < panel.index(
        "panel.settings.final_reply_completion\",")
    assert english.endswith(panel)
    for locale in ("zh-CN.json", "en.json"):
        data = json.loads((ROOT / "i18n" / locale).read_text(encoding="utf-8"))
        for suffix in ("", "_help", ".off", ".privacy", ".info"):
            assert data.get("panel.settings.final_reply_mode" + suffix)
        assert data.get("panel.settings.final_reply_authorize")


def test_final_reply_panel_state_exposes_independent_authorization() -> None:
    from plugin.plugins.agent_deskmate.panel_state import build_panel_state

    base = dict(running=True, hook={"state": "ok"}, roots=["D:/work"],
                api_key_set=False, auto_review_enabled=False,
                authorized_scopes=[], explain_verbosity="standard",
                warning_emphasis="all", warning_first_n=3,
                sessions=[], approvals=[], now=1.0,
                notifications={"final_reply_mode": "info"})
    missing_key = build_panel_state(**base)
    assert missing_key["final_reply"] == {"mode": "info", "signed": False}
    assert any(item["tone"] == "warning" and "密钥" in item["title"]
               for item in missing_key["attention"])
    base.update(api_key_set=True)
    unsigned = build_panel_state(**base)
    auth = [item for item in unsigned["attention"]
            if item.get("action") == "approval_authorize"]
    assert auth and auth[0]["action_scopes"] == "final_reply_cloud"
    signed = build_panel_state(**dict(base, authorized_scopes=["final_reply_cloud"]))
    assert signed["final_reply"]["signed"] is True
    assert not any(item.get("action_scopes") == "final_reply_cloud"
                   for item in signed["attention"])


def test_settings_set_hub_cards_saves_stage_mode() -> None:
    from plugin.plugins.agent_deskmate import (
        AgentDeskmatePlugin,
        HubCardSettingsUpdate,
    )

    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = {"progress": {}}

    async def plugin_config():
        return host._last_config

    host._plugin_config = plugin_config
    host.logger = _Logger()
    result = asyncio.run(host.settings_set_hub_cards(HubCardSettingsUpdate(
        hub_task_card_mode="tree",
        hub_intent_mode="stage",
        hub_tool_name_mode="both",
        hub_detail_natural=True,
        hub_detail_stage=False,
        hub_detail_concise=True,
    )))
    assert "已保存" in str(result)
    assert host.config.values == {
        "agent_deskmate.progress.hub_task_card_mode": "tree",
        "agent_deskmate.progress.hub_intent_mode": "stage",
        "agent_deskmate.progress.hub_tool_name_mode": "both",
        "agent_deskmate.progress.hub_detail_natural": True,
        "agent_deskmate.progress.hub_detail_stage": False,
        "agent_deskmate.progress.hub_detail_concise": True,
    }
    assert host._last_config["progress"]["hub_task_card_mode"] == "tree"
    assert host._last_config["progress"]["hub_tool_name_mode"] == "both"
    assert host._last_config["progress"]["hub_detail_natural"] is True
    assert host._last_config["progress"]["hub_detail_stage"] is False
    assert host._last_config["progress"]["hub_detail_concise"] is True


def test_hub_card_mode_selector_replaces_obsolete_stage_controls() -> None:
    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    for name in ("ui/panel.tsx", "ui/panel.en.tsx"):
        panel = (root / name).read_text(encoding="utf-8")
        assert "panel.settings.hub_task_card_mode" in panel
        assert "hub_task_card_mode: hubTaskCardModeDraft" in panel
        assert 'value: "minimal"' in panel and 'value: "tree"' in panel
        assert "panel.settings.hub_intent_mode" not in panel
        assert "hub_intent_mode: hubIntentModeDraft" not in panel
        assert "hub_tool_name_mode: hubToolNameModeDraft" not in panel
        assert "hub_detail_natural: hubDetailNaturalDraft" not in panel
        assert "hub_recent_behavior: hubRecentBehaviorDraft" not in panel



def test_recent_behavior_setting_is_default_off_and_persisted() -> None:
    from plugin.plugins.agent_deskmate import (
        AgentDeskmatePlugin,
        HubCardSettingsUpdate,
    )
    from plugin.plugins.agent_deskmate.configuration import _hub_recent_behavior

    assert _hub_recent_behavior({"progress": {}}) is False
    assert _hub_recent_behavior({"progress": {"hub_recent_behavior": True}}) is True
    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = {"progress": {}}
    host.logger = _Logger()
    result = asyncio.run(host.settings_set_hub_cards(HubCardSettingsUpdate(
        hub_recent_behavior=True,
    )))
    assert "已保存" in str(result)
    assert host.config.values == {
        "agent_deskmate.progress.hub_recent_behavior": True,
    }
    assert host._last_config["progress"]["hub_recent_behavior"] is True


def test_recent_behavior_control_is_removed_but_config_remains_compatible() -> None:
    panel = (ROOT / "ui/panel.tsx").read_text(encoding="utf-8")
    english = (ROOT / "ui/panel.en.tsx").read_text(encoding="utf-8")
    assert "hub_recent_behavior: hubRecentBehaviorDraft" not in panel
    assert "panel.settings.hub_recent_behavior_help" not in panel
    assert english.endswith(panel)
    for locale in ("zh-CN.json", "en.json"):
        data = json.loads((ROOT / "i18n" / locale).read_text(encoding="utf-8"))
        assert data.get("panel.settings.hub_recent_behavior")
        assert data.get("panel.settings.hub_recent_behavior_help")
