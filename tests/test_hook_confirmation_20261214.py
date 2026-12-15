"""Claude Code hook install/uninstall must require explicit UI confirmation."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from plugin.plugins.agent_deskmate import hook_lifecycle


class _Logger:
    def info(self, *_args):
        pass

    def error(self, *_args):
        pass


def _host(origin: str):
    return SimpleNamespace(
        ctx=SimpleNamespace(
            call_chain=SimpleNamespace(origin=SimpleNamespace(kind=origin))),
        _approval=SimpleNamespace(port=48921),
        logger=_Logger(),
        plugin_dir=Path("plugin"),
        data_path=lambda *_parts: Path("data"),
    )


def _install_deps(called):
    def fake_install(*_args, **_kwargs):
        called.append(True)
        return {"ok": True, "settings_file": "settings.json", "command": "cmd"}

    return hook_lifecycle.HookInstallDeps(
        input_guard_version_supported=lambda _version: True,
        claude_code_version=lambda: "2.1.337",
        asyncio=asyncio,
        install_hook=fake_install,
        settings_path=lambda: Path("settings.json"),
        err=lambda error: ("err", error),
        ok=lambda value: ("ok", value),
        sdk_error=lambda message, code=None: SimpleNamespace(message=message, code=code),
    )


def _uninstall_deps(called):
    def fake_uninstall(**_kwargs):
        called.append(True)
        return {"ok": True, "settings_file": "settings.json", "removed": 8}

    return hook_lifecycle.HookUninstallDeps(
        uninstall_hook=fake_uninstall,
        settings_path=lambda: Path("settings.json"),
        uninstall_config=lambda *_args, **_kwargs: {},
        codex_hooks_path=lambda: Path("hooks.json"),
        asyncio=asyncio,
        err=lambda error: ("err", error),
        ok=lambda value: ("ok", value),
        sdk_error=lambda message, code=None: SimpleNamespace(message=message, code=code),
    )


def test_hook_install_rejects_non_ui_call() -> None:
    called = []
    result = asyncio.run(hook_lifecycle.install_claude_hook(
        _host("plugin_entry"), _install_deps(called),
        confirm=True, user_initiated=True))
    assert called == []
    assert result[0] == "err"
    assert "需要用户在面板明确确认" in result[1].message


def test_hook_uninstall_rejects_non_ui_call() -> None:
    called = []
    result = asyncio.run(hook_lifecycle.uninstall_claude_hook(
        _host("plugin_entry"), _uninstall_deps(called),
        confirm=True, user_initiated=True))
    assert called == []
    assert result[0] == "err"
    assert "需要用户在面板明确确认" in result[1].message


def test_hook_install_accepts_confirmed_ui_call() -> None:
    called = []
    result = asyncio.run(hook_lifecycle.install_claude_hook(
        _host("ui_action"), _install_deps(called),
        confirm=True, user_initiated=True))
    assert called == [True]
    assert result[0] == "ok"


def test_hook_uninstall_accepts_confirmed_ui_call() -> None:
    called = []
    result = asyncio.run(hook_lifecycle.uninstall_claude_hook(
        _host("ui_action"), _uninstall_deps(called),
        confirm=True, user_initiated=True))
    assert called == [True]
    assert result[0] == "ok"
