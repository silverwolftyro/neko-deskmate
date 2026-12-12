"""Voice settings leaf behavior: gates, persistence, and no state reset."""

from __future__ import annotations

import asyncio

from plugin.plugins.agent_deskmate.voice_settings import VoiceSettingsDeps, set_voice


class _Config:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, object, float]] = []

    async def set(self, key: str, value: object, *, timeout: float) -> None:
        self.calls.append((key, value, timeout))
        if self.fail:
            raise OSError("secret fixture detail")


class _Logger:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.infos: list[str] = []

    def error(self, message: str, *args: object) -> None:
        self.errors.append(message.format(*args))

    def info(self, message: str, *args: object) -> None:
        self.infos.append(message.format(*args))


class _Host:
    def __init__(self, config: _Config) -> None:
        self.config = config
        self.logger = _Logger()
        self.config_reads = 0

    async def _plugin_config(self) -> dict[str, object]:
        self.config_reads += 1
        return {}


def _deps(has_key: bool) -> VoiceSettingsDeps:
    return VoiceSettingsDeps(
        err=lambda error: ("err", str(error)),
        ok=lambda payload: ("ok", payload),
        sdk_error=lambda message: RuntimeError(message),
        has_model_key=lambda _config: has_key,
    )


def test_enable_with_key_reads_config_and_persists() -> None:
    config = _Config()
    host = _Host(config)
    result = asyncio.run(set_voice(host, True, _deps(True)))
    assert result[0] == "ok"
    assert host.config_reads == 1
    assert config.calls == [("agent_deskmate.progress.voice", True, 5.0)]


def test_disable_without_key_does_not_read_config() -> None:
    config = _Config()
    host = _Host(config)
    result = asyncio.run(set_voice(host, False, _deps(False)))
    assert result[0] == "ok"
    assert host.config_reads == 0
    assert config.calls == [("agent_deskmate.progress.voice", False, 5.0)]


def test_enable_without_key_is_rejected_before_write() -> None:
    config = _Config()
    host = _Host(config)
    result = asyncio.run(set_voice(host, True, _deps(False)))
    assert result[0] == "err"
    assert host.config_reads == 1
    assert config.calls == []


def test_write_failure_exposes_only_exception_type() -> None:
    config = _Config(fail=True)
    host = _Host(config)
    result = asyncio.run(set_voice(host, False, _deps(False)))
    assert result[0] == "err"
    assert "OSError" in result[1]
    assert "secret fixture detail" not in result[1]
    assert host.config_reads == 0
