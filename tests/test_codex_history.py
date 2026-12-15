"""Codex 的 SQLite 历史投影：三角色 + **隐私白名单**。

## 为什么隐私测试是这批的重头

投影的 `thread_items.item_json` 是**整条 item 的 JSON 原文**——里面可能有
`text` / `content` / `summary` / `changes[].diff` / `command` /
`aggregatedOutput` / reasoning。换数据源不等于换红线，所以这里照
`tests/test_opencode_adapter.py` 的老规矩：走 `pragma table_info`
**给每一列投一个独特的毒丸**（内容键同理），断言它一个字都不在输出里。

## 覆盖什么

1. 三角色都出来（action / outcome / boundary）；
2. 隐私白名单（**逐列投毒**，上游加列自动被毒到）；
3. 游标增量（只读新行，且不会因为"空库跳完还是 0"而永久读不到）；
4. 只读的两种模式（有 `-wal` 走 `mode=ro`，没有走 `immutable=1`）——
   分不分得清靠的是 **WAL 模式但无 `-wal` 文件**的库，普通 rollback 库
   两个分支都不新建文件，那条用例会空转；文件名含 `#` / `%` 也必须
   先按 URI 编码；
5. 投影为空而磁盘有 rollout → `stale_note` 说实话；
6. 毫秒时间戳不会 OverflowError；
7. 适配器优先读投影，且**不双播**；
8. 三个入口（`read_new_history_events` / `projection_state` / `stale_note`）
   都不许在用户目录里新建 `-wal` / `-shm`。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path

import plugin.plugins.agent_deskmate.adapters.codex as codex_module
import pytest
from plugin.plugins.agent_deskmate.adapters.codex import CodexAdapter
from plugin.plugins.agent_deskmate.adapters.codex_history import (
    HistoryReadError,
    HistoryTemporarilyUnavailable,
    _sqlite_uri,
    current_cursor,
    history_db_path,
    iter_history_dbs,
    probe,
    projection_state,
    read_new_history_events,
    read_new_history_intents,
    stale_note,
)
from plugin.plugins.agent_deskmate.events import (
    EVENT_TOOL_RESULT,
    EVENT_TOOL_USE,
    EVENT_TURN_END,
)

POISON = "POISON_SHOULD_NEVER_LEAK"
#: 整数列的毒丸。那些列（ordinal / offset / 时间戳）本身不装内容，但同样
#: 不许被取进输出——给它们一个看得见的数，"多取了一列"才现形。
POISON_INT = 991231991
SESSION = "01a2123f-a3db-7f52-b912-0be4b5b916d0"
CWD = "D:\\work\\codex-proj"
TS_MS = 1795926640000

SCHEMA = """
CREATE TABLE thread_items (
    thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INTEGER,
    created_at_ms INTEGER, item_json TEXT, item_type TEXT,
    updated_at_ordinal INTEGER, started_at_ms INTEGER, completed_at_ms INTEGER
);
CREATE TABLE thread_turns (
    thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER, status TEXT,
    error_json TEXT, started_at INTEGER, completed_at INTEGER,
    duration_ms INTEGER, first_user_item_id TEXT, final_agent_item_id TEXT,
    rollout_byte_offset INTEGER, rollout_end_ordinal INTEGER,
    rollout_end_byte_offset INTEGER, root_turn_id TEXT
);
CREATE TABLE thread_history_projection_state (
    thread_id TEXT, next_rollout_byte_offset INTEGER,
    next_rollout_ordinal INTEGER
);
CREATE TABLE thread_realtime_items (
    thread_id TEXT, item_id TEXT, rollout_ordinal INTEGER,
    created_at_ms INTEGER, item_type TEXT, item_json TEXT
);
"""

#: 白名单列：`adapters/codex_history.py` 两条 SELECT 显式取的那些。
#: **SQL 改一处，这里就要跟着改**——忘了改，那一列还带着毒丸，隐私那条
#: 用例当场红，逼人先想清楚"新取的这个列是元数据还是内容"。
#:
#: 注意 SQL 实际还取了 `thread_items.turn_id` 与 `thread_turns.rollout_ordinal`
#: （`codex_history.py:198` 与 `:220` 两条 SELECT 里都有），而模块 docstring
#: 那张白名单表漏了这两个——文档待修，**别照文档改**。
_SAFE_COLUMNS = {
    ("thread_items", "thread_id"), ("thread_items", "turn_id"),
    ("thread_items", "item_id"), ("thread_items", "rollout_ordinal"),
    ("thread_items", "created_at_ms"), ("thread_items", "item_type"),
    ("thread_turns", "thread_id"), ("thread_turns", "turn_id"),
    ("thread_turns", "rollout_ordinal"), ("thread_turns", "status"),
    ("thread_turns", "started_at"), ("thread_turns", "completed_at"),
    ("thread_turns", "duration_ms"),
    ("thread_history_projection_state", "thread_id"),
    ("thread_history_projection_state", "next_rollout_ordinal"),
}

#: `item_json` 里的内容键。`$.status` / `$.exitCode` / `$.durationMs` /
#: `$.cwd` 是白名单（元数据），**一个都不在这张表里**。
_ITEM_CONTENT_KEYS = (
    "command", "aggregatedOutput", "text", "content", "summary", "changes",
    "reasoning", "stderr", "stdout", "parsed_cmd", "diff", "input", "output",
    "arguments", "error", "message", "patch", "files",
)


def _db(tmp_path: Path, *, name: str = "thread_history_1.sqlite") -> Path:
    path = tmp_path / name
    connection = sqlite3.connect(path)
    try:
        connection.executescript(SCHEMA)
        connection.commit()
    finally:
        connection.close()
    return path


def _item(ordinal: int, *, call_id: str = "call_1", status: str = "completed",
          exit_code: int | None = 0, duration: int = 41,
          cwd: str | None = CWD) -> None:
    """一条 commandExecution item。内容键全部投毒。"""
    payload = {
        "type": "commandExecution",
        "status": status,
        "exitCode": exit_code,
        "durationMs": duration,
        "command": POISON,
        "aggregatedOutput": POISON,
        "cwd": cwd,
    }
    return payload


def _feed(path: Path, rows: list[tuple]) -> None:
    connection = sqlite3.connect(path)
    try:
        with connection:
            for row in rows:
                connection.execute(
                    "INSERT INTO thread_items (thread_id, turn_id, item_id, "
                    "rollout_ordinal, created_at_ms, item_json, item_type) "
                    "VALUES (?,?,?,?,?,?,?)", row)
    finally:
        connection.close()


def _turn(path: Path, *, ordinal: int = 500, status: str = "completed") -> None:
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute(
                "INSERT INTO thread_turns (thread_id, turn_id, "
                "rollout_ordinal, status, started_at, completed_at, "
                "duration_ms, error_json) VALUES (?,?,?,?,?,?,?,?)",
                (SESSION, "turn-1", ordinal, status, 1795926640000,
                 1795926700000, 60000, json.dumps({"message": POISON})))
    finally:
        connection.close()


def _item_row(ordinal: int, payload: dict, *, call_id: str = "call_1",
              item_type: str = "commandExecution") -> tuple:
    return (SESSION, "turn-1", call_id, ordinal, TS_MS + ordinal,
            json.dumps(payload, ensure_ascii=False), item_type)


def _blob(event: object) -> str:
    return " ".join(str(getattr(event, field, "") or "")
                    for field in type(event).model_fields)


def _plant(value: object, label: str, poisons: dict[str, str]) -> None:
    """把一棵 JSON 值里所有毒丸登记下来（毒丸格式 `POISON::…`）。"""
    if isinstance(value, int) and value == POISON_INT:
        poisons[str(value)] = label
    elif isinstance(value, str) and value.startswith(POISON):
        poisons[value] = label
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _plant(item, f"{label}[{index}]", poisons)
    elif isinstance(value, dict):
        for key, item in value.items():
            _plant(item, f"{label}.{key}", poisons)


def _poison_row(connection: sqlite3.Connection, table: str,
                real: dict[str, object]) -> dict[str, str]:
    """往 `table` 插一行：`real` 里的列留真值，**其余每一列一个独立毒丸**。

    走 `pragma table_info` 而不是手写 INSERT 列清单（范本
    `tests/test_opencode_adapter.py:128`）：上游给表加一个内容列时新列
    自动被投毒，"SQL 多取了一列并把它用上"当场现形，而不是等真机泄露。
    手写列清单的话新列在 fixture 里是 NULL，毒丸不在，测试照绿。
    （`SELECT *` 本身不必然泄露——多取的列没人用就没事；这条盯的是
    **值进了输出**，那才是泄露。）

    返回 `{毒丸: 列名}`，供断言点名漏的是哪一列。
    """
    columns = connection.execute(f"PRAGMA table_info({table})").fetchall()
    names: list[str] = []
    values: list[object] = []
    poisons: dict[str, str] = {}
    for column in columns:
        name, declared = column[1], (column[2] or "").upper()
        names.append(name)
        if (table, name) in _SAFE_COLUMNS:
            if name not in real:
                raise AssertionError(
                    f"{table}.{name} 是白名单列却没给真值——SQL 加了列，"
                    "这里要同步")
            raw: object = real[name]
        elif name in real:
            # 内容列（`item_json`）：值必须是**合法 JSON**，否则
            # `json_valid` 把这行滤掉、事件根本不产出，测试失去意义。
            # 所以毒下在它内部每一个非白名单键上。
            raw = real[name]
        elif "INT" in declared:
            raw = POISON_INT
        else:
            raw = f"{POISON}::{table}.{name}"
        _plant(raw, f"{table}.{name}", poisons)
        values.append(json.dumps(raw, ensure_ascii=False)
                      if isinstance(raw, dict) else raw)
    connection.execute(
        f"INSERT INTO {table} ({', '.join(names)}) "
        f"VALUES ({', '.join('?' * len(values))})", values)
    return poisons


def _poisoned_item() -> dict[str, object]:
    """一条 commandExecution 的 `item_json`：白名单四个键留真值，内容键全毒。"""
    payload: dict[str, object] = {
        "type": "commandExecution", "status": "completed", "exitCode": 0,
        "durationMs": 41, "cwd": CWD,
    }
    for key in _ITEM_CONTENT_KEYS:
        payload[key] = f"{POISON}::item_json.${key}"
    # 嵌套的也要有：`changes[].diff` 是审阅点名的内容形状
    payload["changes"] = [
        {"path": f"{POISON}::item_json.$.changes[0].path",
         "diff": f"{POISON}::item_json.$.changes[0].diff"},
    ]
    return payload


# ── 1. 三角色 ───────────────────────────────────────────────────────────

def test_all_three_roles_come_out(tmp_path: Path) -> None:
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10))])
    _turn(path, ordinal=500)
    events, items_cursor, turns_cursor = read_new_history_events(path, 0)
    kinds = {e.event for e in events}
    assert EVENT_TOOL_USE in kinds
    assert EVENT_TOOL_RESULT in kinds
    assert EVENT_TURN_END in kinds
    # 游标是 rowid，**两张表各一个**：这一轮各插了一行，所以都是 1。
    # （曾经用 rollout_ordinal 当单个全局游标，那条断言写的是 500——
    #  ordinal 是按 thread 各自数的，全局收一个整数会让新会话被永久过滤。）
    assert items_cursor == 1, f"items 游标没走：{items_cursor}"
    assert turns_cursor == 1, f"turns 游标没走：{turns_cursor}"
    assert all(e.agent == "codex" for e in events)
    assert all(e.session == SESSION for e in events)


def test_action_and_outcome_pair_on_item_id(tmp_path: Path) -> None:
    """配对靠 `item_id`——投影里没有 call_id 那个概念，item_id 就是它。"""
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10), call_id="call_abc")])
    events, _, _ = read_new_history_events(path, 0)
    use = next(e for e in events if e.event == EVENT_TOOL_USE)
    res = next(e for e in events if e.event == EVENT_TOOL_RESULT)
    assert use.tool_use_id == res.tool_use_id == "call_abc"


def test_a_failed_command_is_an_error_outcome(tmp_path: Path) -> None:
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10, status="failed", exit_code=1))])
    events, _, _ = read_new_history_events(path, 0)
    res = next(e for e in events if e.event == EVENT_TOOL_RESULT)
    assert res.is_error is True
    assert res.status_code == 1


def test_an_in_progress_item_produces_no_outcome(tmp_path: Path) -> None:
    """判不出成败就丢——猜 True 压掉真失败，猜 False 造假警报。"""
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10, status="inProgress"))])
    events, _, _ = read_new_history_events(path, 0)
    assert [e.event for e in events] == [EVENT_TOOL_USE]


def test_a_file_change_is_an_outcome_too(tmp_path: Path) -> None:
    """`fileChange` 与 `commandExecution` 同级——改文件也是动作。"""
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10), item_type="fileChange")])
    events, _, _ = read_new_history_events(path, 0)
    assert {e.event for e in events} == {EVENT_TOOL_USE, EVENT_TOOL_RESULT}


def test_content_item_types_are_ignored(tmp_path: Path) -> None:
    """reasoning / agentMessage / userMessage 是对话内容，读了也没有 role。"""
    path = _db(tmp_path)
    _feed(path, [
        _item_row(10, {"text": POISON}, item_type="reasoning"),
        _item_row(11, {"text": POISON}, item_type="agentMessage"),
        _item_row(12, {"text": POISON}, item_type="userMessage"),
    ])
    events, _, _ = read_new_history_events(path, 0)
    assert events == []


def test_a_turn_status_maps_to_words(tmp_path: Path) -> None:
    path = _db(tmp_path)
    for ordinal, status in ((10, "completed"), (11, "failed"),
                            (12, "interrupted")):
        _turn(path, ordinal=ordinal, status=status)
    events, _, _ = read_new_history_events(path, 0)
    by_summary = {e.summary: e for e in events}
    assert "一轮结束" in by_summary
    assert "一轮失败" in by_summary
    assert "一轮中止" in by_summary


def test_millisecond_timestamps_do_not_overflow(tmp_path: Path) -> None:
    """投影的时间戳是**毫秒**。`to_iso_utc` 吃秒，直接喂会 OverflowError。

    2026-11-29 实测踩过，所以这条盯着。
    """
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10))])
    _turn(path, ordinal=500)
    events, _, _ = read_new_history_events(path, 0)
    assert events, "一条都没产出"
    for event in events:
        assert event.ts, "时间戳是空的"
        assert "T" in event.ts, f"不像 ISO8601：{event.ts!r}"


# ── 2. 隐私白名单（这批的重头） ─────────────────────────────────────────

def test_content_fields_never_leak(tmp_path: Path) -> None:
    """每一列都投毒，输出里一个字符都不许有。

    投毒走 `pragma table_info`（见 `_poison_row`）：**每一列一个独立毒丸**，
    所以断言能点名漏的是哪一列。2026-11-30 交叉审阅指出这条原先的 docstring
    自称"逐列投毒"却不成立——`_feed` / `_turn` 手写 INSERT 列清单，
    `thread_items` 真机 10 列只写 7、`thread_turns` 13 列只写 8，其余为 NULL：
    上游加一个内容列、或者有人给 SQL 多取一列并把它用上，新列在 fixture 里
    是 NULL，毒丸不在，这条会照绿——而那正是它唯一要拦的改动。

    `item_json` 原文**整列**在白名单外——只用 `json_extract` 抠四个元数据键，
    所以它内部每一个非白名单键各塞一个独立毒丸。
    """
    path = _db(tmp_path)
    poisons: dict[str, str] = {}
    connection = sqlite3.connect(path)
    try:
        with connection:
            poisons.update(_poison_row(connection, "thread_items", {
                "thread_id": SESSION, "turn_id": "turn-1",
                "item_id": "call_1", "rollout_ordinal": 10,
                "created_at_ms": TS_MS, "item_type": "commandExecution",
                "item_json": _poisoned_item(),
            }))
            # thread_turns.error_json 可能带堆栈/路径——同样逐列投毒
            poisons.update(_poison_row(connection, "thread_turns", {
                "thread_id": SESSION, "turn_id": "turn-1",
                "rollout_ordinal": 500, "status": "completed",
                "started_at": TS_MS, "completed_at": TS_MS + 60000,
                "duration_ms": 60000,
            }))
            poisons.update(_poison_row(
                connection, "thread_history_projection_state",
                {"thread_id": SESSION, "next_rollout_ordinal": 91}))
            # thread_realtime_items 整表不在白名单——六列全毒
            poisons.update(_poison_row(connection, "thread_realtime_items",
                                        {}))
    finally:
        connection.close()

    events, _, _ = read_new_history_events(path, 0)
    assert events, "一条事件都没产出，测试没意义"
    for event in events:
        blob = _blob(event)
        leaked = sorted(label for poison, label in poisons.items()
                        if poison in blob)
        assert not leaked, f"{event.event} 漏了这些列：{leaked}"


def test_the_summary_names_the_kind_not_the_command(tmp_path: Path) -> None:
    """summary 说"哪一类执行"，不说执行了什么。"""
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10))])
    events, _, _ = read_new_history_events(path, 0)
    use = next(e for e in events if e.event == EVENT_TOOL_USE)
    assert "commandExecution" in use.summary
    assert POISON not in use.summary


def test_command_is_not_carried(tmp_path: Path) -> None:
    """`UnifiedEvent.command` 不填——那要读 item_json 里的 command，是内容。

    后果与 rollout tail 那条路一样：删除类规则看不见 codex 的命令。
    这是有意的第一步，见适配器 docstring。
    """
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10))])
    events, _, _ = read_new_history_events(path, 0)
    use = next(e for e in events if e.event == EVENT_TOOL_USE)
    assert use.command is None


def test_cwd_is_carried_but_nothing_else_from_the_item(tmp_path: Path) -> None:
    """`$.cwd` 是特意放进白名单的（元数据，不是内容），其余内容键一个不取。

    不取 cwd 的话 Codex 的事件全都没有 `working_directory`，
    「在目录 X」与 mine.roots 归因两项功能对 Codex 全部失效。
    """
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10, cwd=CWD))])
    events, _, _ = read_new_history_events(path, 0)
    use = next(e for e in events if e.event == EVENT_TOOL_USE)
    assert use.working_directory == CWD


def test_a_missing_cwd_is_not_invented(tmp_path: Path) -> None:
    """不是每条 commandExecution 都带 cwd（本机实测 336/376）。补不上就空着。"""
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10, cwd=None))])
    events, _, _ = read_new_history_events(path, 0)
    use = next(e for e in events if e.event == EVENT_TOOL_USE)
    assert use.working_directory is None


# ── 3. 游标增量 ────────────────────────────────────────────────────────

def test_only_new_rows_are_read(tmp_path: Path) -> None:
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10), call_id="call_a")])
    events, items, turns = read_new_history_events(path, 0)
    assert [e.tool_use_id for e in events if e.event == EVENT_TOOL_USE] == \
        ["call_a"]

    _feed(path, [_item_row(20, _item(20), call_id="call_b")])
    events2, items2, turns2 = read_new_history_events(path, items, turns)
    assert [e.tool_use_id for e in events2 if e.event == EVENT_TOOL_USE] == \
        ["call_b"]
    assert items2 > items, "游标没往前走，下一轮会重播"


def test_an_empty_db_is_not_permanently_skipped(tmp_path: Path) -> None:
    """空库第一轮游标还是 0——不能因此把下一轮也当成"已经读过"。

    这是 CC 那边 L② 踩过的坑（拿 offset==0 当"跳过了"的标记），
    投影这条路游标天然不会犯：空库返回的游标就是 0，而下轮照样从 0 读。
    """
    path = _db(tmp_path)
    events, items, turns = read_new_history_events(path, 0)
    assert events == [] and items == 0 and turns == 0
    _feed(path, [_item_row(10, _item(10), call_id="call_1")])
    events2, _, _ = read_new_history_events(path, items, turns)
    assert [e.tool_use_id for e in events2 if e.event == EVENT_TOOL_USE] == \
        ["call_1"]


def test_a_row_without_an_id_is_skipped(tmp_path: Path) -> None:
    """没有 item_id 就无法配对，而配对是 outcome 的全部意义。"""
    path = _db(tmp_path)
    _feed(path, [(SESSION, "turn-1", "", 10, 1795926640000,
                  json.dumps(_item(10)), "commandExecution")])
    events, _, _ = read_new_history_events(path, 0)
    assert events == []


# ── 3b. 2026-11-30 真机抓到的两个游标 bug ─────────────────────────────
#
# 同一次真机测试抓出两个，都只在投影这条路上有（jsonl 那条路早就防住了）：
#
# 1. **冷启动整段重放**——游标初始化成 0，每次插件启动都把全部历史当新事件
#    读进来。本机 63 个历史会话在一轮 poll 里全部重播，用户看到几十条
#    「出事了」「在兜圈子」的假警报。
# 2. **`rollout_ordinal` 是按 thread 各自数的**——老代码拿它当单个全局整数，
#    一旦任何会话累计超过约 90 条，新开会话（从序号 9 开始写）被永久过滤。
#    症状是"跑一阵之后 Codex 观测静默失效"，且没有任何报错。

def test_a_cold_start_does_not_replay_history(tmp_path: Path) -> None:
    """冷启动不重播：`current_cursor` 把游标推到两表的末尾。"""
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10), call_id="old_1")])
    _feed(path, [_item_row(20, _item(20), call_id="old_2")])
    _turn(path, ordinal=500)

    items, turns = current_cursor(path)
    assert (items, turns) == (2, 1), "冷启动游标该落在两表的末尾"
    events, new_items, new_turns = read_new_history_events(path, items, turns)
    assert events == [], "冷启动把历史重播了"
    assert (new_items, new_turns) == (items, turns)


def test_a_session_that_starts_afterwards_is_still_read(
        tmp_path: Path) -> None:
    """冷启动之后新写的会话照样读得到——跳历史不能把活人也跳掉。"""
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10), call_id="old_1")])
    items, turns = current_cursor(path)

    _feed(path, [_item_row(11, _item(11), call_id="new_1")])
    events, new_items, _ = read_new_history_events(path, items, turns)
    assert [e.tool_use_id for e in events if e.event == EVENT_TOOL_USE] == \
        ["new_1"]
    assert new_items > items


def test_a_new_thread_with_a_low_ordinal_is_not_filtered_out(
        tmp_path: Path) -> None:
    """**`rollout_ordinal` 是按 thread 各自数的**，新会话从序号 9 开始写。

    本机实测：63 个 thread，每个的区间都是 `min=9 max=92` 这种，48 个 thread
    的整体区间压在全局 max 的一半以下。老代码 `WHERE rollout_ordinal > ?`
    收单个整数，所以这个形状下新会话会被**永久过滤**。

    这条用例就是那个形状：先读一个跑到 ordinal 96 的老会话，
    再来一个从 ordinal 9 开始的新会话——它必须被读到。
    """
    path = _db(tmp_path)
    _feed(path, [_item_row(96, _item(96), call_id="old_high")])
    events, items, turns = read_new_history_events(path, 0)
    assert [e.tool_use_id for e in events if e.event == EVENT_TOOL_USE] == \
        ["old_high"]

    # 新会话：ordinal 从 9 重新开始（老代码的游标此时已经是 96，会把它滤掉）
    _feed(path, [_item_row(9, _item(9), call_id="new_low")])
    events2, _, _ = read_new_history_events(path, items, turns)
    assert [e.tool_use_id for e in events2 if e.event == EVENT_TOOL_USE] == \
        ["new_low"], "ordinal 低的新会话被旧游标过滤掉了"


def test_the_two_tables_have_independent_cursors(tmp_path: Path) -> None:
    """两表的 rowid 是两套独立序列，游标不能合成一个整数。

    本机实测 `thread_items` 1..546、`thread_turns` 1..67。合成一个整数
    会让序号小的那张表永远读不到——items 走到 546 之后 turns 的游标也变成
    546，从此一行 turn 都进不来，「这一轮跑完了」全部消失。
    """
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10), call_id="call_a")])
    items, turns = read_new_history_events(path, 0)[1:]
    assert items == 1 and turns == 0, "只插了 item，turns 游标该停在 0"

    _turn(path, ordinal=500)
    events, items2, turns2 = read_new_history_events(path, items, turns)
    assert items2 == 1, "items 没有新行，游标不该动"
    assert turns2 == 1, "turns 有新行，游标该走"
    assert any(e.event == EVENT_TURN_END for e in events)


def test_current_cursor_is_zero_when_there_is_nothing(tmp_path: Path) -> None:
    assert current_cursor(tmp_path / "nope.sqlite") == (0, 0)
    assert current_cursor(_db(tmp_path)) == (0, 0)


# ── 4. 只读的两种模式 ──────────────────────────────────────────────────

def _db_in_wal_mode_without_a_wal_file(tmp_path: Path) -> Path:
    """**WAL 模式、但磁盘上没有 `-wal` 文件**的库。

    `PRAGMA journal_mode=WAL` 之后**干净关闭**会 checkpoint 并把 `-wal`
    删掉，只剩主库——而文件头里仍写着"我是 WAL"（字节 18/19 = 2，实测）。

    只有这个形状分得出 `_connect` 的两个分支：`immutable=1` 忽略那个
    不存在的 WAL、照常读、不碰目录；`mode=ro` 为了建 `-shm` 会去动用户的
    目录。**普通 rollback 库不行**——`mode=ro` 在它上面也不新建任何文件，
    两个分支行为一模一样，用例空转（2026-11-30 交叉审阅抓到）。
    """
    path = _db(tmp_path)
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "INSERT INTO thread_items (thread_id, turn_id, item_id, "
            "rollout_ordinal, created_at_ms, item_json, item_type) "
            "VALUES (?,?,?,?,?,?,?)",
            _item_row(10, _item(10), call_id="call_no_wal"))
        connection.execute(
            "INSERT INTO thread_history_projection_state VALUES (?,?,?)",
            (SESSION, 0, 91))
        connection.commit()
    finally:
        # 干净关闭 = checkpoint + 删 `-wal`。**不能留着 writer 连接**：
        # 那样 `-wal` 还在，验的就是"有 -wal 走 mode=ro"那条分支了。
        connection.close()
    wal = path.with_name(path.name + "-wal")
    assert not wal.is_file(), "关闭后 -wal 还在，没造成要验的形状"
    return path


def test_a_db_without_a_wal_is_opened_immutable(tmp_path: Path) -> None:
    """没有 `-wal` 文件走 `immutable=1`——`mode=ro` 会在用户目录里新建
    `-wal` 与 `-shm`，为了"只读"去动用户的库不行。

    用 `_db_in_wal_mode_without_a_wal_file` 造库：那种库上 `immutable=1`
    是对的，`mode=ro` 会新建 `-wal` + `-shm`。拿普通 rollback 库试的话
    两条路都不新建文件，把 `immutable=1` 删掉它照样绿。
    """
    path = _db_in_wal_mode_without_a_wal_file(tmp_path)
    before = {p.name for p in tmp_path.iterdir()}
    events, _, _ = read_new_history_events(path, 0)
    after = {p.name for p in tmp_path.iterdir()}
    assert after == before, f"只读却新建了文件：{after - before}"
    assert events, "immutable 把整个库忽略了——那是另一条分支的坏法"


@pytest.mark.parametrize("with_wal", [False, True])
def test_a_db_path_with_hash_and_percent_is_read_only(
        tmp_path: Path, with_wal: bool) -> None:
    """URI 保留字符必须编码，且两种只读模式都能打开真实存在的库。"""
    path = _db(tmp_path, name="thread_history_#%.sqlite")
    writer = sqlite3.connect(path) if with_wal else None
    try:
        if writer is None:
            _feed(path, [_item_row(10, _item(10), call_id="call_uri")])
        else:
            writer.execute("PRAGMA journal_mode=WAL")
            with writer:
                writer.execute(
                    "INSERT INTO thread_items (thread_id, turn_id, item_id, "
                    "rollout_ordinal, created_at_ms, item_json, item_type) "
                    "VALUES (?,?,?,?,?,?,?)",
                    _item_row(10, _item(10), call_id="call_uri"))
        before = {p.name for p in tmp_path.iterdir()}
        events, items, _ = read_new_history_events(path, 0)
        after = {p.name for p in tmp_path.iterdir()}
    finally:
        if writer is not None:
            writer.close()
    assert after == before, f"只读却新建了文件：{after - before}"
    assert items == 1
    assert "call_uri" in {
        event.tool_use_id for event in events if event.event == EVENT_TOOL_USE}


@pytest.mark.skipif(os.name != "nt", reason="Windows UNC path semantics")
def test_unc_path_uses_empty_sqlite_authority() -> None:
    uri = _sqlite_uri(Path(r"\\server\share\db.sqlite"), "mode=ro")
    assert uri.startswith("file:////server/share/db.sqlite?")
    assert "invalid uri authority" not in uri


def test_wal_without_shm_is_temporarily_unavailable_without_temp_copy(tmp_path: Path) -> None:
    source = _db(tmp_path, name="source.sqlite")
    writer = sqlite3.connect(source)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        with writer:
            writer.execute(
                "INSERT INTO thread_items (thread_id, turn_id, item_id, "
                "rollout_ordinal, created_at_ms, item_json, item_type) "
                "VALUES (?,?,?,?,?,?,?)",
                _item_row(10, _item(10), call_id="call_no_shm"))
        target_dir = tmp_path / "copied"
        target_dir.mkdir()
        target = target_dir / "thread_history_1.sqlite"
        shutil.copy2(source, target)
        shutil.copy2(str(source) + "-wal", str(target) + "-wal")
    finally:
        writer.close()

    before = {p.name for p in target_dir.iterdir()}
    with pytest.raises(HistoryTemporarilyUnavailable):
        read_new_history_events(target, 0)
    with pytest.raises(HistoryTemporarilyUnavailable):
        probe(target)
    with pytest.raises(HistoryTemporarilyUnavailable):
        current_cursor(target)
    assert {p.name for p in target_dir.iterdir()} == before


def test_temporary_history_failure_keeps_cursor_pending(monkeypatch, tmp_path: Path) -> None:
    db = tmp_path / "thread_history_1.sqlite"
    db.write_bytes(b"not opened by this test")
    adapter = object.__new__(CodexAdapter)
    adapter._history_db = db
    adapter._logger = None
    state = {
        "history_broken": False,
        "history_note": "",
        "history_cursor": (0, 0),
        "history_intent_cursor": 0,
        "history_cursor_pending": True,
        "intents": {},
    }

    def unavailable(_path):
        raise HistoryTemporarilyUnavailable("temporary")

    monkeypatch.setattr(codex_module, "current_cursor", unavailable)
    assert adapter._poll_history(state) == []
    assert state["history_cursor_pending"] is True
    assert state["history_broken"] is False

    monkeypatch.setattr(codex_module, "current_cursor", lambda _path: (1, 2))
    monkeypatch.setattr(
        codex_module, "read_new_history_events",
        lambda _path, _items, _turns: ([], 3, 4),
    )
    monkeypatch.setattr(
        codex_module, "read_new_history_intents",
        lambda _path, _items: ([], 3),
    )
    assert adapter._poll_history(state) == []
    assert state["history_cursor_pending"] is False
    assert state["history_cursor"] == (3, 4)
    assert state["history_intent_cursor"] == 3


def test_projection_state_and_stale_note_do_not_create_wal_or_shm(
        tmp_path: Path) -> None:
    """这两个入口也开库、走同一个 `_connect`。

    "不新建 `-wal` / `-shm`"原先只被 `read_new_history_events` 断言过；
    换一个入口、或者哪天 `_connect` 只在一处修了，这里要红。同样用
    WAL-无-`-wal` 的库，否则这条也是空转的。
    """
    path = _db_in_wal_mode_without_a_wal_file(tmp_path)
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / "rollout-a.jsonl").write_text("{}\n", encoding="utf-8")
    before = {p.name for p in tmp_path.iterdir()}
    assert projection_state(path) == {SESSION: 91}
    # 投影有游标 → 该说"没问题"。这句话本身不重要，重要的是它走完了开库那条路
    assert stale_note(path, sessions_dir=sessions) == ""
    assert {p.name for p in tmp_path.iterdir()} == before, (
        "开库却新建了 -wal / -shm")


def test_a_db_with_a_wal_is_read_in_readonly_mode(tmp_path: Path) -> None:
    """有 `-wal` 走 `mode=ro`：`immutable=1` 会整个忽略 WAL
    （直接 `no such table`），最近的数据全丢。"""
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10), call_id="call_wal")])
    # 造一个 WAL：让 sqlite 自己切进去。
    # **writer 连接要一直开到读完再关**：SQLite 干净关闭时会 checkpoint
    # 并把 `-wal` 删掉，一关这条用例要验的「有 -wal 时走 mode=ro」就不在场了。
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        with connection:
            connection.execute(
                "INSERT INTO thread_items (thread_id, turn_id, item_id, "
                "rollout_ordinal, created_at_ms, item_json, item_type) "
                "VALUES (?,?,?,?,?,?,?)",
                _item_row(20, _item(20), call_id="call_in_wal"))
        assert path.with_name(path.name + "-wal").is_file(), (
            "没造成 WAL，用例没意义")
        events, _, _ = read_new_history_events(path, 0)
    finally:
        connection.close()
    ids = {e.tool_use_id for e in events if e.event == EVENT_TOOL_USE}
    assert "call_in_wal" in ids, "WAL 里的行没读到（immutable 会整个忽略它）"


def test_a_missing_db_yields_nothing(tmp_path: Path) -> None:
    events, items, turns = read_new_history_events(
        tmp_path / "nope.sqlite", 0)
    assert events == [] and items == 0 and turns == 0


def test_a_table_that_is_not_there_raises_instead_of_going_silent(
        tmp_path: Path) -> None:
    """表被改名 → 抛 `HistoryReadError`，**不是**返回空表。

    2026-11-30 交叉审阅抓到：老代码在这里 `except sqlite3.Error: return [], cursor`，
    于是"表被改名"表现成零事件——适配器不置 broken、不退 jsonl、不告警，
    游标冻在原地每轮重撞。实测五种坏法（垃圾字节、垃圾字节+WAL、表改名、
    截断的库、目录冒充库）全被吞。

    "不往调用方抛"≠"假装健康"：这里抛，让 `CodexAdapter._poll_history`
    能弃用投影改走 jsonl，并往日志说一句。

    顺带：构造时的 `probe` 已经把这一挡下来了，所以这条是**运行期**
    表被 drop 的形状。
    """
    path = tmp_path / "weird.sqlite"
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute("CREATE TABLE something_else (x INTEGER)")
    finally:
        connection.close()
    with pytest.raises(HistoryReadError):
        read_new_history_events(path, 7, 7)


# ── 5. stale_note：投影不对劲时说实话 ──────────────────────────────────

def test_a_healthy_projection_says_nothing(tmp_path: Path) -> None:
    path = _db(tmp_path)
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute(
                "INSERT INTO thread_history_projection_state "
                "VALUES (?,?,?)", (SESSION, 0, 91))
    finally:
        connection.close()
    assert stale_note(path) == ""


def test_an_empty_projection_with_rollouts_on_disk_warns(tmp_path: Path) -> None:
    """投影一个会话都没有，而磁盘上有 rollout——这版 codex 可能不维护投影。

    这是本模块唯一的版本风险（上游 main 把那次调用 gate 在
    `history_mode == Paginated`，本机 0.162.1 实测没这个 gate）。
    不说的后果是"读不到"表现成零事件，用户只觉得同桌猫不说话了。
    """
    path = _db(tmp_path)
    sessions = tmp_path / "sessions" / "2026" / "11" / "30"
    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / "rollout-x.jsonl").write_text("{}\n", encoding="utf-8")
    note = stale_note(path, sessions_dir=tmp_path / "sessions")
    assert "投影是空的" in note
    assert "不维护投影" in note


def test_an_empty_projection_and_no_rollouts_says_nothing(tmp_path: Path) -> None:
    """两边都没有 = 这台机器没跑过 codex，不是故障。"""
    path = _db(tmp_path)
    assert stale_note(path, sessions_dir=tmp_path / "sessions") == ""


def test_projection_state_reads_the_cursor_table(tmp_path: Path) -> None:
    path = _db(tmp_path)
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute(
                "INSERT INTO thread_history_projection_state VALUES (?,?,?)",
                (SESSION, 12, 91))
    finally:
        connection.close()
    assert projection_state(path) == {SESSION: 91}


# ── 6. 路径发现 ────────────────────────────────────────────────────────

def test_history_db_path_picks_the_newest(tmp_path: Path) -> None:
    old = _db(tmp_path, name="thread_history_1.sqlite")
    new = _db(tmp_path, name="thread_history_2.sqlite")
    import os
    import time
    os.utime(old, (time.time() - 100, time.time() - 100))
    os.utime(new, (time.time(), time.time()))
    assert history_db_path(tmp_path) == new
    assert len(iter_history_dbs(tmp_path)) == 2


def test_a_missing_dir_has_no_db(tmp_path: Path) -> None:
    assert history_db_path(tmp_path / "nope") is None
    assert iter_history_dbs(tmp_path / "nope") == []


def test_wal_and_shm_are_not_mistaken_for_databases(tmp_path: Path) -> None:
    """`-wal` / `-shm` 不是库文件——glob 会把它们算进来，然后 connect 失败。"""
    path = _db(tmp_path)
    path.with_name(path.name + "-wal").write_bytes(b"x")
    path.with_name(path.name + "-shm").write_bytes(b"x")
    assert iter_history_dbs(tmp_path) == [path]


# ── 7. 适配器：优先投影，且不双播 ──────────────────────────────────────

def test_the_adapter_prefers_the_projection(tmp_path: Path) -> None:
    """投影通的时候不读 jsonl——本机实测 63/64 个 legacy rollout 都在投影里，
    两边一起读等于全部双播。"""
    codex_home = tmp_path / ".codex"
    sessions = codex_home / "sessions" / "2026" / "11" / "30"
    sessions.mkdir(parents=True, exist_ok=True)
    db = _db(tmp_path, name="thread_history_1.sqlite")
    # 投影放在 codex_home 下，适配器从 sessions_dir.parent 找它——
    # 所以喂给适配器的必须是 sessions **根**（真实用法 `~/.codex/sessions`）。
    # 喂日期子目录的话 parent 是 `.../sessions/2026/11`，投影永远找不到，
    # 这条用例会退化成「没有投影」那条。
    db_target = codex_home / "thread_history_1.sqlite"
    db_target.write_bytes(db.read_bytes())

    adapter = CodexAdapter(codex_home / "sessions")
    # 投影行也必须在适配器构造**之后**写入，理由同下面的 rollout：
    # 适配器构造时会把游标推到投影末尾（冷启动不重播），构造前写入的行
    # 属于"历史"，第一轮不出来。而且万一「优先投影」这条坏了、真去读了
    # jsonl，jsonl_call 会真的出现——「不双播」那条断言才拦得住东西。
    _feed(db_target, [_item_row(10, _item(10), call_id="proj_call")])
    # rollout 在适配器构造**之后**落盘：万一「优先投影」这条坏了、真去读了
    # jsonl，jsonl_call 会真的出现——「不双播」那条断言才拦得住东西。
    (sessions / "rollout-a.jsonl").write_text(
        json.dumps({"type": "response_item", "timestamp": "2026-11-30T04:30:40Z",
                    "payload": {"type": "function_call", "call_id": "jsonl_call",
                                "name": "shell"}}) + "\n",
        encoding="utf-8")
    events = adapter.poll()
    ids = {e.tool_use_id for e in events if e.event == EVENT_TOOL_USE}
    assert "proj_call" in ids, "投影没被读"
    assert "jsonl_call" not in ids, "投影通了还去读 jsonl，会双播"


def test_the_adapter_falls_back_to_jsonl_without_a_projection(tmp_path: Path) -> None:
    """没有投影时 jsonl tail 照旧工作——那条路不能因为加了投影就废了。"""
    sessions = tmp_path / "sessions" / "2026" / "11" / "30"
    sessions.mkdir(parents=True, exist_ok=True)
    # 先造适配器、再落 rollout 文件：适配器把「启动时已存在的文件」记进
    # `_seen_at_startup`，第一轮 poll 就把 offset 设到文件末尾（有意的设计，
    # 不把几个月历史倒进来播）。这里要的正是「运行期新出现」的那种文件。
    adapter = CodexAdapter(sessions)
    (sessions / "rollout-a.jsonl").write_text(
        json.dumps({"type": "response_item", "timestamp": "2026-11-30T04:30:40Z",
                    "payload": {"type": "function_call", "call_id": "jsonl_call",
                                "name": "shell"}}) + "\n",
        encoding="utf-8")
    events = adapter.poll()
    assert "jsonl_call" in {e.tool_use_id for e in events
                            if e.event == EVENT_TOOL_USE}


def test_a_broken_projection_falls_back_and_says_so(tmp_path: Path) -> None:
    """投影结构坏了 → 弃用它改走 jsonl，并往日志说一句。

    2026-11-30：这一条原先**在源码下不可能绿**，两条断言互斥（要 jsonl 兜底得
    `_history_db is None`，要 warning 得它非 None 且读时抛异常）。根因是
    `read_new_history_events` 把 `sqlite3.Error` 整类吞掉返回空表，"文件不是
    数据库"也表现成零事件——那正是本模块立身要防的失败模式。
    修法是在构造时探一次（`codex_history.probe`），结构不合格就置
    `_history_broken` 并告警，回退条件也补上它。
    """
    codex_home = tmp_path / ".codex"
    # **喂 sessions 根**：适配器按 `sessions_dir.parent` 找投影，
    # 喂日期子目录的话 parent 落在 `.../2026/11`，永远找不到那份投影。
    sessions = codex_home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    broken = codex_home / "thread_history_1.sqlite"
    broken.write_bytes(b"this is not a sqlite database at all")

    class _Log:
        def __init__(self) -> None:
            self.warnings: list[str] = []

        def warning(self, message: str, *args: object) -> None:
            self.warnings.append(str(message).format(*args) if args
                                 else str(message))

    log = _Log()
    # **先构造、再落盘**：适配器构造时把"启动时已存在的文件"当历史跳过
    # （那是特性，见 CodexAdapter docstring）。反过来的话 jsonl 那条路
    # 也会被跳过，这条用例就什么都验不到。
    adapter = CodexAdapter(sessions, logger=log)
    (sessions / "2026" / "11" / "30").mkdir(parents=True, exist_ok=True)
    (sessions / "2026" / "11" / "30" / "rollout-a.jsonl").write_text(
        json.dumps({"type": "response_item",
                    "timestamp": "2026-11-30T04:30:40Z",
                    "payload": {"type": "function_call", "call_id": "jsonl_call",
                                "name": "shell"}}) + "\n",
        encoding="utf-8")

    events = adapter.poll()
    # jsonl 那条路还在出事件
    assert "jsonl_call" in {e.tool_use_id for e in events
                            if e.event == EVENT_TOOL_USE}
    assert any("历史投影不可用" in text for text in log.warnings), (
        "投影废了却没告诉用户")


def test_a_projection_broken_after_startup_falls_back_to_jsonl(tmp_path: Path) -> None:
    """健康构造后再坏，也必须走运行期异常回退，而不是两个源一起静默。"""
    codex_home = tmp_path / ".codex"
    sessions = codex_home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    db = _db(codex_home)

    class _Log:
        def __init__(self) -> None:
            self.warnings: list[str] = []

        def warning(self, message: str, *args: object) -> None:
            self.warnings.append(str(message).format(*args) if args
                                 else str(message))

    log = _Log()
    adapter = CodexAdapter(sessions, logger=log)
    connection = sqlite3.connect(db)
    try:
        connection.execute("DROP TABLE thread_items")
        connection.commit()
    finally:
        connection.close()

    (sessions / "2026" / "11" / "30").mkdir(parents=True, exist_ok=True)
    (sessions / "2026" / "11" / "30" / "rollout-a.jsonl").write_text(
        json.dumps({"type": "response_item",
                    "timestamp": "2026-11-30T04:30:40Z",
                    "payload": {"type": "function_call", "call_id": "runtime_call",
                                "name": "shell"}}) + "\n",
        encoding="utf-8")
    events = adapter.poll()
    assert "runtime_call" in {e.tool_use_id for e in events
                              if e.event == EVENT_TOOL_USE}
    assert any("历史投影读不了" in text for text in log.warnings)


def test_the_projection_cursor_advances_across_polls(tmp_path: Path) -> None:
    """游标跨轮推进，不会把同一批 item 读两遍。

    **先构造适配器、后插行**：适配器构造时会把游标推到投影末尾
    （冷启动不重播，见 `test_a_cold_start_does_not_replay_history`），
    所以构造之前就存在的行属于"历史"，第一轮本来就不该出来。
    """
    codex_home = tmp_path / ".codex"
    sessions = codex_home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    db = codex_home / "thread_history_1.sqlite"
    db.write_bytes(_db(tmp_path).read_bytes())

    adapter = CodexAdapter(sessions)
    _feed(db, [_item_row(10, _item(10), call_id="call_a")])
    first = adapter.poll()
    assert "call_a" in {e.tool_use_id for e in first if e.event == EVENT_TOOL_USE}
    # 第二轮：同一批不该再出来
    assert adapter.poll() == []
    # 新行才出来
    _feed(db, [_item_row(20, _item(20), call_id="call_b")])
    again = adapter.poll()
    assert "call_b" in {e.tool_use_id for e in again if e.event == EVENT_TOOL_USE}
    assert "call_a" not in {e.tool_use_id for e in again
                            if e.event == EVENT_TOOL_USE}


# ── 8. probe：结构性问题在构造时探一次 ──────────────────────────────────
#
# 2026-11-30 加的。原先 `read_new_history_events` 把 `sqlite3.Error` 整类吞掉
# 返回空表，"文件不是数据库"也表现成零事件——那正是本模块立身要防的失败模式。
# 实测五种坏法（垃圾字节、垃圾字节+WAL、表改名、截断的库、目录冒充库）
# 全部被吞，适配器的 except 一个都捕不到，投影坏着也永远不回退 jsonl。
#
# 所以分两层：`read_new_history_events` 保持宽容（运行期表被 drop 不炸调用方），
# **结构性问题在构造时探一次**，不合格就弃用投影改走 jsonl 并告警。
# "不往调用方抛" ≠ "假装健康"。

def test_a_healthy_db_probes_clean(tmp_path: Path) -> None:
    path = _db(tmp_path)
    assert probe(path) == ""


def test_a_file_that_is_not_a_database_probes_dirty(tmp_path: Path) -> None:
    """五种坏法之一：整份垃圾字节。原先这种会被吞成零事件。"""
    path = tmp_path / "thread_history_1.sqlite"
    path.write_bytes(b"this is not a sqlite database at all")
    why = probe(path)
    assert why, "不是数据库却探成健康的"
    assert "打不开" in why or "读不出" in why


def test_a_db_missing_a_table_probes_dirty(tmp_path: Path) -> None:
    """表被改名 → 这一版 codex 形状不对，该弃用改走 jsonl，不是静默零事件。"""
    path = tmp_path / "thread_history_1.sqlite"
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute("CREATE TABLE something_else (x INTEGER)")
    finally:
        connection.close()
    why = probe(path)
    assert "thread_items" in why, "缺表却没点名缺哪张"
    assert "形状" in why or "不一致" in why


def test_a_directory_probes_dirty(tmp_path: Path) -> None:
    """目录冒充库（用户把库移走的形状）。"""
    (tmp_path / "thread_history_1.sqlite").mkdir()
    assert probe(tmp_path / "thread_history_1.sqlite")


def test_a_missing_file_probes_dirty(tmp_path: Path) -> None:
    assert "不在" in probe(tmp_path / "nope.sqlite")


def test_probe_does_not_create_wal_or_shm(tmp_path: Path) -> None:
    """探针也开库——同样不许在用户目录里新建 `-wal` / `-shm`。"""
    path = _db(tmp_path)
    _feed(path, [_item_row(10, _item(10))])
    before = {p.name for p in tmp_path.iterdir()}
    probe(path)
    assert {p.name for p in tmp_path.iterdir()} == before


# ── 9. 一行坏 JSON 只跳过那一行 ─────────────────────────────────────────
#
# 2026-11-30 交叉审阅抓到的一条**真会坏**：库结构合法（probe 过）但一行
# `item_json` 是坏 JSON → `json_extract` 抛 `malformed JSON`
# （`OperationalError`）→ 老代码把整次读吞成 `([], cursor)` →
# 适配器不置 broken、不退 jsonl → **两个源一起零事件、无日志、无 note，
# 游标冻在 0 每轮重撞同一行**。
#
# 修法是 SQL 里加 `json_valid(item_json)`：坏行直接不进结果集。
# 这一节钉的就是那件事。

def test_one_malformed_item_json_does_not_kill_the_round(tmp_path: Path) -> None:
    """一条坏行 → 只跳过它，同一轮里别的事件照常出来。"""
    path = _db(tmp_path)
    _feed(path, [
        _item_row(10, _item(10), call_id="good_1"),
        # 这一行的 item_json 不是合法 JSON
        (SESSION, "turn-1", "bad_1", 20, 1795926640020,
         "{ 这不是 json", "commandExecution"),
        _item_row(30, _item(30), call_id="good_2"),
    ])
    events, items, _turns = read_new_history_events(path, 0)
    ids = {e.tool_use_id for e in events if e.event == EVENT_TOOL_USE}
    assert "good_1" in ids and "good_2" in ids, "一条坏行把整轮都带走了"
    assert "bad_1" not in ids, "坏行被读出来了"
    # 游标照样走过坏行——否则下一轮又撞它。游标是 rowid：
    # 三行进库，rowid 就是 1/2/3，与 rollout_ordinal（10/20/30）无关。
    assert items == 3, f"游标没走过坏行：{items}"


def test_a_structurally_broken_db_raises_not_silence(tmp_path: Path) -> None:
    """整份垃圾字节 → 抛，不吞成空表。

    2026-11-30 交叉审阅实测的坏法之一。**目录冒充库不在这里**——那种形状
    `path.is_file()` 就是 False，归构造时的 `probe` 管
    （见 `test_a_directory_probes_dirty`），不该在同一处要求两遍。
    """
    junk = tmp_path / "junk.sqlite"
    junk.write_bytes(b"this is not a sqlite database at all")
    with pytest.raises(HistoryReadError):
        read_new_history_events(junk, 0)


def test_a_broken_projection_stops_being_retried(tmp_path: Path) -> None:
    """结构坏过一次就弃用，不每轮重撞——那只会在日志里刷同一句。"""
    codex_home = tmp_path / ".codex"
    sessions = codex_home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    broken = codex_home / "thread_history_1.sqlite"
    broken.write_bytes(b"not a database")

    class _Log:
        def __init__(self) -> None:
            self.warnings: list[str] = []

        def warning(self, message: str, *args: object) -> None:
            self.warnings.append(str(message).format(*args) if args
                                 else str(message))

    log = _Log()
    adapter = CodexAdapter(sessions, logger=log)
    # 探针在构造时就该发现它坏
    assert adapter._history_broken is True  # noqa: SLF001
    assert any("历史投影不可用" in text for text in log.warnings)
    # 之后 poll 不再重撞（也不会再刷 warning）
    before = len(log.warnings)
    adapter.poll()
    adapter.poll()
    assert len(log.warnings) == before, "废掉的投影每轮还在刷 warning"


def test_history_intent_reader_takes_only_bounded_user_and_agent_text(
        tmp_path: Path) -> None:
    path = _db(tmp_path)
    long_text = "安" * 600
    _feed(path, [
        _item_row(10, {"text": long_text, "command": POISON},
                  item_type="userMessage"),
        _item_row(11, {"text": "先检查投影游标。", "output": POISON},
                  item_type="agentMessage"),
        _item_row(12, {"text": POISON}, item_type="reasoning"),
        _item_row(13, {"text": POISON, "command": POISON},
                  item_type="commandExecution"),
    ])
    rows, cursor = read_new_history_intents(path, 0)
    assert cursor == 2
    assert [row["item_type"] for row in rows] == ["userMessage", "agentMessage"]
    assert rows[0]["text"] == "安" * 119 + "…"
    assert rows[1]["text"] == "先检查投影游标。"
    assert POISON not in repr(rows)


def test_history_intent_cache_survives_message_only_poll(tmp_path: Path) -> None:
    codex_home = tmp_path / ".codex"
    sessions = codex_home / "sessions"
    sessions.mkdir(parents=True)
    db = _db(codex_home)
    adapter = CodexAdapter(sessions)
    _feed(db, [
        _item_row(10, {"text": "修复 Codex 标题"}, item_type="userMessage"),
        _item_row(11, {"text": "先核对投影中的安全字段。"}, item_type="agentMessage"),
    ])
    assert adapter.poll() == []
    _feed(db, [_item_row(20, _item(20), call_id="intent-history-call")])
    events = adapter.poll()
    use = next(event for event in events if event.event == EVENT_TOOL_USE)
    assert use.intent_user_task == "修复 Codex 标题"
    assert use.intent_agent_lead == "先核对投影中的安全字段。"
    assert "intent_user_task" not in use.model_dump()
    assert "修复 Codex 标题" not in repr(use)


def test_history_intent_cursor_does_not_jump_to_outcome_cursor(
        tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "thread_history_1.sqlite"
    db.write_bytes(b"fake")
    adapter = object.__new__(CodexAdapter)
    adapter._history_db = db
    adapter._logger = None
    state = {
        "history_broken": False,
        "history_note": "",
        "history_cursor": (0, 0),
        "history_intent_cursor": 0,
        "history_cursor_pending": False,
        "intents": {},
    }
    monkeypatch.setattr(
        codex_module, "read_new_history_events",
        lambda *_args: ([], 1000, 0),
    )
    monkeypatch.setattr(
        codex_module, "read_new_history_intents",
        lambda *_args: ([], 500),
    )
    assert adapter._poll_history(state) == []
    assert state["history_cursor"] == (1000, 0)
    assert state["history_intent_cursor"] == 500
