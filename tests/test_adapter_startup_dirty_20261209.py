"""启动基线与脏文件窗口回归（2026-12-09 外审）。"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from plugin.plugins.agent_deskmate.adapters.claude_code import ClaudeCodeAdapter
from plugin.plugins.agent_deskmate.adapters.codex import CodexAdapter


def _claude(tool_id: str) -> bytes:
    return (json.dumps({
        "type": "assistant", "uuid": tool_id, "sessionId": "s",
        "timestamp": "2026-12-09T00:00:00Z",
        "message": {"content": [
            {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {}},
        ]},
    }) + "\n").encode()


def _codex(call_id: str) -> bytes:
    return (json.dumps({
        "type": "response_item", "timestamp": "2026-12-09T00:00:00Z",
        "payload": {"type": "function_call", "call_id": call_id, "name": "Bash"},
    }) + "\n").encode()


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_append_between_construction_and_first_poll_is_not_skipped(
        tmp_path: Path, kind: str) -> None:
    path = tmp_path / ("session.jsonl" if kind == "claude" else "rollout-test.jsonl")
    encode = _claude if kind == "claude" else _codex
    path.write_bytes(encode("startup"))
    adapter = (ClaudeCodeAdapter(tmp_path) if kind == "claude"
               else CodexAdapter(tmp_path))

    with path.open("ab") as handle:
        handle.write(encode("new"))
    events = adapter.poll(1)

    assert [event.tool_use_id for event in events] == ["new"]
    assert adapter.poll(1) == []


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_startup_empty_file_can_receive_its_first_events(
        tmp_path: Path, kind: str) -> None:
    path = tmp_path / ("session.jsonl" if kind == "claude" else "rollout-test.jsonl")
    path.write_bytes(b"")
    adapter = (ClaudeCodeAdapter(tmp_path) if kind == "claude"
               else CodexAdapter(tmp_path))
    path.write_bytes((_claude if kind == "claude" else _codex)("first"))

    assert [event.tool_use_id for event in adapter.poll(1)] == ["first"]
    assert adapter.poll(1) == []


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_active_dirty_file_does_not_wait_behind_unchanged_files(
        tmp_path: Path, kind: str) -> None:
    encode = _claude if kind == "claude" else _codex
    pattern = "*.jsonl" if kind == "claude" else "rollout-*.jsonl"
    for index in range(30):
        (tmp_path / pattern.replace("*", f"old-{index:02d}-")).write_bytes(encode(f"old{index}"))
    adapter = (ClaudeCodeAdapter(tmp_path) if kind == "claude"
               else CodexAdapter(tmp_path))
    active = tmp_path / ("active.jsonl" if kind == "claude" else "rollout-active.jsonl")
    active.write_bytes(encode("active"))
    old_time = 1_700_000_000
    new_time = old_time + 60
    for path in tmp_path.glob(pattern):
        if path != active:
            os.utime(path, (new_time, new_time))
    os.utime(active, (old_time, old_time))

    assert [event.tool_use_id for event in adapter.poll(1)] == ["active"]


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_equal_size_rewrite_is_detected_by_prefix(tmp_path: Path, kind: str) -> None:
    path = tmp_path / ("session.jsonl" if kind == "claude" else "rollout-test.jsonl")
    encode = _claude if kind == "claude" else _codex
    path.write_bytes(encode("aaaa"))
    adapter = (ClaudeCodeAdapter(tmp_path) if kind == "claude"
               else CodexAdapter(tmp_path))
    adapter.poll(1)
    original = path.stat()
    path.write_bytes(encode("bbbb"))
    assert path.stat().st_size == original.st_size
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns + 1_000_000))

    assert [event.tool_use_id for event in adapter.poll(1)] == ["bbbb"]


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_dirty_backlog_larger_than_window_is_eventually_drained(
        tmp_path: Path, kind: str) -> None:
    encode = _claude if kind == "claude" else _codex
    pattern = "*.jsonl" if kind == "claude" else "rollout-*.jsonl"
    adapter = (ClaudeCodeAdapter(tmp_path) if kind == "claude"
               else CodexAdapter(tmp_path))
    for index in range(21):
        (tmp_path / pattern.replace("*", f"new-{index:02d}-")).write_bytes(encode(f"t{index}"))

    seen: list[str] = []
    for _ in range(2):
        seen.extend(event.tool_use_id for event in adapter.poll(20))
    assert len(seen) == 21
    assert set(seen) == {f"t{index}" for index in range(21)}


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_deleted_file_state_is_pruned(tmp_path: Path, kind: str) -> None:
    path = tmp_path / ("session.jsonl" if kind == "claude" else "rollout-test.jsonl")
    path.write_bytes((_claude if kind == "claude" else _codex)("old"))
    adapter = (ClaudeCodeAdapter(tmp_path) if kind == "claude"
               else CodexAdapter(tmp_path))
    adapter.poll(1)
    key = str(path)
    assert key in adapter._offsets and key in adapter._mtimes
    path.unlink()

    assert adapter.poll(1) == []
    assert key not in adapter._offsets
    assert key not in adapter._prefixes
    assert key not in adapter._mtimes
    assert key not in adapter._initialized


@pytest.mark.parametrize("kind", ["claude", "codex"])
def test_transient_stat_failure_does_not_prune_file_state(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    from plugin.plugins.agent_deskmate.adapters import claude_code, codex

    path = tmp_path / ("session.jsonl" if kind == "claude" else "rollout-test.jsonl")
    path.write_bytes((_claude if kind == "claude" else _codex)("old"))
    adapter = (ClaudeCodeAdapter(tmp_path) if kind == "claude"
               else CodexAdapter(tmp_path))
    adapter.poll(1)
    key = str(path)
    module = claude_code if kind == "claude" else codex
    real_stat = Path.stat

    def blocked_stat(self, *args, **kwargs):
        if self == path:
            raise PermissionError("temporarily locked")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(module, "iter_file_snapshots", lambda *_args: [])
    monkeypatch.setattr(Path, "stat", blocked_stat)
    assert adapter.poll(1) == []
    assert key in adapter._offsets
    assert key in adapter._prefixes
    assert key in adapter._mtimes
    assert key in adapter._initialized
