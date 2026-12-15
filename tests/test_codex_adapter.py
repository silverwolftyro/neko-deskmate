"""Codex rollout 适配器：四角色契约 + **隐私白名单**。

## 为什么隐私测试是这批的重头

侦查笔记（`06-随手笔记/Codex适配-接口侦查-2026-11-23.md` §5）实测确认 rollout 里
存着用户的代码和 prompt，含内容的字段一长串：`item.changes.<路径>.content` /
`.unified_diff` / `item.stderr` / `item.stdout` / `function_call.arguments` /
`function_call_output.output` / `reasoning.content` / `raw_content` / `summary_text`。

笔记原话：「**这条要写成测试，不是注释。**」所以下面 `test_*poison*` 那几条
往每条记录里都塞一个独特的内容字段，然后断言它一个字都不在输出里。

## 覆盖什么

1. 三角色都能出来（`waiting` 拿不到，见适配器 docstring）；
2. action ↔ outcome 靠 `call_id` 配对（`item.id` 就是 `call_id`，实测 170/170）；
3. 隐私白名单；
4. 会话归属**不拿 turn_id 当会话 id**（第一版这么写，一个会话被劈成 N 个桶）；
5. offset / 启动时跳历史 / 空文件不永久读不到（CC 那边 L 条② 踩过）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from plugin.plugins.agent_deskmate.adapters import codex as codex_mod
from plugin.plugins.agent_deskmate.adapters.codex import (
    AGENT_CODEX,
    CodexAdapter,
    CwdCache,
    _events_of,
    iter_compressed_rollout_files,
    iter_rollout_files,
    read_new_rollout_events,
)
from plugin.plugins.agent_deskmate.events import (
    EVENT_TOOL_RESULT,
    EVENT_TOOL_USE,
    EVENT_TURN_END,
)

#: 一个独特的、绝不该出现在输出里的字符串。每条投毒记录各用一个。
POISON = "POISON_SHOULD_NEVER_LEAK"

SESSION = "01a2123f-a3db-7f52-b912-0be4b5b916d0"
CWD = "D:\\work\\codex-proj"
TURN = "turn-abc-123"


def _rec(outer: str, payload: dict, ts: str = "2026-11-29T04:30:40.344Z",
         **extra) -> dict:
    return {"type": outer, "timestamp": ts, "payload": payload, **extra}


def _session_meta(**extra) -> dict:
    return _rec("session_meta", {
        "session_id": SESSION, "cwd": CWD, "cli_version": "0.162.1",
        "base_instructions": POISON, "git": {"branch": POISON},
    }, **extra)


def _function_call(call_id: str = "call_1", name: str = "shell",
                   **extra) -> dict:
    return _rec("response_item", {
        "type": "function_call", "call_id": call_id, "id": "id-" + call_id,
        "name": name, "status": "completed",
        # 内容字段：arguments 里是完整工具入参
        "arguments": json.dumps({"command": POISON}),
        "internal_chat_message_metadata_passthrough": POISON,
    }, **extra)


def _item_completed(call_id: str = "call_1", status: str = "completed",
                    exit_code: int | None = 0, **extra) -> dict:
    item = {
        "type": "CommandExecution", "id": call_id, "status": status,
        "exit_code": exit_code, "duration": 1234, "cwd": CWD,
        # 内容字段一堆
        "command": POISON, "aggregated_output": POISON, "parsed_cmd": [POISON],
        "process_id": 4242, "source": POISON,
    }
    return _rec("event_msg", {
        "type": "item_completed", "item": item, "turn_id": TURN,
        "started_at_ms": 1, "completed_at_ms": 2, "thread_id": SESSION,
    }, **extra)


def _task(which: str = "task_started", **extra) -> dict:
    payload = {"type": which, "turn_id": TURN, "root_turn_id": TURN}
    if which == "task_started":
        payload["started_at"] = 1795926640
    else:
        payload.update({"started_at": 1795926640, "completed_at": 1795926700,
                        "duration_ms": 60, "last_agent_message": POISON,
                        "error": {"message": POISON}})
    return _rec("event_msg", payload, **extra)


def _drain(records: list[dict]) -> list:
    cache = CwdCache()
    out = []
    for record in records:
        out.extend(_events_of(record, cache))
    return cache.fill(out)


# ── 1. 三角色 ───────────────────────────────────────────────────────────

def test_all_three_roles_come_out() -> None:
    events = _drain([_session_meta(), _function_call(), _item_completed(),
                     _task("task_started"), _task("task_complete")])
    kinds = {e.event for e in events}
    assert EVENT_TOOL_USE in kinds
    assert EVENT_TOOL_RESULT in kinds
    assert EVENT_TURN_END in kinds
    # waiting 拿不到——rollout 不落审批事件（侦查笔记 §8.3）
    assert all(e.agent == AGENT_CODEX for e in events)


def test_action_and_outcome_pair_on_call_id() -> None:
    """``item.id`` 就是 ``call_id``（实测 170/170 命中），不是猜的。"""
    events = _drain([_session_meta(), _function_call("call_1"),
                     _item_completed("call_1")])
    use = next(e for e in events if e.event == EVENT_TOOL_USE)
    res = next(e for e in events if e.event == EVENT_TOOL_RESULT)
    assert use.tool_use_id == res.tool_use_id == "call_1"


def test_a_failed_command_is_an_error_outcome() -> None:
    events = _drain([_item_completed("call_1", status="failed",
                                     exit_code=1)])
    res = next(e for e in events if e.event == EVENT_TOOL_RESULT)
    assert res.is_error is True
    assert res.status_code == 1


def test_an_unknown_status_stays_unknown() -> None:
    """判不出成败必须留 None——猜 True 压掉真失败，猜 False 造假警报。"""
    events = _drain([_item_completed("call_1", status="in_progress",
                                     exit_code=None)])
    res = next(e for e in events if e.event == EVENT_TOOL_RESULT)
    assert res.is_error is None


# ── 2. 隐私白名单（这批的重头） ─────────────────────────────────────────

def test_content_fields_never_leak() -> None:
    """每条记录都塞了 POISON，输出里一个字符都不许有。"""
    records = [
        _session_meta(),
        _function_call(),
        _rec("response_item", {"type": "reasoning", "id": "r1",
                               "content": POISON, "summary": POISON,
                               "encrypted_content": POISON}),
        _rec("response_item", {"type": "message", "id": "m1",
                               "role": "assistant", "content": POISON,
                               "phase": POISON, "status": "completed"}),
        _item_completed(),
        _rec("response_item", {"type": "function_call_output",
                               "call_id": "call_1", "id": "o1",
                               "name": "shell", "output": POISON}),
        _task("task_complete"),
        _rec("event_msg", {"type": "agent_message", "message": POISON,
                           "phase": POISON}),
        _rec("event_msg", {"type": "user_message", "message": POISON,
                           "text_elements": [POISON]}),
        _rec("event_msg", {"type": "turn_aborted", "turn_id": TURN,
                           "reason": POISON, "duration_ms": 5}),
    ]
    events = _drain(records)
    assert events, "一条事件都没产出，测试没意义"
    for event in events:
        blob = " ".join(str(getattr(event, f, "") or "")
                        for f in type(event).model_fields)
        assert POISON not in blob, f"{event.event} 漏了内容字段"


def test_the_command_is_not_carried() -> None:
    """`UnifiedEvent.command` 不填——那要读 arguments，在白名单外。

    后果（写进适配器 docstring）：删除类规则看不见 codex 的命令。
    """
    events = _drain([_session_meta(), _function_call()])
    use = next(e for e in events if e.event == EVENT_TOOL_USE)
    assert use.command is None
    # summary 只说"哪个工具"，不说参数
    assert "shell" in use.summary
    assert POISON not in use.summary


# ── 3. 会话归属 ────────────────────────────────────────────────────────

def test_turn_id_is_not_the_session_id() -> None:
    """turn_id 是**轮次**不是会话。拿它当会话 id 会把一个会话劈成 N 个桶。"""
    events = _drain([_session_meta(), _task("task_started"),
                     _task("task_complete")])
    for event in events:
        assert event.session == SESSION, "轮次被当成了会话"
    assert len({e.session for e in events}) == 1


def test_cwd_comes_from_session_meta() -> None:
    events = _drain([_session_meta(), _function_call()])
    assert all(e.working_directory == CWD for e in events)


def test_events_before_session_meta_get_the_cached_session() -> None:
    """没有 session_meta 时退回适配器记住的当前会话——不返回空。"""
    events = _drain([_session_meta(), _function_call()])
    use = next(e for e in events if e.event == EVENT_TOOL_USE)
    assert use.session == SESSION


# ── 4. offset / 启动跳历史 / 空文件 ────────────────────────────────────

def _write_rollout(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def test_only_new_lines_are_read(tmp_path: Path) -> None:
    # session_meta 不产事件（只填 cwd 缓存），所以这里是 1 条不是 2 条
    path = tmp_path / "rollout-a.jsonl"
    _write_rollout(path, [_session_meta(), _function_call("call_1")])
    events, offset = read_new_rollout_events(path, 0)
    assert [e.tool_use_id for e in events] == ["call_1"]

    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_function_call("call_2")) + "\n")
    events, offset2 = read_new_rollout_events(path, offset)
    assert [e.tool_use_id for e in events] == ["call_2"]
    assert offset2 > offset


def test_a_broken_line_does_not_kill_the_rest(tmp_path: Path) -> None:
    """一行坏 JSON 只跳过那一行——否则整个文件后面的都读不到。"""
    path = tmp_path / "rollout-b.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(_session_meta()) + "\n")
        handle.write("{ 这不是 json\n")
        handle.write(json.dumps(_function_call("call_9")) + "\n")
    events, _ = read_new_rollout_events(path, 0)
    assert [e.tool_use_id for e in events] == ["call_9"]


def test_a_file_that_existed_at_startup_starts_at_the_end(tmp_path: Path) -> None:
    """启动时就在的文件不把几个月历史倒进来播。"""
    path = tmp_path / "rollout-old.jsonl"
    _write_rollout(path, [_session_meta(), _function_call("call_old")])
    adapter = CodexAdapter(tmp_path)
    assert adapter.poll() == []

    # 追加（不是重写）：rollout 是 append-only 的
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_function_call("call_new")) + "\n")
    events = adapter.poll()
    assert [e.tool_use_id for e in events] == ["call_new"]


def test_an_empty_file_at_startup_is_not_permanently_skipped(
        tmp_path: Path) -> None:
    """空文件跳完 offset 仍是 0——不另记账就会永久读不到（CC 那边 L 条②）。"""
    (tmp_path / "rollout-empty.jsonl").write_text("", encoding="utf-8")
    adapter = CodexAdapter(tmp_path)
    assert adapter.poll() == []
    assert adapter.poll() == []          # 关键的第二轮

    _write_rollout(tmp_path / "rollout-empty.jsonl",
                   [_session_meta(), _function_call("call_1")])
    events = adapter.poll()
    assert [e.tool_use_id for e in events] == ["call_1"]


def test_a_missing_dir_yields_nothing(tmp_path: Path) -> None:
    assert iter_rollout_files(tmp_path / "nope") == []
    assert CodexAdapter(tmp_path / "nope").poll() == []


# ── 5. 迁移后的新格式（.jsonl.zst）：读不了，但不许静默 ──────────────────

def test_compressed_rollouts_are_not_read_as_jsonl(tmp_path: Path) -> None:
    """``.jsonl.zst`` 不进 jsonl 列表——混在一起的话每一行都解析失败，
    表现是"零事件"而不是"读不了"，那正是要避免的静默失效。"""
    (tmp_path / "rollout-a.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfd garbage")
    _write_rollout(tmp_path / "rollout-b.jsonl", [_session_meta()])
    assert [p.name for p in iter_rollout_files(tmp_path)] == ["rollout-b.jsonl"]
    assert len(iter_compressed_rollout_files(tmp_path)) == 1


def test_compressed_rollouts_produce_a_note_not_silence(tmp_path: Path) -> None:
    """升级 Codex 之后三角色播报会全部失效——必须有一句话说明为什么。

    2026-11-29 联网侦查：``migrate-rollouts`` 之后 rollout 变成
    zstd 压缩分片（上游 main ``rollout_migration.rs:1334-1390``），
    而 CPython 到 3.13 没有 zstd、本插件零依赖，所以读不了。
    静默的代价是用户只觉得"同桌猫最近不说话了"。
    """
    adapter = CodexAdapter(tmp_path)
    assert adapter.unreadable_note() == ""
    adapter.poll()
    assert adapter.unreadable_note() == "", "还没有新格式文件，不该乱说话"

    (tmp_path / "rollout-new.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfd x")
    adapter.poll()
    note = adapter.unreadable_note()
    assert ".jsonl.zst" in note
    assert "读不了" in note


def test_the_compressed_note_is_not_repeated_every_poll(tmp_path: Path) -> None:
    """同一批文件不该每 3 秒刷一条 warning——那会把删除记录冲出日志（B4）。"""

    class ListLogger:
        def __init__(self) -> None:
            self.warnings: list[str] = []

        def warning(self, message: str, *args: object) -> None:
            self.warnings.append(str(message).format(*args) if args
                                 else str(message))

    logger = ListLogger()
    (tmp_path / "rollout-new.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfd x")
    adapter = CodexAdapter(tmp_path, logger=logger)
    for _ in range(5):
        adapter.poll()
    assert len(logger.warnings) == 1, f"限频没生效，刷了 {len(logger.warnings)} 条"


def test_rollout_reads_are_bounded_per_poll(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records = [_function_call(f"call_{i}") for i in range(4)]
    path = tmp_path / "bounded.jsonl"
    _write_rollout(path, records)
    limit = path.stat().st_size // 2
    monkeypatch.setattr(codex_mod, "JSONL_READ_MAX_BYTES", limit)

    offset = 0
    events = []
    while offset < path.stat().st_size:
        got, new_offset = read_new_rollout_events(path, offset)
        assert new_offset > offset
        assert new_offset - offset <= limit
        events.extend(got)
        offset = new_offset
    assert [event.tool_use_id for event in events] == [f"call_{i}" for i in range(4)]


def test_oversized_rollout_line_is_skipped_without_sticking(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    valid = json.dumps(_function_call("call_ok")).encode("utf-8") + b"\n"
    limit = len(valid) + 1
    monkeypatch.setattr(codex_mod, "JSONL_READ_MAX_BYTES", limit)
    path = tmp_path / "oversized.jsonl"
    path.write_bytes(b"x" * (limit * 3) + b"\n" + valid)

    offset = 0
    events = []
    while offset < path.stat().st_size:
        got, new_offset = read_new_rollout_events(path, offset)
        assert new_offset > offset
        events.extend(got)
        offset = new_offset
    assert [event.tool_use_id for event in events] == ["call_ok"]


def test_rollout_intent_survives_incremental_polls_and_stays_memory_only(
        tmp_path: Path) -> None:
    path = tmp_path / "rollout-intent.jsonl"
    _write_rollout(path, [
        _session_meta(),
        _rec("response_item", {"type": "message", "role": "user",
                               "content": [{"type": "input_text", "text": "修复标题"}]}),
        _rec("response_item", {"type": "message", "role": "assistant",
                               "content": [{"type": "output_text", "text": "先读渲染代码"}]}),
    ])
    cache = {}
    cwd = CwdCache()
    events, offset = read_new_rollout_events(path, 0, cwd, intent_cache=cache)
    assert events == []
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(_function_call("intent-call")) + "\n")
    events, _offset = read_new_rollout_events(
        path, offset, cwd, intent_cache=cache)
    use = next(event for event in events if event.event == EVENT_TOOL_USE)
    assert use.intent_user_task == "修复标题"
    assert use.intent_agent_lead == "先读渲染代码"
    assert "intent_user_task" not in use.model_dump()
    assert "修复标题" not in repr(use)
    assert "intent_agent_lead" not in use.model_dump()
