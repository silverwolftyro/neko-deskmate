"""Model connectivity runtime: advisor reuse, off-thread ping, and secret safety."""

from __future__ import annotations

import asyncio

from plugin.plugins.agent_deskmate.model_test_runtime import ModelTestDeps
from plugin.plugins.agent_deskmate.model_test_runtime import (
    test_model as run_test_model,
)


class _Logger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def info(self, message: str, *args: object) -> None:
        self.messages.append(message.format(*args))


class _Advisor:
    def __init__(self, result: dict[str, object]) -> None:
        self.result = result
        self.ping_calls = 0

    def ping(self) -> dict[str, object]:
        self.ping_calls += 1
        return self.result


class _Host:
    def __init__(self, advisor: object | None) -> None:
        self._advisor = advisor
        self._advice_pool = None
        self.logger = _Logger()
        self.config_reads = 0

    async def _plugin_config(self) -> dict[str, object]:
        self.config_reads += 1
        return {"model": {"api_key": "secret-fixture"}}


def _deps(factory) -> ModelTestDeps:
    return ModelTestDeps(
        advisor_from_config=factory,
        asyncio=asyncio,
        err=lambda error: ("err", str(error)),
        ok=lambda payload: ("ok", payload),
        sdk_error=lambda message: RuntimeError(message),
    )


def test_existing_advisor_is_reused_without_reading_config() -> None:
    advisor = _Advisor({"ok": True, "model": "m", "elapsed_ms": 1, "reply": "hi"})
    host = _Host(advisor)
    result = asyncio.run(run_test_model(host, _deps(lambda _config: advisor)))
    assert result[0] == "ok"
    assert host.config_reads == 0
    assert advisor.ping_calls == 1


def test_missing_advisor_is_built_from_config() -> None:
    advisor = _Advisor({"ok": True, "model": "m", "elapsed_ms": 1, "reply": "hi"})
    host = _Host(None)
    result = asyncio.run(run_test_model(host, _deps(lambda _config: advisor)))
    assert result[0] == "ok"
    assert host.config_reads == 1
    assert advisor.ping_calls == 1


def test_failure_returns_reason_without_state_or_secret() -> None:
    advisor = _Advisor({
        "ok": False,
        "state": "internal-state",
        "reason": "bad token",
        "api_key": "secret-fixture",
    })
    host = _Host(advisor)
    result = asyncio.run(run_test_model(host, _deps(lambda _config: advisor)))
    assert result[0] == "err"
    assert "bad token" in result[1]
    assert "internal-state" not in result[1]
    assert "secret-fixture" not in result[1]
    assert "secret-fixture" not in repr(host.logger.messages)
