"""Hook uninstall runtime: platform kwargs, off-thread calls, and failures."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from plugin.plugins.agent_deskmate.hook_lifecycle import (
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
        self.ctx = SimpleNamespace(
            call_chain=SimpleNamespace(origin=SimpleNamespace(kind="ui_action")))

    def data_path(self, name: str = "") -> Path:
        return self.root / "data" if not name else self.root / name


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
    result = asyncio.run(uninstall_claude_hook(
        _Host(tmp_path), deps, confirm=True, user_initiated=True))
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
    result = asyncio.run(uninstall_claude_hook(
        _Host(tmp_path), deps, confirm=True, user_initiated=True))
    assert result[0] == "err"
    assert "denied" in result[1]


def test_claude_uninstall_cleans_only_its_runtime_files(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    for name in ("input_guard.py", "input_guard_relay.py", "security_alert.py",
                 "hook_relay.py", ".agent_deskmate-relay-token"):
        (data / name).write_text("fixture", encoding="utf-8")
    (data / "audit.jsonl").write_text("keep", encoding="utf-8")
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    (tmp_path / "hooks.json").write_text("{}", encoding="utf-8")
    deps, _calls = _deps(tmp_path)
    result = asyncio.run(uninstall_claude_hook(
        _Host(tmp_path), deps, confirm=True, user_initiated=True))
    payload = result[1]
    assert payload["runtime_cleanup_complete"] is True
    assert set(payload["runtime_files_removed"]) == {
        "input_guard.py", "input_guard_relay.py", "security_alert.py",
        "hook_relay.py", ".agent_deskmate-relay-token",
    }
    assert (data / "audit.jsonl").read_text(encoding="utf-8") == "keep"


def test_shared_relay_is_kept_while_codex_hook_remains(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    for name in ("input_guard_relay.py", "hook_relay.py", ".agent_deskmate-relay-token"):
        (data / name).write_text("fixture", encoding="utf-8")
    (tmp_path / "hooks.json").write_text(json.dumps({
        "hooks": {"PermissionRequest": [{"hooks": [{
            "type": "command", "command": "hook_relay.py # neko-deskmate-approval-relay",
        }]}]},
    }), encoding="utf-8")
    deps, _calls = _deps(tmp_path)
    result = asyncio.run(uninstall_claude_hook(
        _Host(tmp_path), deps, confirm=True, user_initiated=True))
    assert result[1]["runtime_files_removed"] == ["input_guard_relay.py"]
    assert (data / "hook_relay.py").is_file()
    assert (data / ".agent_deskmate-relay-token").is_file()
