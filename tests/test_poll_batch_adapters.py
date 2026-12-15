"""适配器水位事务与稳定事件 ID 的聚焦回归测试。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from plugin.plugins.agent_deskmate.adapters import PollBatch
from plugin.plugins.agent_deskmate.adapters import claude_code as claude_code_mod
from plugin.plugins.agent_deskmate.adapters.claude_code import ClaudeCodeAdapter
from plugin.plugins.agent_deskmate.adapters.codex import CodexAdapter
from plugin.plugins.agent_deskmate.adapters.codex_history import (
    _item_events,
    _turn_event,
)
from plugin.plugins.agent_deskmate.adapters.gateway import GatewayAdapter
from plugin.plugins.agent_deskmate.adapters.opencode import OpenCodeAdapter
from plugin.plugins.agent_deskmate.events import UnifiedEvent


class _Logger:
    def info(self, *_args, **_kwargs) -> None:
        pass

    def warning(self, *_args, **_kwargs) -> None:
        pass


def _event(event_id: str = "") -> UnifiedEvent:
    return UnifiedEvent(
        agent="test", session="s", event="turn_end", ts="2026-12-07T00:00:00Z",
        event_id=event_id,
    )


def test_poll_batch_is_list_compatible_and_commit_is_idempotent() -> None:
    calls: list[int] = []
    batch = PollBatch([], lambda: calls.append(1))
    assert batch == []
    assert [] == batch
    assert list(batch) == []
    assert len(batch) == 0
    assert not batch
    batch.commit()
    batch.commit()
    assert calls == [1]

    event = _event("memory-only")
    assert "event_id" not in event.model_dump()
    assert list(PollBatch([event], lambda: None)) == [event]


def test_claude_batch_commits_offsets_and_has_stable_ids(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(tmp_path, logger=_Logger())
    path = tmp_path / "session.jsonl"
    first = {
        "type": "assistant", "uuid": "record-1", "sessionId": "s",
        "timestamp": "2026-12-07T00:00:00Z",
        "message": {"content": [
            {"type": "tool_use", "id": "tool-1", "name": "Bash", "input": {}},
        ]},
    }
    second = {
        "type": "user", "sessionId": "s", "timestamp": "2026-12-07T00:00:01Z",
        "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tool-1", "is_error": False},
        ]},
    }
    first_line = json.dumps(first).encode() + b"\n"
    path.write_bytes(first_line + json.dumps(second).encode() + b"\n")

    batch = adapter.poll_batch()
    assert [event.event_id for event in batch] == [
        "claude-code:record-1:tool_use:tool-1",
        f"claude-code:{path}:{len(first_line)}:0",
    ]
    assert adapter._offsets == {}
    batch.commit()
    batch.commit()
    assert str(path) in adapter._offsets
    assert adapter.poll_batch() == []


def test_claude_final_reply_sidecar_is_opt_in_and_memory_only(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(tmp_path, logger=_Logger())
    path = tmp_path / "session.jsonl"
    record = {
        "type": "assistant", "uuid": "final-1", "sessionId": "s",
        "timestamp": "2026-12-07T00:00:02Z",
        "message": {"stop_reason": "end_turn", "content": [
            {"type": "text", "text": "最终结论"},
        ]},
    }
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    closed = adapter.poll_batch()
    assert closed.final_replies == {}
    closed.commit()

    adapter.capture_final_text = True
    path.write_text(path.read_text(encoding="utf-8") + json.dumps(
        dict(record, uuid="final-2")) + "\n", encoding="utf-8")
    batch = adapter.poll_batch()
    assert batch.final_replies == {"claude-code:final-2:turn_end:0": "最终结论"}
    assert "最终结论" not in repr(batch)
    assert all("最终结论" not in event.model_dump().get("summary", "")
               for event in batch)
    batch.commit()


def test_claude_end_turn_uses_previous_visible_text_in_same_batch(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(tmp_path, logger=_Logger())
    adapter.capture_final_text = True
    path = tmp_path / "session.jsonl"
    text_record = {
        "type": "assistant", "uuid": "text-1", "sessionId": "s",
        "timestamp": "2026-12-07T00:00:01Z",
        "message": {"stop_reason": None, "content": [
            {"type": "text", "text": "上一条可见结论"},
        ]},
    }
    end_record = {
        "type": "assistant", "uuid": "end-1", "sessionId": "s",
        "timestamp": "2026-12-07T00:00:02Z",
        "message": {"stop_reason": "end_turn", "content": []},
    }
    path.write_text(json.dumps(text_record) + "\n" + json.dumps(end_record) + "\n",
                    encoding="utf-8")
    batch = adapter.poll_batch()
    assert batch.final_replies == {"claude-code:end-1:turn_end:0": "上一条可见结论"}
    assert "上一条可见结论" not in repr(batch)


def test_claude_final_reply_miss_reason_distinguishes_tool_and_thinking() -> None:
    base = {
        "type": "assistant", "sessionId": "s",
        "message": {"stop_reason": "end_turn", "content": []},
    }
    assert claude_code_mod._final_reply_miss_reason(json.dumps(base)) == "empty_content"
    base["message"]["content"] = [{"type": "tool_use", "id": "t1"}]
    assert claude_code_mod._final_reply_miss_reason(json.dumps(base)) == "tool_use_only"
    base["message"]["content"] = [{"type": "thinking", "thinking": "hidden"}]
    assert claude_code_mod._final_reply_miss_reason(json.dumps(base)) == "thinking_only"


def test_claude_thinking_only_end_turn_does_not_race_visible_summary(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(tmp_path, logger=_Logger())
    adapter.capture_final_text = True
    path = tmp_path / "session.jsonl"
    thinking_end = {
        "type": "assistant", "uuid": "thinking-end", "sessionId": "s",
        "timestamp": "2026-12-10T15:12:39Z",
        "message": {"stop_reason": "end_turn", "content": [
            {"type": "thinking", "thinking": "hidden"},
        ]},
    }
    text_end = {
        "type": "assistant", "uuid": "text-end", "sessionId": "s",
        "timestamp": "2026-12-10T15:12:40Z",
        "message": {"stop_reason": "end_turn", "content": [
            {"type": "text", "text": "可见最终结论"},
        ]},
    }
    newline = chr(10)
    path.write_text(
        json.dumps(thinking_end) + newline + json.dumps(text_end) + newline,
        encoding="utf-8",
    )
    batch = adapter.poll_batch()
    assert [event.event for event in batch] == ["turn_end", "waiting_input"]
    assert batch.final_replies == {"claude-code:text-end:turn_end:0": "可见最终结论"}


def test_claude_end_turn_does_not_reuse_text_across_other_records(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(tmp_path, logger=_Logger())
    adapter.capture_final_text = True
    path = tmp_path / "session.jsonl"
    records = [
        {
            "type": "assistant", "uuid": "text-1", "sessionId": "s",
            "timestamp": "2026-12-07T00:00:01Z",
            "message": {"stop_reason": None, "content": [
                {"type": "text", "text": "过期结论"},
            ]},
        },
        {
            "type": "user", "uuid": "user-1", "sessionId": "s",
            "timestamp": "2026-12-07T00:00:02Z",
            "message": {"role": "user", "content": "继续"},
        },
        {
            "type": "assistant", "uuid": "end-1", "sessionId": "s",
            "timestamp": "2026-12-07T00:00:03Z",
            "message": {"stop_reason": "end_turn", "content": []},
        },
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records),
                    encoding="utf-8")
    batch = adapter.poll_batch()
    assert batch.final_replies == {}


def test_claude_end_turn_uses_previous_text_from_earlier_poll(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(tmp_path, logger=_Logger())
    adapter.capture_final_text = True
    path = tmp_path / "session.jsonl"
    text_record = {
        "type": "assistant", "uuid": "text-1", "sessionId": "s",
        "timestamp": "2026-12-07T00:00:01Z",
        "message": {"stop_reason": None, "content": [
            {"type": "text", "text": "跨批次可见结论"},
        ]},
    }
    path.write_text(json.dumps(text_record) + "\n", encoding="utf-8")
    first = adapter.poll_batch()
    assert first.final_replies == {}
    first.commit()

    end_record = {
        "type": "assistant", "uuid": "end-1", "sessionId": "s",
        "timestamp": "2026-12-07T00:00:02Z",
        "message": {"stop_reason": "end_turn", "content": []},
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(end_record) + "\n")
    second = adapter.poll_batch()
    assert second.final_replies == {"claude-code:end-1:turn_end:0": "跨批次可见结论"}
    assert "跨批次可见结论" not in repr(second)


def test_claude_cross_poll_lookup_stops_at_intervening_user_record(tmp_path: Path) -> None:
    adapter = ClaudeCodeAdapter(tmp_path, logger=_Logger())
    adapter.capture_final_text = True
    path = tmp_path / "session.jsonl"
    records = [
        {
            "type": "assistant", "uuid": "text-1", "sessionId": "s",
            "timestamp": "2026-12-07T00:00:01Z",
            "message": {"stop_reason": None, "content": [
                {"type": "text", "text": "过期结论"},
            ]},
        },
        {
            "type": "user", "uuid": "user-1", "sessionId": "s",
            "timestamp": "2026-12-07T00:00:02Z",
            "message": {"role": "user", "content": "继续"},
        },
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records),
                    encoding="utf-8")
    first = adapter.poll_batch()
    first.commit()
    end_record = {
        "type": "assistant", "uuid": "end-1", "sessionId": "s",
        "timestamp": "2026-12-07T00:00:03Z",
        "message": {"stop_reason": "end_turn", "content": []},
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(end_record) + "\n")
    second = adapter.poll_batch()
    assert second.final_replies == {}


def test_claude_file_failure_keeps_old_offset_and_other_file_progress(
        tmp_path: Path, monkeypatch) -> None:
    adapter = ClaudeCodeAdapter(tmp_path, logger=_Logger())
    bad = tmp_path / "bad.jsonl"
    good = tmp_path / "good.jsonl"

    def record(tool_id: str) -> bytes:
        return json.dumps({
            "type": "assistant", "uuid": tool_id, "sessionId": "s",
            "timestamp": "2026-12-07T00:00:00Z",
            "message": {"content": [
                {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {}},
            ]},
        }).encode() + b"\n"

    bad.write_bytes(record("old"))
    adapter.poll()
    old_offset = adapter._offsets[str(bad)]
    bad.write_bytes(bad.read_bytes() + record("new"))
    good.write_bytes(record("good"))
    original = claude_code_mod.read_new_transcript_events

    def read(path, offset=0, **_kwargs):
        if Path(path).name == "bad.jsonl":
            raise OSError("locked")
        return original(path, offset)

    monkeypatch.setattr(
        "plugin.plugins.agent_deskmate.adapters.claude_code.read_new_transcript_events",
        read,
    )
    batch = adapter.poll_batch()
    assert [event.tool_use_id for event in batch] == ["good"]
    assert adapter._offsets[str(bad)] == old_offset
    batch.commit()
    assert adapter._offsets[str(bad)] == old_offset
    assert str(good) in adapter._offsets


def test_codex_rollout_batch_commits_offsets_and_uses_call_ids(
        tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    adapter = CodexAdapter(sessions)
    path = sessions / "rollout-test.jsonl"
    records = [
        {"type": "session_meta", "timestamp": "2026-12-07T00:00:00Z",
         "payload": {"session_id": "s", "cwd": "D:\\work"}},
        {"type": "response_item", "timestamp": "2026-12-07T00:00:01Z",
         "payload": {"type": "function_call", "call_id": "call-1", "name": "Bash"}},
        {"type": "event_msg", "timestamp": "2026-12-07T00:00:02Z",
         "payload": {"type": "item_completed", "item": {
             "type": "CommandExecution", "id": "call-1", "status": "completed",
         }}},
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records))

    batch = adapter.poll_batch()
    assert [event.event_id for event in batch] == [
        "codex:call-1:response_item/function_call",
        "codex:call-1:event_msg/item_completed",
    ]
    assert adapter._offsets == {}
    batch.commit()
    assert str(path) in adapter._offsets
    assert adapter.poll_batch() == []


def test_codex_boundary_ids_use_turn_id_and_fallback_is_stable(
        tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    adapter = CodexAdapter(sessions)
    path = sessions / "rollout-boundaries.jsonl"
    records = [
        {"type": "event_msg", "timestamp": "2026-12-07T00:00:00Z",
         "payload": {"type": "task_started", "turn_id": "turn-1"}},
        {"type": "event_msg", "timestamp": "2026-12-07T00:00:01Z",
         "payload": {"type": "task_complete", "turn_id": "turn-1"}},
        {"type": "event_msg", "timestamp": "2026-12-07T00:00:02Z",
         "payload": {"type": "task_started"}},
    ]
    lines = [json.dumps(record).encode() + b"\n" for record in records]
    path.write_bytes(b"".join(lines))
    fallback_offset = len(lines[0]) + len(lines[1])

    first = adapter.poll_batch()
    second = adapter.poll_batch()
    assert [event.event_id for event in first] == [
        "codex:turn-1:event_msg/task_started",
        "codex:turn-1:event_msg/task_complete",
        f"codex:{path}:{fallback_offset}:0",
    ]
    assert [event.event_id for event in second] == [event.event_id for event in first]
    assert adapter._offsets == {}
    first.commit()
    assert adapter.poll_batch() == []


def test_codex_history_ids_and_cursor_commit(
        tmp_path: Path, monkeypatch) -> None:
    row = {
        "row_id": 9, "item_id": "call-1", "thread_id": "s", "turn_id": "t",
        "rollout_ordinal": 1, "created_at_ms": 0, "item_type": "commandExecution",
        "status": "completed", "exit_code": 0, "duration_ms": 1, "cwd": None,
    }
    assert [event.event_id for event in _item_events(row)] == [
        "thread_items:9:tool_use", "thread_items:9:tool_result",
    ]
    turn = _turn_event({
        "row_id": 4, "thread_id": "s", "turn_id": "t", "rollout_ordinal": 1,
        "status": "completed", "started_at": 0, "completed_at": 0,
        "duration_ms": 1,
    })
    assert turn is not None
    assert turn.event_id == "thread_turns:4:turn_end"

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    adapter = CodexAdapter(sessions)
    adapter._history_db = tmp_path / "history.db"
    adapter._history_db.write_bytes(b"fake")
    monkeypatch.setattr(
        "plugin.plugins.agent_deskmate.adapters.codex.read_new_history_events",
        lambda *_args: ([_event("thread_items:10:tool_use")], 10, 0),
    )
    monkeypatch.setattr(
        "plugin.plugins.agent_deskmate.adapters.codex.read_new_history_intents",
        lambda *_args: ([], 10),
    )
    batch = adapter.poll_batch()
    assert batch
    assert adapter._history_cursor == (0, 0)
    batch.commit()
    assert adapter._history_cursor == (10, 0)
    assert adapter._history_intent_cursor == 10


def test_gateway_batch_commits_watermark_and_uses_rowid(tmp_path: Path) -> None:
    db = tmp_path / "gateway.db"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE proxy_request_logs (request_id TEXT, app_type TEXT, "
        "model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
        "total_cost_usd TEXT, latency_ms INTEGER, status_code INTEGER, "
        "error_message TEXT, session_id TEXT, created_at INTEGER)"
    )
    connection.execute(
        "INSERT INTO proxy_request_logs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("r1", "claude", "m", 1, 2, "0.1", 3, 200, "", "s", 1),
    )
    connection.commit()
    connection.close()

    adapter = GatewayAdapter(db, start_at_end=False)
    batch = adapter.poll_batch()
    assert [event.event_id for event in batch] == ["gateway:proxy_request_logs:1"]
    assert adapter.watermark == 0
    batch.commit()
    assert adapter.watermark == 1
    assert adapter.poll_batch() == []


def test_opencode_batch_commits_watermark_note_and_uses_rowid(
        tmp_path: Path) -> None:
    db = tmp_path / "opencode.db"
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT, "
        "agent TEXT, model TEXT, cost REAL, tokens_input INTEGER, "
        "tokens_output INTEGER, tokens_reasoning INTEGER, version TEXT)"
    )
    connection.execute(
        "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, "
        "type TEXT, seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT)"
    )
    connection.execute(
        "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?)",
        ("s", "D:\\work", "build", None, 0, 0, 0, 0, "2.0.18"),
    )
    connection.commit()
    connection.close()

    adapter = OpenCodeAdapter(db)
    old_note = adapter.unreadable_note()
    assert old_note
    connection = sqlite3.connect(db)
    data = {"content": [{
        "type": "tool", "id": "call-1", "name": "Bash",
        "time": {"created": 1, "completed": 2},
        "state": {"status": "completed"},
    }]}
    connection.execute(
        "INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
        ("m1", "s", "assistant", 1, 1, 1, json.dumps(data)),
    )
    connection.execute("UPDATE session_v2 SET version = '2.4.0' WHERE id = 's'")
    connection.commit()
    connection.close()

    batch = adapter.poll_batch()
    assert [event.event_id for event in batch] == [
        "opencode:session_message:1:tool_use:call-1",
        "opencode:session_message:1:tool_result:call-1",
    ]
    assert adapter.watermark == 0
    assert adapter.unreadable_note() == old_note
    batch.commit()
    assert adapter.watermark == 1
    assert adapter.unreadable_note() == ""
    assert adapter.poll_batch() == []
