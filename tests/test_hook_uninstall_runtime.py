"""Hook uninstall runtime: platform kwargs, off-thread calls, and failures."""

from __future__ import annotations

import asyncio
from pathlib import Path

from plugin.plugins.agent_deskmate.hook_uninstall_runtime import (
    HookUninstallDeps,
    uninstall_claude_hook,
    uninstall_codex_hook,
)


class _Logger:
    def error(self, *_args, **_kwargs) -> None:
        pass

    def info(self, *_args, **_kwargs) -> None:
        pass


class _Host:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.logger = _Logger()

    def data_path(self, name: str) -> Path:
        return self.root / name


def _deps(root: Path, *, claude_result=None, codex_result=None):
    calls = {"claude": [], "codex": []}

    def uninstall_hook(**kwargs):
        calls["claude"].append(kwargs)
        return claude_result or {
            "ok": True, "settings_file": "settings.json", "removed": 1,
        }

    def uninstall_config(config, **kwargs):
        calls["codex"].append((config, kwargs))
        return codex_result or {
            "ok": True, "config_file": "hooks.json", "removed": 1,
            "trust_removed": True,
        }

    deps = HookUninstallDeps(
        uninstall_hook=uninstall_hook,
        settings_path=lambda: root / "settings.json",
        uninstall_config=uninstall_config,
        codex_hooks_path=lambda: root / "hooks.json",
        asyncio=asyncio,
        err=lambda error: ("err", str(error)),
        ok=lambda payload: ("ok", payload),
        sdk_error=lambda message: RuntimeError(message),
    )
    return deps, calls


def test_claude_uninstall_passes_only_settings_and_backup(tmp_path: Path) -> None:
    deps, calls = _deps(tmp_path)
    result = asyncio.run(uninstall_claude_hook(_Host(tmp_path), deps))
    assert result[0] == "ok"
    assert calls["claude"] == [{
        "settings": tmp_path / "settings.json",
        "backup_dir": tmp_path / "hook-backups",
    }]


def test_codex_uninstall_passes_toml_path(tmp_path: Path) -> None:
    deps, calls = _deps(tmp_path)
    result = asyncio.run(uninstall_codex_hook(_Host(tmp_path), deps))
    assert result[0] == "ok"
    config, kwargs = calls["codex"][0]
    assert config == tmp_path / "hooks.json"
    assert kwargs["toml_path"] == tmp_path / "config.toml"
    assert kwargs["backup_dir"] == tmp_path / "hook-backups"


def test_uninstall_failure_returns_error(tmp_path: Path) -> None:
    deps, _calls = _deps(tmp_path, claude_result={"ok": False, "reason": "denied"})
    result = asyncio.run(uninstall_claude_hook(_Host(tmp_path), deps))
    assert result[0] == "err"
    assert "denied" in result[1]
