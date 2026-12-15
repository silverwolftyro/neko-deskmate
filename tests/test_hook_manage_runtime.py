"""Unified Hook manager applies panel selections and rejects self-calls."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from plugin.plugins.agent_deskmate.hook_lifecycle import (
    HookManageDeps,
    manage_hook_save,
    manage_hook_status,
)


class _Result:
    def __init__(self, err: bool = False, value=None):
        self._err = err
        self.value = value

    def is_err(self):
        return self._err


def _host(tmp_path, *, origin="ui_action"):
    async def install(**_kwargs):
        return _Result(value={"ok": True})

    async def uninstall(**_kwargs):
        return _Result(value={"ok": True})

    return SimpleNamespace(
        ctx=SimpleNamespace(call_chain=SimpleNamespace(
            origin=SimpleNamespace(kind=origin))),
        _approval=SimpleNamespace(port=48921),
        plugin_dir=tmp_path,
        data_path=lambda *parts: tmp_path.joinpath(*parts),
        codex_hook_install=install,
        codex_hook_uninstall=uninstall,
    )


def _deps(tmp_path, *, codex_state="not_configured"):
    calls = []

    def install(*args, **kwargs):
        calls.append((args, kwargs))
        return {"ok": True}

    return HookManageDeps(
        installed_hook_events=lambda **kwargs: [],
        install_hook=install,
        settings_path=lambda: tmp_path / "settings.json",
        codex_hook_status_of=lambda **kwargs: {"state": codex_state},
        codex_hooks_path=lambda: tmp_path / "hooks.json",
        cleanup_runtime_files=lambda host, *, claude_removed: ([], []),
        asyncio=asyncio,
        err=lambda error: _Result(True, error),
        ok=lambda value: _Result(False, value),
        sdk_error=lambda message: RuntimeError(message),
    ), calls


def test_status_lists_available_and_installed_hooks(tmp_path) -> None:
    deps, _ = _deps(tmp_path, codex_state="ready")
    result = asyncio.run(manage_hook_status(_host(tmp_path), deps))
    assert result.is_err() is False
    assert "PermissionRequest" in result.value["claude"]["available"]
    assert result.value["codex"]["installed"] is True


def test_save_rejects_model_self_call(tmp_path) -> None:
    deps, calls = _deps(tmp_path)
    result = asyncio.run(manage_hook_save(
        _host(tmp_path, origin="plugin_self"), deps,
        claude_events=["PermissionRequest"], codex=False,
        confirm=True, user_initiated=True,
    ))
    assert result.is_err() is True
    assert calls == []


def test_save_passes_only_selected_events(tmp_path) -> None:
    deps, calls = _deps(tmp_path)
    result = asyncio.run(manage_hook_save(
        _host(tmp_path), deps,
        claude_events=["PermissionRequest", "PostToolUse"], codex=False,
        confirm=True, user_initiated=True,
    ))
    assert result.is_err() is False, result.value
    assert calls[0][1]["selected_events"] == {"PermissionRequest", "PostToolUse"}
    assert result.value["claude_installed"] == ["PermissionRequest", "PostToolUse"]
