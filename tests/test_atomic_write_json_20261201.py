"""CC 与 Codex 共用的 JSON 原子写回归。"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from plugin.plugins.agent_deskmate.hooksetup import (
    AtomicWriteConflict,
    atomic_write_json,
)


def test_atomic_write_json_writes_and_cleans_temp(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    atomic_write_json(path, {"ok": True})
    assert json.loads(path.read_text(encoding="utf-8")) == {"ok": True}
    assert list(tmp_path.glob("*.tmp")) == []


def test_atomic_write_json_fsync_failure_keeps_original(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "settings.json"
    original = '{"old": true}\n'
    path.write_text(original, encoding="utf-8")

    def fail(_fd: int) -> None:
        raise OSError("fsync failed")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="fsync failed"):
        atomic_write_json(path, {"new": True})
    assert path.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob("*.tmp")) == []


def test_atomic_write_json_conflict_keeps_original(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    original = b'{"old": true}\n'
    path.write_bytes(original)
    with pytest.raises(AtomicWriteConflict, match="装配期间被修改"):
        atomic_write_json(path, {"new": True}, expected_bytes=b"different")
    assert path.read_bytes() == original
    assert list(tmp_path.glob("*.tmp")) == []
