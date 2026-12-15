"""DSH plugin entry wiring: explicit confirmation and safe failures."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import plugin.plugins.agent_deskmate as deskmate
import pytest
from plugin.plugins.agent_deskmate import AgentDeskmatePlugin


def _host() -> AgentDeskmatePlugin:
    host = object.__new__(AgentDeskmatePlugin)
    host.logger = SimpleNamespace(warning=lambda *_args: None)
    return host


@pytest.mark.parametrize("kwargs", [{}, {"confirm": True}, {"user_initiated": True}])
def test_install_entry_rejects_missing_confirmation(monkeypatch, kwargs) -> None:
    called = False

    def forbidden(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("installer must not run")

    monkeypatch.setattr(deskmate, "install_action", forbidden)
    result = asyncio.run(_host().dsh_observer_install(**kwargs))
    assert result.is_err()
    assert result.error.code == "confirmation_required"
    assert called is False


def test_install_entry_offloads_confirmed_action(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def install(host, **kwargs):
        seen["host"] = host
        seen.update(kwargs)
        return {"ok": True, "message": "configured"}

    monkeypatch.setattr(deskmate, "install_action", install)
    host = _host()
    host.ctx = SimpleNamespace(call_chain=SimpleNamespace(
        origin=SimpleNamespace(kind="ui_action"),
    ))
    result = asyncio.run(host.dsh_observer_install(confirm=True, user_initiated=True))
    assert result.is_ok()
    assert result.value == {"ok": True, "message": "configured"}
    assert seen == {"host": host, "user_initiated": True, "confirm": True}


def test_install_entry_does_not_leak_unexpected_exception(monkeypatch) -> None:
    def fail(*_args, **_kwargs):
        raise RuntimeError("SECRET_TOKEN_CANARY")

    monkeypatch.setattr(deskmate, "install_action", fail)
    host = _host()
    host.ctx = SimpleNamespace(call_chain=SimpleNamespace(
        origin=SimpleNamespace(kind="ui_action"),
    ))
    result = asyncio.run(host.dsh_observer_install(confirm=True, user_initiated=True))
    assert result.is_err()
    assert result.error.code == "install_failed"
    assert "SECRET_TOKEN_CANARY" not in str(result.error)


def test_status_entry_degrades_without_paths_or_exception_text(monkeypatch) -> None:
    def fail(_host):
        raise RuntimeError("C:/private/path SECRET_TOKEN_CANARY")

    monkeypatch.setattr(deskmate, "dsh_status", fail)
    result = asyncio.run(_host().dsh_observer_status())
    assert result.is_ok()
    row = result.value
    assert row["state"] == "unavailable"
    assert row["reason"] == "status_failed"
    assert "detected" not in row
    assert "C:/private/path" not in repr(row)
    assert "SECRET_TOKEN_CANARY" not in repr(row)


def test_install_entry_rejects_model_self_call_even_with_flags(monkeypatch) -> None:
    called = False

    def forbidden(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("model self-call must not install")

    monkeypatch.setattr(deskmate, "install_action", forbidden)
    host = _host()
    host.ctx = SimpleNamespace(call_chain=SimpleNamespace(
        origin=SimpleNamespace(kind="plugin_self"),
    ))
    result = asyncio.run(host.dsh_observer_install(confirm=True, user_initiated=True))
    assert result.is_err()
    assert result.error.code == "confirmation_required"
    assert called is False


@pytest.mark.parametrize("kwargs", [{}, {"confirm": True}, {"user_initiated": True}])
def test_uninstall_entry_rejects_missing_confirmation(monkeypatch, kwargs) -> None:
    called = False

    def forbidden(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("uninstaller must not run")

    monkeypatch.setattr(deskmate, "uninstall_action", forbidden)
    result = asyncio.run(_host().dsh_observer_uninstall(**kwargs))
    assert result.is_err()
    assert result.error.code == "confirmation_required"
    assert called is False


def test_uninstall_entry_rejects_model_self_call_even_with_flags(monkeypatch) -> None:
    called = False

    def forbidden(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("model self-call must not uninstall")

    monkeypatch.setattr(deskmate, "uninstall_action", forbidden)
    host = _host()
    host.ctx = SimpleNamespace(call_chain=SimpleNamespace(
        origin=SimpleNamespace(kind="plugin_self"),
    ))
    result = asyncio.run(host.dsh_observer_uninstall(confirm=True, user_initiated=True))
    assert result.is_err()
    assert result.error.code == "confirmation_required"
    assert called is False


def test_uninstall_entry_offloads_confirmed_action(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def uninstall(host, **kwargs):
        seen["host"] = host
        seen.update(kwargs)
        return {"ok": True, "message": "uninstalled"}

    monkeypatch.setattr(deskmate, "uninstall_action", uninstall)
    host = _host()
    host.ctx = SimpleNamespace(call_chain=SimpleNamespace(
        origin=SimpleNamespace(kind="ui_action"),
    ))
    result = asyncio.run(host.dsh_observer_uninstall(confirm=True, user_initiated=True))
    assert result.is_ok()
    assert result.value == {"ok": True, "message": "uninstalled"}
    assert seen == {"host": host, "user_initiated": True, "confirm": True}
