"""统一模型连接解析与安全保存回归。"""
from __future__ import annotations

import asyncio
import json

import pytest
from plugin.plugins.agent_deskmate import (
    AgentDeskmatePlugin,
    ModelConnectionUpdate,
    NotificationSettingsUpdate,
    _advisor_from_config,
    _has_model_key,
    resolve_model_config,
)
from plugin.plugins.agent_deskmate.model_advice import ModelAdvisor


def test_model_section_is_the_primary_connection() -> None:
    config = {
        "model": {"protocol": "anthropic", "base_url": "https://model.test",
                  "api_key": "model-key", "model": "model-a"},
        "approval": {"api_key": "old-key"},
        "auto_review": {"api_key": "review-key"},
    }
    assert resolve_model_config(config) == {
        "protocol": "anthropic", "base_url": "https://model.test",
        "api_key": "model-key", "model": "model-a",
    }
    assert resolve_model_config(config, "review")["api_key"] == "review-key"


def test_legacy_approval_key_is_fallback_for_advice_and_review() -> None:
    config = {"approval": {"api_key": "old-key"}}
    assert resolve_model_config(config)["api_key"] == "old-key"
    assert resolve_model_config(config, "review")["api_key"] == "old-key"
    assert _has_model_key(config) is True


def test_review_overrides_are_optional_and_top_level_key_is_ignored() -> None:
    config = {
        "api_key": "must-not-be-used",
        "model": {"protocol": "anthropic", "base_url": "https://model.test",
                  "api_key": "model-key", "model": "model-a"},
        "auto_review": {"protocol": "", "base_url": "", "api_key": "", "model": ""},
    }
    advice = resolve_model_config(config)
    review = resolve_model_config(config, "review")
    assert advice == review
    assert advice["api_key"] == "model-key"
    assert advice["protocol"] == "anthropic"


def test_missing_sections_get_safe_defaults_but_still_need_key() -> None:
    connection = resolve_model_config({})
    assert connection == {
        "protocol": "openai",
        "base_url": "https://api.deepseek.com",
        "api_key": "",
        "model": "deepseek-chat",
    }
    advisor = _advisor_from_config({})
    assert advisor.configured() is False


def test_unknown_protocol_falls_back_to_openai() -> None:
    assert resolve_model_config({"model": {"protocol": "gibberish"}})["protocol"] == "openai"


def test_model_connection_input_marks_key_write_only() -> None:
    schema = ModelConnectionUpdate.model_json_schema()
    key = schema["properties"]["api_key"]
    assert key.get("writeOnly") is True
    assert "secret" not in repr(ModelConnectionUpdate(api_key="secret"))


class _Config:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}

    async def set(self, key: str, value: object, timeout: float = 0) -> None:
        self.values[key] = value


class _Approval:
    def __init__(self) -> None:
        self.reviewer = None

    def set_reviewer(self, reviewer) -> None:
        self.reviewer = reviewer


class _Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, message, *args) -> None:
        self.lines.append(message.format(*args))

    def error(self, message, *args) -> None:
        self.lines.append(message.format(*args))


def test_model_status_strips_url_userinfo() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host._advisor = ModelAdvisor(
        protocol="openai", base_url="https://user:pass@example.test/v1",
        api_key="secret", model="fake", enabled=True,
    )
    status = host._model_status()
    assert status["base_url"] == "https://example.test/v1"
    assert "secret" not in str(status)
    assert "pass" not in str(status)


@pytest.mark.parametrize("clear", [False, True])
def test_save_model_connection_never_echoes_key(clear: bool) -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = {}
    host._approval = _Approval()

    async def plugin_config():
        return host._last_config

    host._plugin_config = plugin_config
    host.logger = _Logger()
    result = asyncio.run(host.settings_set_model_connection(ModelConnectionUpdate(
        protocol="openai", base_url="https://example.test/v1", model="fake",
        api_key="" if clear else "super-secret", clear_api_key=clear,
    )))
    payload = json.dumps(result, ensure_ascii=False, default=str)
    assert "super-secret" not in payload
    assert "super-secret" not in json.dumps(host.logger.lines, ensure_ascii=False)
    if clear:
        assert host.config.values["agent_deskmate.model.api_key"] == ""
        assert host.config.values["agent_deskmate.approval.api_key"] == ""
        assert host.config.values["agent_deskmate.auto_review.api_key"] == ""
    else:
        assert host.config.values["agent_deskmate.model.api_key"] == "super-secret"


def test_notification_settings_update_only_provided_fields() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = {"progress": {"voice": True}}
    synced = []

    async def plugin_config():
        return host._last_config

    host._plugin_config = plugin_config
    host._sync_tracker_config = lambda config: synced.append(config)
    host.logger = _Logger()
    result = asyncio.run(host.settings_set_notifications(NotificationSettingsUpdate(
        boundary_notify=False, failure_profile="medium",
    )))
    assert "已保存" in str(result)
    assert host.config.values == {
        "agent_deskmate.progress.boundary_notify": False,
        "agent_deskmate.progress.failure_profile": "medium",
    }
    assert host._last_config["progress"]["voice"] is True
    assert synced == [host._last_config]


def test_notification_settings_reject_unknown_failure_profile() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    result = asyncio.run(host.settings_set_notifications(NotificationSettingsUpdate(
        failure_profile="extreme",
    )))
    assert host.config.values == {}
    assert "light / medium / heavy" in str(result)


def test_broadcast_review_requires_complete_reviewer_config() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = {
        "model": {"protocol": "openai", "base_url": "https://model.test",
                  "api_key": "k", "model": "m"},
        "auto_review": {"base_url": "file:///not-http"},
    }

    async def plugin_config():
        return host._last_config

    host._plugin_config = plugin_config
    host.logger = _Logger()
    result = asyncio.run(host.settings_set_broadcast_review(True))
    assert host.config.values == {}
    assert "base_url" in str(result)


def test_broadcast_review_accepts_valid_shared_connection() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host._last_config = {
        "model": {"protocol": "openai", "base_url": "https://model.test",
                  "api_key": "k", "model": "m"},
    }

    async def plugin_config():
        return host._last_config

    host._plugin_config = plugin_config
    host.logger = _Logger()
    result = asyncio.run(host.settings_set_broadcast_review(True))
    assert host.config.values["agent_deskmate.auto_review.enabled"] is True
    assert "已保存" in str(result)
