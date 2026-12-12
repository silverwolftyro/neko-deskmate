"""Codex hook status runtime: zero-probe guard and read-only delegation."""

from __future__ import annotations

import asyncio
from pathlib import Path

from plugin.plugins.agent_deskmate.codex_hook_status_runtime import (
    CodexHookStatusDeps,
    codex_hook_status,
)


class _Host:
    def __init__(self, root: Path, approval: object | None) -> None:
        self.root = root
        self.plugin_dir = root / "plugin"
        self._approval = approval

    def data_path(self) -> Path:
        return self.root / "data"


def _deps(root: Path, probe):
    return CodexHookStatusDeps(
        codex_hook_status_of=probe,
        codex_hooks_path=lambda: root / "hooks.json",
        asyncio=asyncio,
        err=lambda error: ("err", str(error)),
        ok=lambda payload: ("ok", payload),
        sdk_error=lambda message: RuntimeError(message),
    )


def test_missing_approval_service_never_probes(tmp_path: Path) -> None:
    calls = []

    def probe(**_kwargs):
        calls.append(_kwargs)
        return {}

    result = asyncio.run(codex_hook_status(_Host(tmp_path, None), _deps(tmp_path, probe)))
    assert result[0] == "err"
    assert calls == []


def test_probe_receives_paths_and_result_is_returned_unchanged(tmp_path: Path) -> None:
    calls = []
    expected = {"installed": True, "trust": "trusted"}

    def probe(**kwargs):
        calls.append(kwargs)
        return expected

    result = asyncio.run(codex_hook_status(_Host(tmp_path, object()), _deps(tmp_path, probe)))
    assert result == ("ok", expected)
    assert calls == [{
        "config_path": tmp_path / "hooks.json",
        "data_dir": tmp_path / "data",
        "plugin_dir": tmp_path / "plugin",
    }]
