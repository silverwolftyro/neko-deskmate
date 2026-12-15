"""2026-12-01 第二轮巡检：观测适配器稳定性与隐私回归。"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from plugin.plugins.agent_deskmate.adapters import codex
from plugin.plugins.agent_deskmate.adapters.claude_code import ClaudeCodeAdapter
from plugin.plugins.agent_deskmate.adapters.discovery import CONDITIONAL, classify
from plugin.plugins.agent_deskmate.adapters.gateway import current_watermark
from plugin.plugins.agent_deskmate.adapters.opencode import read_new_message_rows
from plugin.plugins.agent_deskmate.events import EVENT_TOOL_USE

TOOL_LINE = json.dumps({
    "type": "assistant", "sessionId": "sess-1", "isSidechain": False,
    "timestamp": "2026-11-15T05:59:49.962Z",
    "message": {"role": "assistant", "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": "t", "name": "Bash",
                             "input": {"command": "ls"}}]},
}, ensure_ascii=False)


def test_rollout_reader_does_not_advance_past_a_partial_line(tmp_path: Path) -> None:
    path = tmp_path / "rollout-x.jsonl"
    record = {"type": "event_msg", "timestamp": "2026-12-01T00:00:00Z",
              "payload": {"type": "task_started", "thread_id": "s"}}
    raw = json.dumps(record).encode()
    path.write_bytes(raw[:20])
    events, offset = codex.read_new_rollout_events(path, 0)
    assert events == []
    assert offset == 0
    with path.open("ab") as handle:
        handle.write(raw[20:] + b"\n")
    events, offset = codex.read_new_rollout_events(path, 0)
    assert len(events) == 1
    assert offset == len(raw) + 1


def test_codex_deleted_projection_falls_back_and_reports(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    db = tmp_path / "thread_history_1.sqlite"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE thread_items (rowid INTEGER PRIMARY KEY)")
    connection.execute("CREATE TABLE thread_turns (rowid INTEGER PRIMARY KEY)")
    connection.execute("CREATE TABLE thread_history_projection_state (thread_id TEXT, next_rollout_ordinal INTEGER)")
    connection.commit()
    connection.close()
    monkeypatch.setattr(codex, "probe", lambda _path: "")
    monkeypatch.setattr(codex, "current_cursor", lambda _path: (0, 0))
    adapter = codex.CodexAdapter(sessions)
    db.unlink()
    rollout = sessions / "rollout-new.jsonl"
    rollout.write_text(json.dumps({
        "type": "event_msg", "timestamp": "2026-12-01T00:00:00Z",
        "payload": {"type": "task_started", "thread_id": "s"},
    }) + "\n", encoding="utf-8")
    assert adapter.poll()
    assert adapter._history_broken is True  # noqa: SLF001
    assert "已被删除" in adapter.unreadable_note()


def test_codex_stale_projection_falls_back_after_rollout_growth(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    adapter = codex.CodexAdapter(sessions)
    adapter._history_db = tmp_path / "fake.db"  # noqa: SLF001
    adapter._history_db.write_bytes(b"fake")  # noqa: SLF001
    monkeypatch.setattr(codex, "read_new_history_events", lambda *_a: ([], 0, 0))
    monkeypatch.setattr(codex, "read_new_history_intents", lambda *_a: ([], 0))
    rollout = sessions / "rollout-new.jsonl"
    rollout.write_text(json.dumps({
        "type": "event_msg", "timestamp": "2026-12-01T00:00:00Z",
        "payload": {"type": "task_started", "thread_id": "s"},
    }) + "\n", encoding="utf-8")
    assert adapter.poll() == []
    assert adapter.poll()
    assert adapter._history_broken is True  # noqa: SLF001
    assert "停滞" in adapter.unreadable_note()


def test_codex_transient_lock_is_retried_without_permanent_break(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    adapter = codex.CodexAdapter(sessions)
    adapter._history_db = tmp_path / "fake.db"  # noqa: SLF001
    adapter._history_db.write_bytes(b"fake")  # noqa: SLF001
    calls = {"count": 0}

    def read(*_args):
        calls["count"] += 1
        if calls["count"] == 1:
            raise sqlite3.OperationalError("database is locked")
        event = codex.UnifiedEvent(
            agent=codex.AGENT_CODEX, session="s", event=codex.EVENT_TURN_END,
            tool=None, summary="一轮结束", ts="2026-12-01T00:00:00Z",
            source_type="test")
        return [event], 1, 0

    monkeypatch.setattr(codex, "read_new_history_events", read)
    monkeypatch.setattr(codex, "read_new_history_intents", lambda *_a: ([], 1))
    assert adapter.poll() == []
    assert adapter._history_broken is False  # noqa: SLF001
    assert adapter.poll()
    assert calls["count"] == 2


def test_claude_equal_size_rotation_is_detected_by_prefix(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    projects.mkdir()
    path = projects / "sess.jsonl"
    path.write_text(TOOL_LINE + "\n", encoding="utf-8")
    adapter = ClaudeCodeAdapter(projects)
    assert adapter.poll() == []
    replacement = TOOL_LINE.replace('"id": "t"', '"id": "t2"')
    replacement += " " * (len(TOOL_LINE) - len(replacement))
    path.write_text(replacement + "\n", encoding="utf-8")
    events = adapter.poll()
    assert len(events) == 1
    assert events[0].event == EVENT_TOOL_USE
    assert events[0].tool_use_id == "t2"


def test_gateway_readonly_does_not_create_wal_side_files(tmp_path: Path) -> None:
    db = tmp_path / "gateway.db"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE proxy_request_logs (rowid INTEGER PRIMARY KEY)")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.commit()
    connection.close()
    current_watermark(db)
    assert not db.with_name(db.name + "-wal").exists()
    assert not db.with_name(db.name + "-shm").exists()


def test_discovery_permission_error_is_conditional_not_absent(
        monkeypatch: pytest.MonkeyPatch) -> None:
    from plugin.plugins.agent_deskmate.adapters import discovery

    agent = discovery._Agent(id="x", label="X", markers=(".x",))  # noqa: SLF001

    def denied(_home: Path, _markers: object) -> Path | None:
        raise PermissionError("denied")

    monkeypatch.setattr(discovery, "_first_existing_strict", denied)
    result = classify(Path("D:/demo"), agent)
    assert result.state == CONDITIONAL
    assert "无法确认" in result.detail


def test_opencode_rows_do_not_contain_prompt_or_tool_output(tmp_path: Path) -> None:
    db = tmp_path / "opencode.db"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE session_message (rowid INTEGER PRIMARY KEY, session_id TEXT, "
        "type TEXT, seq INTEGER, time_created INTEGER, data TEXT)")
    poison = "POISON_PROMPT_AND_OUTPUT"
    data = {"outcome": "completed", "content": [
        {"type": "tool", "id": "call-1", "name": "Bash",
         "time": {"created": 1, "completed": 2},
         "state": {"status": "completed", "input": {"command": poison},
                   "output": poison}},
        {"type": "text", "text": poison},
    ]}
    connection.execute(
        "INSERT INTO session_message(session_id,type,seq,time_created,data) "
        "VALUES (?,?,?,?,?)", ("s", "assistant", 1, 1, json.dumps(data)))
    connection.commit()
    connection.close()
    rows, _watermark = read_new_message_rows(db, 0)
    assert poison not in json.dumps(rows)
    assert "Bash" in json.dumps(rows)
    assert "call-1" in json.dumps(rows)


def test_projection_to_rollout_fallback_does_not_replay_projected_event(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    rollout = sessions / "rollout-existing.jsonl"
    rollout.write_text(json.dumps({
        "type": "event_msg", "timestamp": "2026-12-01T00:00:00Z",
        "payload": {"type": "task_started", "thread_id": "s"},
    }) + "\n", encoding="utf-8")
    adapter = codex.CodexAdapter(sessions)
    baseline = rollout.stat().st_size
    adapter._history_db = tmp_path / "fake.db"
    adapter._history_db.write_bytes(b"fake")
    projected = codex.UnifiedEvent(
        agent=codex.AGENT_CODEX, session="s", event=EVENT_TOOL_USE,
        tool="Bash", tool_use_id="call-1", summary="执行命令",
        ts="2026-12-01T00:00:01Z", source_type="history",
    )
    monkeypatch.setattr(codex, "read_new_history_events",
                        lambda *_args: ([projected], 1, 0))
    monkeypatch.setattr(codex, "read_new_history_intents",
                        lambda *_args: ([], 1))
    assert [event.tool_use_id for event in adapter.poll()] == ["call-1"]

    with rollout.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "type": "response_item", "timestamp": "2026-12-01T00:00:01Z",
            "payload": {"type": "function_call", "call_id": "call-1",
                        "name": "Bash", "arguments": "{}"},
        }) + "\n")
        handle.write(json.dumps({
            "type": "response_item", "timestamp": "2026-12-01T00:00:02Z",
            "payload": {"type": "function_call", "call_id": "call-2",
                        "name": "Bash", "arguments": "{}"},
        }) + "\n")
    monkeypatch.setattr(codex, "read_new_history_events", lambda *_args: ([], 1, 0))
    assert adapter.poll() == []
    fallback = adapter.poll()
    assert adapter._history_broken is True
    assert rollout.stat().st_size > baseline
    assert [event.tool_use_id for event in fallback] == ["call-2"]


def test_rollout_without_session_does_not_match_idless_projection_by_timestamp() -> None:
    projected = codex.UnifiedEvent(
        agent=codex.AGENT_CODEX, session="s", event=EVENT_TOOL_USE,
        tool="Bash", summary="投影事件", ts="2026-12-01T00:00:01Z",
        source_type="history",
    )
    rollout = projected.model_copy(update={"session": ""})
    key = codex.CodexAdapter._event_dedup_key(projected)
    assert not codex.CodexAdapter._was_projected(rollout, {key})
