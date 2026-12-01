"""2026-12-01 第二轮巡检：hook 装配与原子写回归。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from plugin.plugins.agent_deskmate import codex_hooksetup, hooksetup

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def test_install_preserves_foreign_handler_in_mixed_group(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({
        "hooks": {"PermissionRequest": [{
            "matcher": "",
            "hooks": [
                {"type": "command", "command": "echo foreign"},
                {"type": "command", "command": "python old.py --marker " + hooksetup.RELAY_MARKER},
            ],
        }]},
    }), encoding="utf-8")
    result = hooksetup.install_hook(
        PLUGIN_DIR, 48921, settings=settings,
        data_dir=tmp_path / "data", backup_dir=tmp_path / "backups")
    assert result["ok"] is True, result
    data, error = hooksetup.read_settings(settings)
    assert error == ""
    hooks = [hook for entry in data["hooks"]["PermissionRequest"]
             for hook in entry["hooks"]]
    assert any(hook.get("command") == "echo foreign" for hook in hooks)
    assert sum(hooksetup.is_our_hook(hook) for hook in hooks) == 1


def test_cc_install_aborts_when_settings_change_during_backup(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text('{"model": "old"}\n', encoding="utf-8")
    real_backup = hooksetup._backup

    def backup_then_change(path: Path, backup_dir: object):
        backup = real_backup(path, backup_dir)
        path.write_text('{"model": "changed"}\n', encoding="utf-8")
        return backup

    monkeypatch.setattr(hooksetup, "_backup", backup_then_change)
    result = hooksetup.install_hook(
        PLUGIN_DIR, 48921, settings=settings,
        data_dir=tmp_path / "data", backup_dir=tmp_path / "backups")
    assert result["ok"] is False
    assert "装配期间被修改" in result["reason"]
    assert json.loads(settings.read_text(encoding="utf-8"))["model"] == "changed"


def test_cc_rejects_nan_json_instead_of_rewriting_it(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text('{"value": NaN}\n', encoding="utf-8")
    result = hooksetup.install_hook(
        PLUGIN_DIR, 48921, settings=settings,
        data_dir=tmp_path / "data", backup_dir=tmp_path / "backups")
    assert result["ok"] is False
    assert "不是合法 JSON" in result["reason"]
    assert "NaN" in settings.read_text(encoding="utf-8")


def test_cc_backup_failure_blocks_write(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text('{"model": "old"}\n', encoding="utf-8")
    monkeypatch.setattr(hooksetup, "_backup", lambda *_a: None)
    result = hooksetup.install_hook(
        PLUGIN_DIR, 48921, settings=settings,
        data_dir=tmp_path / "data", backup_dir=tmp_path / "backups")
    assert result["ok"] is False
    assert "备份失败" in result["reason"]
    assert json.loads(settings.read_text(encoding="utf-8"))["model"] == "old"


def test_shared_relay_token_is_stable_and_long(tmp_path: Path) -> None:
    first = hooksetup.ensure_relay_token(tmp_path)
    second = hooksetup.ensure_relay_token(tmp_path)
    assert first == second
    assert len(first) >= 32


def test_grant_trust_aborts_on_concurrent_config_change(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hooks = tmp_path / "hooks.json"
    config = tmp_path / "config.toml"
    config.write_text('model = "old"\n', encoding="utf-8")
    assert codex_hooksetup.write_config(
        hooks, codex_hooksetup.build_config(script=tmp_path / "relay.py", port=48921)
    )["ok"] is True
    real_backup = codex_hooksetup._backup_bytes

    def backup_then_change(path: Path, backup_dir: Path):
        backup = real_backup(path, backup_dir)
        with path.open("a", encoding="utf-8") as handle:
            handle.write('changed = true\n')
        return backup

    monkeypatch.setattr(codex_hooksetup, "_backup_bytes", backup_then_change)
    result = codex_hooksetup.grant_trust(
        hooks, toml_path=config, backup_dir=tmp_path / "backups")
    assert result["ok"] is False
    assert "装配期间被修改" in result["reason"]
    assert 'changed = true' in config.read_text(encoding="utf-8")


def test_codex_status_detects_stale_relay_body(tmp_path: Path) -> None:
    source = tmp_path / "plugin"
    data = tmp_path / "data"
    source.mkdir()
    data.mkdir()
    shell_name = codex_hooksetup.CODEX_RELAY_SCRIPT_NAME
    body_name = codex_hooksetup.CC_RELAY_SCRIPT_NAME
    (source / shell_name).write_text("# shell\n", encoding="utf-8")
    (source / body_name).write_text("# new body\n", encoding="utf-8")
    (data / shell_name).write_text("# shell\n", encoding="utf-8")
    (data / body_name).write_text("# old body\n", encoding="utf-8")
    hooks = tmp_path / "hooks.json"
    assert codex_hooksetup.write_config(
        hooks, codex_hooksetup.build_config(script=data / shell_name, port=48921)
    )["ok"] is True
    result = codex_hooksetup.status(
        config_path=hooks, data_dir=data, plugin_dir=source)
    assert result["state"] == "outdated"
