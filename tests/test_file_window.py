"""File-window fairness and cross-file event ordering regressions."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from plugin.plugins.agent_deskmate.adapters.claude_code import ClaudeCodeAdapter, CwdCache
from plugin.plugins.agent_deskmate.adapters.codex import CwdCache as CodexCwdCache
from plugin.plugins.agent_deskmate.adapters.file_window import (
    FileWindow,
    sort_events_chronologically,
)
from plugin.plugins.agent_deskmate.events import UnifiedEvent


def _event(ts: str, *, session: str = "s", cwd: str | None = None) -> UnifiedEvent:
    return UnifiedEvent(
        agent="claude-code", session=session, event="tool_use", ts=ts,
        tool="Bash", working_directory=cwd,
    )


def _record(command: str, ts: str, cwd: str | None, *, tool_id: str) -> dict:
    record = {
        "type": "assistant",
        "sessionId": "sess-window",
        "isSidechain": False,
        "timestamp": ts,
        "message": {
            "role": "assistant",
            "stop_reason": "tool_use",
            "content": [{
                "type": "tool_use", "id": tool_id, "name": "Bash",
                "input": {"command": command},
            }],
        },
    }
    if cwd is not None:
        record["cwd"] = cwd
    return record


def _write(path: Path, records: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in records) + "\n",
                    encoding="utf-8")


def test_file_window_rotates_past_the_first_twenty_files() -> None:
    paths = [Path(f"f{index:02d}.jsonl") for index in range(21)]
    window = FileWindow()
    first = window.select(paths, 20)
    second = window.select(paths, 20)
    assert len(first) == 20
    assert len(second) == 20
    assert set(first) != set(second)
    assert set(paths) - set(first) <= set(second)


def test_file_window_copy_does_not_advance_until_commit() -> None:
    paths = [Path(f"f{index:02d}.jsonl") for index in range(21)]
    window = FileWindow()
    pending = window.copy()
    pending.select(paths, 20)
    assert window.cursor == ""
    assert pending.cursor != ""


def test_event_sort_is_stable_and_puts_invalid_timestamps_last() -> None:
    events = [
        _event("2026-12-09T03:00:00Z"),
        _event("2026-12-09T01:00:00Z"),
        _event("2026-12-09T02:00:00Z"),
        _event("not-a-time"),
    ]
    ordered = sort_events_chronologically(events)
    assert [item.ts for item in ordered] == [
        "2026-12-09T01:00:00Z",
        "2026-12-09T02:00:00Z",
        "2026-12-09T03:00:00Z",
        "not-a-time",
    ]


def test_cwd_cache_does_not_regress_on_older_cross_round_events() -> None:
    cache = CwdCache()
    cache.fill([_event("2026-12-09T06:02:00Z", cwd=r"D:\new")])
    cache.fill([_event("2026-12-09T06:01:00Z", cwd=r"D:\old")])
    inherited = cache.fill([_event("2026-12-09T06:03:00Z", cwd=None)])
    assert inherited[0].working_directory == r"D:\new"


def test_codex_cwd_cache_does_not_regress_on_older_cross_round_events() -> None:
    cache = CodexCwdCache()
    cache.remember("s", r"D:\new", 200.0)
    cache.remember("s", r"D:\old", 100.0)
    inherited = cache.fill([_event("2026-12-09T06:03:00Z", session="s", cwd=None)])
    assert inherited[0].working_directory == r"D:\new"


def test_adapter_does_not_starve_the_twenty_first_file(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(tmp_path)
    for index in range(21):
        _write(tmp_path / f"f{index:02d}.jsonl", [
            _record(f"echo {index}", "2026-12-09T00:00:00Z", None,
                    tool_id=f"tool_{index}"),
        ])

    pending = adapter.poll_batch(20)
    first_commands = {event.summary for event in pending.events}
    retry = adapter.poll_batch(20)
    assert {event.summary for event in retry.events} == first_commands
    pending.commit()
    following = adapter.poll(20)
    assert any("echo 20" in event.summary for event in following)


def test_cross_file_event_order_beats_mtime_order(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(tmp_path)
    older_event_newer_mtime = tmp_path / "a.jsonl"
    newer_event_older_mtime = tmp_path / "b.jsonl"
    _write(older_event_newer_mtime, [
        _record("echo new-cwd", "2026-12-09T06:02:00Z", r"D:\new", tool_id="tool_a"),
    ])
    _write(newer_event_older_mtime, [
        _record("echo old-cwd", "2026-12-09T06:01:00Z", r"D:\old", tool_id="tool_b1"),
        _record("echo inherit", "2026-12-09T06:03:00Z", None, tool_id="tool_b2"),
    ])
    now = time.time()
    os.utime(older_event_newer_mtime, (now, now))
    os.utime(newer_event_older_mtime, (now - 60, now - 60))

    events = adapter.poll(20)
    assert [event.ts for event in events] == [
        "2026-12-09T06:01:00+00:00",
        "2026-12-09T06:02:00+00:00",
        "2026-12-09T06:03:00+00:00",
    ]
    assert events[-1].working_directory == r"D:\new"
