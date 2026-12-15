"""重载不应吞掉已经结束、仍在 30 秒确认窗口里的完成播报。"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from plugin.plugins.agent_deskmate import (
    PENDING_COMPLETIONS_FILENAME,
    AgentDeskmatePlugin,
)
from plugin.plugins.agent_deskmate.progress import Role, Signal
from plugin.plugins.agent_deskmate.tracker import ProgressTracker, TrackerConfig


class _Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, message: str, *_args: object) -> None:
        self.lines.append(message)

    def warning(self, message: str, *_args: object) -> None:
        self.lines.append(message)


def _tracker() -> ProgressTracker:
    return ProgressTracker(TrackerConfig(
        extra_notify_roles=frozenset({"boundary"}),
        completion_quiet_seconds=30,
    ))


def _pending_tracker(ended_at: float) -> ProgressTracker:
    tracker = _tracker()
    common = dict(agent="claude-code", session="sess-1", workspace=None)
    tracker.feed(Signal(role=Role.ACTION, at=ended_at - 10,
                        action_id="a1", kind="Bash", **common))
    tracker.feed(Signal(role=Role.BOUNDARY, at=ended_at, **common))
    tracker.feed(Signal(role=Role.WAITING, at=ended_at,
                        waiting_kind="input", **common))
    return tracker


def _plugin(tracker: ProgressTracker, data_dir: Path) -> AgentDeskmatePlugin:
    plugin = object.__new__(AgentDeskmatePlugin)
    plugin.logger = _Logger()
    plugin._tracker = tracker  # noqa: SLF001
    plugin.data_path = lambda name: data_dir / name  # type: ignore[method-assign]
    return plugin


def test_pending_completion_snapshot_contains_only_safe_facts() -> None:
    ended = time.time() - 40
    items = _pending_tracker(ended).pending_completions()
    assert len(items) == 1
    item = items[0]
    assert item["agent"] == "claude-code"
    assert item["session"] == "sess-1"
    assert item["rounds"] == 1
    assert item["actions"] == 1
    assert item["ranked"] == [("Bash", 1)]
    assert item["started_at"] == ended - 10
    assert item["ended_at"] == ended
    assert item["due_at"] == ended + 30
    assert "command" not in item and "content" not in item


def test_restore_completion_settles_once_after_reload() -> None:
    ended = time.time() - 40
    record = _pending_tracker(ended).pending_completions()[0]
    tracker = _tracker()
    assert tracker.restore_completion(record) is True
    notices = tracker.tick(ended + 31)
    assert len(notices) == 1
    assert notices[0].role == Role.BOUNDARY
    assert notices[0].headline == "[Claude Code] 停下来了，等你继续"
    assert notices[0].detail == "跑了 不到 1 分钟"
    assert notices[0].spoken == "claude-code 停下来了，等你看看。"
    assert tracker.tick(ended + 32) == []


def test_restore_without_started_at_has_headline_only() -> None:
    ended = time.time() - 40
    record = _pending_tracker(ended).pending_completions()[0]
    record["started_at"] = None
    tracker = _tracker()
    assert tracker.restore_completion(record) is True
    notices = tracker.tick(ended + 31)
    assert len(notices) == 1
    assert notices[0].detail == ""
    assert notices[0].lines() == (
        "[Claude Code] 停下来了，等你继续",)


def test_restore_rejects_a_session_that_already_moved_on() -> None:
    ended = time.time() - 40
    record = _pending_tracker(ended).pending_completions()[0]
    tracker = _tracker()
    tracker.feed(Signal(role=Role.ACTION, at=ended + 1, action_id="a2",
                        kind="Read", agent="claude-code", session="sess-1",
                        workspace=None))
    assert tracker.restore_completion(record) is False


def test_plugin_persists_and_restores_when_transcript_has_not_changed(
        tmp_path: Path) -> None:
    ended = time.time() - 40
    data_dir = tmp_path / "data"
    projects = tmp_path / "projects"
    projects.mkdir()
    transcript = projects / "sess-1.jsonl"
    transcript.write_text("", encoding="utf-8")
    os.utime(transcript, (ended, ended))

    first = _plugin(_pending_tracker(ended), data_dir)
    first._persist_pending_completions()  # noqa: SLF001
    saved = json.loads((data_dir / PENDING_COMPLETIONS_FILENAME).read_text(
        encoding="utf-8"))
    assert len(saved["items"]) == 1

    second = _plugin(_tracker(), data_dir)
    second._restore_pending_completions(  # noqa: SLF001
        {"watch": {"claude_projects_dir": str(projects)}})
    state = second._tracker.state_of("claude-code", "sess-1")  # noqa: SLF001
    assert state is not None and state.light.value == "waiting"
    notices = second._tracker.tick(ended + 31)  # noqa: SLF001
    assert len(notices) == 1 and notices[0].role == Role.BOUNDARY
    cleared = json.loads((data_dir / PENDING_COMPLETIONS_FILENAME).read_text(
        encoding="utf-8"))
    assert cleared["items"] == []


def test_plugin_drops_stale_restore_when_transcript_kept_growing(
        tmp_path: Path) -> None:
    ended = time.time() - 40
    data_dir = tmp_path / "data"
    projects = tmp_path / "projects"
    projects.mkdir()
    transcript = projects / "sess-1.jsonl"
    transcript.write_text("", encoding="utf-8")
    os.utime(transcript, (ended + 50, ended + 50))

    first = _plugin(_pending_tracker(ended), data_dir)
    first._persist_pending_completions()  # noqa: SLF001
    second = _plugin(_tracker(), data_dir)
    second._restore_pending_completions(  # noqa: SLF001
        {"watch": {"claude_projects_dir": str(projects)}})
    assert second._tracker.state_of("claude-code", "sess-1") is None  # noqa: SLF001


@pytest.mark.parametrize("mutate", [
    lambda item: item.update(agent="bad\nagent"),
    lambda item: item.update(due_at=-1),
    lambda item: item.update(started_at=item["ended_at"] + 1),
    lambda item: item.update(ranked=[["Bash", -1]]),
    lambda item: item.update(actions=0),
])
def test_restore_rejects_malformed_records(mutate) -> None:
    ended = time.time() - 40
    record = _pending_tracker(ended).pending_completions()[0]
    mutate(record)
    assert _tracker().restore_completion(record) is False
