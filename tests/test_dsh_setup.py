"""DSH setup tests use temporary layouts and injected process helpers only."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from plugin.plugins.agent_deskmate import dsh_setup

SAFE_KEYS = {
    "state", "detected", "profile", "profile_inferred", "version",
    "installed", "configured", "restart_required", "reason", "message",
}


def _layout(tmp_path: Path, *, version: str = "0.3.0-rc.1") -> tuple[Path, Path, list[dict[str, Any]]]:
    root = tmp_path / "DSH"
    (root / "resources/runtime/cli/bin").mkdir(parents=True)
    (root / "resources/app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib").mkdir(parents=True)
    (root / "DeepSeek Harness.exe").write_bytes(b"MZ")
    (root / "resources/runtime/cli/bin/dsh.cmd").write_text("@echo ok", encoding="utf-8")
    (root / "resources/app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js").write_text(
        "// fixture", encoding="utf-8",
    )
    (root / "resources/version.txt").write_text(version, encoding="utf-8")
    home = tmp_path / ".dsh"
    profile = home / "profiles/desktop"
    profile.mkdir(parents=True)
    (profile / "cordis.yml").write_text("hooks: []\n", encoding="utf-8")
    processes = [{
        "name": dsh_setup.DSH_EXE_NAME,
        "exe": str(root / "DeepSeek Harness.exe"),
        "cmdline": f'"{root / "DeepSeek Harness.exe"}" --profile desktop',
        "pid": 1234, "create_time": time.time() - 10,
    }]
    return root, home, processes


def _host(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        data_path=lambda *parts: tmp_path.joinpath(*parts),
        plugin_dir=Path(__file__).resolve().parents[1],
        logger=SimpleNamespace(info=lambda *a: None, warning=lambda *a: None),
    )


def _token(tmp_path: Path, value: str = "SECRET_TOKEN_CANARY") -> None:
    (tmp_path / dsh_setup.RELAY_TOKEN_NAME).write_text(value + "\n", encoding="ascii")


def _install_kwargs(root: Path, home: Path, processes: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "find_processes": lambda _name: processes,
        "install_roots": lambda _env: [root],
        "env": {"DSH_HOME": str(home)},
        "sleep": lambda _seconds: None,
        "kill_process": lambda *_args, **_kwargs: True,
        "run_subprocess": lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, "", ""),
        "run_popen": lambda *_args, **_kwargs: SimpleNamespace(),
    }
    kwargs.update(overrides)
    return kwargs


def test_status_without_dsh_is_safe_and_unavailable(tmp_path: Path) -> None:
    row = dsh_setup.dsh_status(
        _host(tmp_path), find_processes=lambda _name: [], env={},
        install_roots=lambda _env: [],
    )
    assert set(row) == SAFE_KEYS
    assert row["state"] == "unavailable"
    assert row["detected"] is False
    assert row["reason"] == "no_dsh_detected"


def test_status_detects_installed_dsh_without_a_running_process(tmp_path: Path) -> None:
    root, home, _processes = _layout(tmp_path)
    row = dsh_setup.dsh_status(
        _host(tmp_path), find_processes=lambda _name: [],
        env={"DSH_HOME": str(home)}, install_roots=lambda _env: [root],
    )
    assert row["detected"] is True
    assert row["state"] == "ready"
    assert row["profile"] == "desktop"
    assert row["profile_inferred"] is True
    assert row["version"] == "0.3.0-rc.1"
    assert set(row) == SAFE_KEYS
    assert str(root) not in repr(row)


def test_status_uses_profile_dependency_not_stable_bundle_copy(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    host = _host(tmp_path)
    (host.data_path("dsh-observer") / "package.json").parent.mkdir(parents=True)
    (host.data_path("dsh-observer") / "package.json").write_text("{}", encoding="utf-8")
    row = dsh_setup.dsh_status(
        host, env={"DSH_HOME": str(home)},
        find_processes=lambda _name: processes, install_roots=lambda _env: [root],
    )
    assert row["installed"] is False


def test_status_configured_requires_nested_config_and_matching_token(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    _token(tmp_path)
    profile = home / "profiles/desktop"
    (profile / "package.json").write_text(json.dumps({
        "dependencies": {"@deskmate/dsh-observer": "link:fixture"},
    }), encoding="utf-8")
    (profile / "cordis.patch.yml").write_text(
        "- id: deskmate-observer\n"
        "  name: '@deskmate/dsh-observer'\n"
        "  endpoint: 'http://127.0.0.1:48921/hook/agent-event'\n"
        "  token: 'SECRET_TOKEN_CANARY'\n"
        "  agent: dsh\n",
        encoding="utf-8",
    )
    row = dsh_setup.dsh_status(
        _host(tmp_path), env={"DSH_HOME": str(home)},
        find_processes=lambda _name: processes, install_roots=lambda _env: [root],
    )
    assert row["installed"] is True
    assert row["configured"] is False
    assert "SECRET_TOKEN_CANARY" not in repr(row)


def test_explicit_profile_in_cmdline_wins_over_mtime(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    work = home / "profiles/work"
    work.mkdir()
    (work / "cordis.yml").write_text("x: 1\n", encoding="utf-8")
    processes[0]["cmdline"] = "DeepSeek Harness.exe --profile work"
    row = dsh_setup.dsh_status(
        _host(tmp_path), env={"DSH_HOME": str(home)},
        find_processes=lambda _name: processes, install_roots=lambda _env: [root],
    )
    assert row["profile"] == "work"
    assert row["profile_inferred"] is False


def test_ambiguous_profile_blocks_without_writing(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    for name in ("a", "b"):
        profile = home / "profiles" / name
        profile.mkdir()
        path = profile / "cordis.yml"
        path.write_text("x: 1\n", encoding="utf-8")
        os_utime = time.time() + 10
        os.utime(path, (os_utime, os_utime))
    processes[0]["cmdline"] = "DeepSeek Harness.exe"
    row = dsh_setup.dsh_status(
        _host(tmp_path), env={"DSH_HOME": str(home)},
        find_processes=lambda _name: processes, install_roots=lambda _env: [root],
    )
    assert row["state"] == "blocked"
    assert row["reason"] == "ambiguous_profile"


def test_patch_cordis_nests_config_and_is_idempotent(tmp_path: Path) -> None:
    patch = tmp_path / "cordis.patch.yml"
    patch.write_text("- id: other\n  name: other\n", encoding="utf-8")
    for _ in range(2):
        assert dsh_setup._patch_cordis(patch, 48921, "tok'en") is True
    text = patch.read_text(encoding="utf-8")
    assert text.count("- id: deskmate-observer") == 1
    assert "  config:\n    endpoint:" in text
    assert "    token: 'tok''en'" in text
    assert "- id: other\n  name: other\n" in text
    assert dsh_setup._observer_config_state(patch, 48921, "tok'en") is True


def test_missing_token_blocks_before_stop_or_write(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    calls: list[Any] = []
    result = dsh_setup.install_action(
        _host(tmp_path), user_initiated=True, confirm=True,
        **_install_kwargs(
            root, home, processes,
            kill_process=lambda *a, **k: calls.append("kill"),
            run_subprocess=lambda *a, **k: calls.append("cli"),
        ),
    )
    assert result["reason"] == "token_missing"
    assert calls == []
    assert not (tmp_path / "dsh-backups").exists()


def test_dry_run_is_read_only(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    _token(tmp_path)
    calls: list[Any] = []
    result = dsh_setup.install_action(
        _host(tmp_path), user_initiated=True, confirm=True, dry_run=True,
        **_install_kwargs(
            root, home, processes,
            kill_process=lambda *a, **k: calls.append("kill"),
            run_subprocess=lambda *a, **k: calls.append("cli"),
        ),
    )
    assert result["ok"] is True
    assert result["action"] == "plan"
    assert calls == []
    assert not (tmp_path / "dsh-backups").exists()
    assert not (tmp_path / "dsh-observer").exists()


def test_backup_failure_blocks_before_stop(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    _token(tmp_path)
    (home / "profiles/desktop/package.json").mkdir()
    calls: list[Any] = []
    result = dsh_setup.install_action(
        _host(tmp_path), user_initiated=True, confirm=True,
        **_install_kwargs(root, home, processes, kill_process=lambda *a, **k: calls.append("kill")),
    )
    assert result["reason"] == "backup_failed"
    assert calls == []


def test_cli_failure_restores_old_files_and_removes_new_files(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    _token(tmp_path)
    profile = home / "profiles/desktop"
    package = profile / "package.json"
    package.write_text('{"original": true}', encoding="utf-8")
    restarts: list[Any] = []

    def failing_cli(cmd, **_kwargs):
        package.write_text('{"changed": true}', encoding="utf-8")
        (profile / "cordis.patch.yml").write_text("- id: new\n", encoding="utf-8")
        (profile / "pnpm-lock.yaml").write_text("new", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 1, "", "failure")

    result = dsh_setup.install_action(
        _host(tmp_path), user_initiated=True, confirm=True,
        **_install_kwargs(root, home, processes, run_subprocess=failing_cli,
                          run_popen=lambda *a, **k: restarts.append(a)),
    )
    assert result["ok"] is False
    assert result["reason"] == "cli_failed"
    assert package.read_text(encoding="utf-8") == '{"original": true}'
    assert not (profile / "cordis.patch.yml").exists()
    assert not (profile / "pnpm-lock.yaml").exists()
    assert len(restarts) == 1


def test_success_uses_official_cli_argv_and_restarts(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    _token(tmp_path)
    captured: dict[str, Any] = {}
    restarts: list[Any] = []

    def cli(cmd, **kwargs):
        captured.update(cmd=cmd, kwargs=kwargs)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    result = dsh_setup.install_action(
        _host(tmp_path), user_initiated=True, confirm=True,
        **_install_kwargs(root, home, processes, run_subprocess=cli,
                          run_popen=lambda *a, **k: restarts.append(a)),
    )
    assert result["ok"] is True
    assert result["state"] == "configured"
    assert captured["cmd"][:3] == [
        str(root / "DeepSeek Harness.exe"), "--expose-internals",
        str(root / dsh_setup.DSH_CLI_JS_REL),
    ]
    assert captured["kwargs"]["env"]["ELECTRON_RUN_AS_NODE"] == "1"
    assert "shell" not in captured["kwargs"]
    assert len(restarts) == 1
    patch = (home / "profiles/desktop/cordis.patch.yml").read_text(encoding="utf-8")
    assert "  config:\n" in patch
    assert "SECRET_TOKEN_CANARY" in patch
    assert "SECRET_TOKEN_CANARY" not in repr(result)


def test_restart_failure_is_visible_and_keeps_configuration(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    _token(tmp_path)

    def fail_launch(*_args, **_kwargs):
        raise OSError("no launch")

    result = dsh_setup.install_action(
        _host(tmp_path), user_initiated=True, confirm=True,
        **_install_kwargs(root, home, processes, run_popen=fail_launch),
    )
    assert result["ok"] is False
    assert result["reason"] == "restart_failed"
    assert result["state"] == "configured"
    assert result["restart_required"] is True
    assert (home / "profiles/desktop/cordis.patch.yml").is_file()


def test_stop_exception_still_attempts_relaunch(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    _token(tmp_path)
    restarts: list[Any] = []

    def fail_stop(*_args, **_kwargs):
        raise OSError("stop failed")

    result = dsh_setup.install_action(
        _host(tmp_path), user_initiated=True, confirm=True,
        **_install_kwargs(root, home, processes, kill_process=fail_stop,
                          run_popen=lambda *a, **k: restarts.append(a)),
    )
    assert result["ok"] is False
    assert result["reason"] == "setup_failed"
    assert len(restarts) == 1


def test_unsupported_version_blocks_before_stop(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path, version="0.4.0")
    _token(tmp_path)
    calls: list[Any] = []
    result = dsh_setup.install_action(
        _host(tmp_path), user_initiated=True, confirm=True,
        **_install_kwargs(root, home, processes, kill_process=lambda *a, **k: calls.append("kill")),
    )
    assert result["reason"] == "version_unsupported"
    assert calls == []


def test_subprocess_timeout_kills_process_tree(monkeypatch) -> None:
    killed: list[int] = []

    class FakeProc:
        pid = 77
        returncode = 1

        def __init__(self):
            self.calls = 0

        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise subprocess.TimeoutExpired("cmd", timeout)
            return "out", "err"

    monkeypatch.setattr(dsh_setup.subprocess, "Popen", lambda *_a, **_k: FakeProc())
    monkeypatch.setattr(dsh_setup, "_kill_pid_tree", lambda pid, *, force: killed.append(pid) or True)
    result = dsh_setup._default_run_subprocess(["fixture"], timeout=1)
    assert result.returncode == 124
    assert killed == [77]


def test_read_version_falls_back_to_asar_package_metadata(tmp_path: Path) -> None:
    package = json.dumps({"name": "@deepseek-ai/dsh-desktop", "version": "0.3.0-rc.1"}).encode()
    header = json.dumps({
        "files": {"package.json": {"size": str(len(package)), "offset": "0"}},
    }).encode()
    asar = tmp_path / "resources/app.asar"
    asar.parent.mkdir()
    asar.write_bytes(
        struct.pack("<4I", 4, len(header) + 8, len(header) + 4, len(header))
        + header + package
    )
    assert dsh_setup._read_version(tmp_path) == "0.3.0-rc.1"


def test_uninstall_uses_official_cli_and_removes_only_observer(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    _token(tmp_path)
    host = _host(tmp_path)
    assert dsh_setup.install_action(
        host, user_initiated=True, confirm=True,
        **_install_kwargs(root, home, processes),
    )["ok"] is True
    profile = home / "profiles/desktop"
    with (profile / "cordis.patch.yml").open("a", encoding="utf-8") as stream:
        stream.write("- id: other-plugin\n  name: '@other/plugin'\n")
    commands: list[list[str]] = []

    def run(cmd, **_kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    result = dsh_setup.uninstall_action(
        host, user_initiated=True, confirm=True,
        **_install_kwargs(root, home, processes, run_subprocess=run),
    )
    assert result["ok"] is True
    assert result["state"] == "uninstalled"
    assert commands[-1][-2:] == ["remove", "@deskmate/dsh-observer"]
    patch = (profile / "cordis.patch.yml").read_text(encoding="utf-8")
    assert "deskmate-observer" not in patch
    assert "other-plugin" in patch
    assert not host.data_path("dsh-observer").exists()
    assert "SECRET_TOKEN_CANARY" not in repr(result)


def test_uninstall_cli_failure_restores_previous_configuration(tmp_path: Path) -> None:
    root, home, processes = _layout(tmp_path)
    _token(tmp_path)
    host = _host(tmp_path)
    assert dsh_setup.install_action(
        host, user_initiated=True, confirm=True,
        **_install_kwargs(root, home, processes),
    )["ok"] is True
    profile = home / "profiles/desktop"
    before = (profile / "cordis.patch.yml").read_bytes()
    result = dsh_setup.uninstall_action(
        host, user_initiated=True, confirm=True,
        **_install_kwargs(
            root, home, processes,
            run_subprocess=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", ""),
        ),
    )
    assert result["ok"] is False
    assert result["reason"] == "cli_failed"
    assert (profile / "cordis.patch.yml").read_bytes() == before
    assert host.data_path("dsh-observer").is_dir()


def test_uninstall_requires_explicit_confirmation(tmp_path: Path) -> None:
    import pytest

    with pytest.raises(dsh_setup.DshSetupError, match="confirmation_required"):
        dsh_setup.uninstall_action(_host(tmp_path))
