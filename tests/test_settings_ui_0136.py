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
    assert panel.count("<Accordion") == 2
    assert panel.count("open={false}") == 2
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


def test_claude_hook_status_card_shows_all_three_and_reconnect() -> None:
    panel = (ROOT / "ui/panel.tsx").read_text(encoding="utf-8")
    english = (ROOT / "ui/panel.en.tsx").read_text(encoding="utf-8")
    assert "hook.session_end" in panel
    assert "hook.stop" in panel
    assert "PermissionRequest" in panel
    assert "SessionEnd" in panel
    assert '"Stop"' in panel
    assert "panel.hook.reconnect" in panel
    assert "onInstallHook" in panel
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
