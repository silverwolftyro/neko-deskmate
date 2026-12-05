"""opencode 适配器：四角色契约 + **隐私白名单**。

## 为什么隐私测试是这批的重头

打开本机 ``~/.local/share/opencode/opencode.db`` 实测（2026-11-29，v2.0.18）：
这个库存着用户的 prompt（``session_message.data`` 里 user 行的 ``text``）、
代码（assistant 的 ``content[].text``）、工具输出（tool part 的
``state.content``，grep 的匹配行）、以及**明文凭据**（``credential.value`` /
``account.access_token``）。

所以 ``test_content_fields_never_leak`` 不是往几个字段里塞毒，而是
**把全部 20 张表的每一个文本列都塞一个独特的 POISON**（白名单列除外），
然后断言它一个字都不在输出里。这样"有人后来加了一句 ``SELECT *``"
或者"读了 session_v2.title"会当场红，而不是等真机泄露。

## 覆盖什么

1. 三角色（``action`` 今天 ≈0，原因见适配器 docstring）；
2. action ↔ outcome 靠 tool part 的 ``id`` 配对；
3. 隐私白名单（20 张表全投毒）；
4. 会话归属来自 ``session_message.session_id``，**不拿消息 id 顶替**；
5. rowid 水位 / 启动跳历史 / 空库不永久读不到；
6. 只读打开**不新建 ``-wal`` / ``-shm``**（硬约束，实测 ``mode=ro`` 会新建）；
7. 版本落差要有一句话，不许静默。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from plugin.plugins.agent_deskmate.adapters.opencode import (
    AGENT_OPENCODE,
    OpenCodeAdapter,
    OpenCodeReadError,
    _version_tuple,
    current_message_watermark,
    parse_message,
    read_new_message_rows,
    read_session_meta,
    tool_call_note,
)
from plugin.plugins.agent_deskmate.events import (
    EVENT_ERROR,
    EVENT_TOOL_RESULT,
    EVENT_TOOL_USE,
    EVENT_TURN_END,
)

#: 一个独特的、绝不该出现在输出里的字符串。
POISON = "POISON_SHOULD_NEVER_LEAK"

SESSION = "ses_poisontest000000000000001"
CWD = "D:\\work\\opencode-proj"
#: opencode 的时间戳是**毫秒**（实测 1795604334086 → 2026-11-24）。
TS_MS = 1795604334086
TS_ISO = "2026-11-25T10:58:54.086000+00:00"

#: 建库用的 DDL。列名照本机 v2.0.18 的 ``pragma table_info`` 抄，
#: 目的是让"读了一张不该读的表"在测试里当场现形。
_DDL = [
    """CREATE TABLE `session_v2` (
          `id` text PRIMARY KEY, `project_id` text NOT NULL,
          `workspace_id` text, `parent_id` text, `fork_session_id` text,
          `fork_boundary` text, `slug` text NOT NULL, `directory` text NOT NULL,
          `path` text, `title` text, `version` text NOT NULL,
          `share_url` text, `summary_additions` integer,
          `summary_deletions` integer, `summary_files` integer,
          `summary_diffs` text, `metadata` text, `cost` real DEFAULT 0 NOT NULL,
          `tokens_input` integer DEFAULT 0 NOT NULL,
          `tokens_output` integer DEFAULT 0 NOT NULL,
          `tokens_reasoning` integer DEFAULT 0 NOT NULL,
          `tokens_cache_read` integer DEFAULT 0 NOT NULL,
          `tokens_cache_write` integer DEFAULT 0 NOT NULL,
          `revert` text, `permission` text, `agent` text, `model` text,
          `time_created` integer NOT NULL, `time_updated` integer NOT NULL,
          `time_idle` integer, `time_viewed` integer, `idle_outcome` text,
          `time_compacting` integer, `time_archived` integer,
          `time_suspended` integer, `resume_attempts` integer DEFAULT 0 NOT NULL
        )""",
    """CREATE TABLE `session_message` (
          `id` text PRIMARY KEY, `session_id` text NOT NULL, `type` text NOT NULL,
          `seq` integer NOT NULL, `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL, `data` text NOT NULL
        )""",
    "CREATE TABLE `session_pending` (`id` text PRIMARY KEY, `session_id` text NOT NULL, `type` text NOT NULL, `data` text NOT NULL, `delivery` text, `admitted_seq` integer NOT NULL, `time_created` integer NOT NULL)",
    "CREATE TABLE `session_inbox` (`id` text PRIMARY KEY, `session_id` text NOT NULL, `type` text NOT NULL, `payload` text NOT NULL, `delivery` text NOT NULL, `enqueued_seq` integer NOT NULL, `time_created` integer NOT NULL)",
    "CREATE TABLE `event` (`id` text PRIMARY KEY, `aggregate_id` text NOT NULL, `seq` integer NOT NULL, `created` integer DEFAULT 0 NOT NULL, `type` text NOT NULL, `data` text NOT NULL)",
    "CREATE TABLE `event_sequence` (`aggregate_id` text PRIMARY KEY, `seq` integer NOT NULL, `owner_id` text)",
    "CREATE TABLE `permission` (`id` text PRIMARY KEY, `project_id` text NOT NULL, `action` text NOT NULL, `resource` text NOT NULL, `time_created` integer NOT NULL, `time_updated` integer NOT NULL)",
    "CREATE TABLE `project` (`id` text PRIMARY KEY, `worktree` text NOT NULL, `vcs` text, `name` text, `icon_url` text, `icon_url_override` text, `icon_color` text, `time_created` integer NOT NULL, `time_updated` integer NOT NULL, `time_initialized` integer, `time_active` integer DEFAULT 0 NOT NULL, `sandboxes` text NOT NULL, `commands` text)",
    "CREATE TABLE `project_directory` (`project_id` text NOT NULL, `directory` text NOT NULL, `type` text, `strategy` text, `time_created` integer NOT NULL, CONSTRAINT `project_directory_pk` PRIMARY KEY(`project_id`, `directory`))",
    "CREATE TABLE `worktree` (`project_id` text NOT NULL, `directory` text NOT NULL, `strategy` text, `time_created` integer NOT NULL, CONSTRAINT `worktree_pk` PRIMARY KEY(`project_id`, `directory`))",
    "CREATE TABLE `kv` (`key` text PRIMARY KEY, `value` text NOT NULL, `time_created` integer NOT NULL, `time_updated` integer NOT NULL)",
    "CREATE TABLE `credential` (`id` text PRIMARY KEY, `integration_id` text, `label` text NOT NULL, `value` text NOT NULL, `connector_id` text, `method_id` text, `active` integer, `time_created` integer NOT NULL, `time_updated` integer NOT NULL)",
    "CREATE TABLE `account` (`id` text PRIMARY KEY, `email` text NOT NULL, `url` text NOT NULL, `access_token` text NOT NULL, `refresh_token` text NOT NULL, `token_expiry` integer, `time_created` integer NOT NULL, `time_updated` integer NOT NULL)",
    "CREATE TABLE `account_state` (`id` integer PRIMARY KEY, `active_account_id` text, `active_org_id` text)",
    "CREATE TABLE `control_account` (`email` text NOT NULL, `url` text NOT NULL, `access_token` text NOT NULL, `refresh_token` text NOT NULL, `token_expiry` integer, `active` integer NOT NULL, `time_created` integer NOT NULL, `time_updated` integer NOT NULL, CONSTRAINT `control_account_pk` PRIMARY KEY(`email`, `url`))",
    "CREATE TABLE `instruction_blob` (`hash` text PRIMARY KEY, `value` text)",
    "CREATE TABLE `instruction_entry` (`session_id` text NOT NULL, `key` text NOT NULL, `value` text, `removed` integer DEFAULT false NOT NULL, `time_created` integer NOT NULL, `time_updated` integer NOT NULL, CONSTRAINT `instruction_entry_pk` PRIMARY KEY(`session_id`, `key`))",
    "CREATE TABLE `instruction_state` (`session_id` text PRIMARY KEY, `epoch_start` integer NOT NULL, `through_seq` integer NOT NULL, `initial_values` text NOT NULL, `current_values` text NOT NULL)",
    'CREATE TABLE "migration" (id TEXT PRIMARY KEY, time_completed INTEGER NOT NULL)',
    "CREATE TABLE `workspace` (`id` text PRIMARY KEY, `provider` text NOT NULL, `binding` text, `created_at` integer NOT NULL, `last_used_at` integer NOT NULL)",
]

#: 白名单列：这些列的值**允许**出现在输出里，所以不投毒。
#: 与 ``adapters/opencode.py`` 的 ``_SESSION_COLUMNS`` 和
#: ``read_new_message_rows`` 的显式列名一一对应——两边改一处就要改这里。
_SAFE_COLUMNS = {
    ("session_message", "session_id"), ("session_message", "type"),
    ("session_message", "seq"), ("session_message", "time_created"),
    ("session_message", "data"),
}

#: ``session_v2`` 的内容列。这张表**要读**（directory / cost / tokens），
#: 所以不能整表跳过投毒——把毒下在这些列上，"有人改成了 SELECT *"
#: 或者"顺手读了 title"才会当场现形。
_SESSION_V2_CONTENT_COLUMNS = ("title", "slug", "path", "summary_diffs",
                               "metadata", "revert", "permission",
                               "share_url")

#: 这两张表由测试显式喂数据，不走通用投毒（它们的白名单列有真实取值）。
_EXPLICIT_TABLES = frozenset({"session_v2", "session_message"})


def _poison_every_text_column(connection: sqlite3.Connection) -> None:
    """给每一张表的每一个**非白名单**文本列塞一个 POISON。

    走 ``pragma table_info`` 而不是手写一长串 INSERT：上游加列时
    新列会自动被投毒，漏不掉。
    """
    tables = [name for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%'")]
    for table in tables:
        if table in _EXPLICIT_TABLES:
            continue
        columns = connection.execute(
            f"PRAGMA table_info({table})").fetchall()
        names: list[str] = []
        values: list[Any] = []
        for column in columns:
            name, declared = column[1], (column[2] or "").upper()
            if (table, name) in _SAFE_COLUMNS:
                continue
            if "INT" in declared:
                values.append(0)
            elif "REAL" in declared or "FLOA" in declared or "DOUB" in declared:
                values.append(0.0)
            else:
                # 文本列，以及没声明类型的列（SQLite 里什么都能存，
                # 按最坏的算，一并投毒）。
                values.append(f"{POISON}::{table}.{name}")
            names.append(name)
        if not names:
            continue
        connection.execute(
            f"INSERT INTO {table} ({', '.join(names)}) "
            f"VALUES ({', '.join('?' * len(values))})", values)


def _make_db(tmp_path: Path, *, version: str = "2.0.18",
             cost: float = 0.1234, keep_open: bool = False,
             poison: bool = False, wal: bool = True,
             ) -> tuple[Path, sqlite3.Connection | None]:
    """建一个和本机同构的 opencode.db。返回 (路径, 还开着的连接或 None)。

    ``keep_open=True`` 让 writer 连接不关——这样 ``-wal`` 里有未
    checkpoint 的数据，适配器会走 ``mode=ro`` 那条路。
    """
    db = tmp_path / "opencode.db"
    connection = sqlite3.connect(db)
    if wal:
        connection.execute("PRAGMA journal_mode=WAL")
    for ddl in _DDL:
        connection.execute(ddl)
    columns = ["id", "project_id", "slug", "version", "directory", "agent",
               "model", "cost", "tokens_input", "tokens_output",
               "tokens_reasoning", "time_created", "time_updated"]
    values: list[Any] = [
        SESSION, "prj_test", "slug-test", version, CWD, "build",
        json.dumps({"id": "deepseek-chat", "providerID": "deepseek"}),
        cost, 14940, 8, 1828, TS_MS, TS_MS + 12000,
    ]
    if poison:
        columns.extend(_SESSION_V2_CONTENT_COLUMNS)
        values.extend(f"{POISON}::session_v2.{name}"
                      for name in _SESSION_V2_CONTENT_COLUMNS)
    connection.execute(
        f"INSERT INTO session_v2 ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' * len(values))})", values)
    connection.commit()
    if poison:
        _poison_every_text_column(connection)
        connection.commit()
    if keep_open:
        return db, connection
    connection.close()
    return db, None


def _broken_db(tmp_path: Path, *, name: str = "broken.db") -> Path:
    """一个能连上但**没有那些表**的库——最接近"表被改名"的真实故障。"""
    db = tmp_path / name
    connection = sqlite3.connect(db)
    try:
        connection.execute("CREATE TABLE something_else (x INTEGER)")
        connection.commit()
    finally:
        connection.close()
    return db


def _add_messages(db: Path, rows: list[tuple[str, dict[str, Any]]],
                  *, start_seq: int = 1) -> None:
    """往 ``session_message`` 追加几行。每行一次连接——测试里无所谓。"""
    connection = sqlite3.connect(db)
    try:
        for index, (mtype, data) in enumerate(rows):
            connection.execute(
                "INSERT INTO session_message (id, session_id, type, seq, "
                "time_created, time_updated, data) VALUES (?,?,?,?,?,?,?)",
                (f"msg_{start_seq + index}_{mtype}", SESSION, mtype,
                 start_seq + index, TS_MS + index * 1000,
                 TS_MS + index * 1000, json.dumps(data)))
        connection.commit()
        # CI 的 WAL checkpoint 可能晚于连接关闭；显式截断，避免只读到最后一轮。
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()


def _user(**extra: Any) -> dict[str, Any]:
    return {"text": POISON, "files": [{"path": POISON}], "time": {}, **extra}


def _idle(outcome: str = "succeeded", **extra: Any) -> dict[str, Any]:
    return {"outcome": outcome, "time": {}, **extra}


def _tool_part(call_id: str = "call_1", name: str = "grep",
               status: str = "completed", **extra: Any) -> dict[str, Any]:
    return {"type": "tool", "id": call_id, "name": name,
            "state": {"status": status,
                      "input": {"pattern": POISON, "limit": POISON},
                      "content": [{"type": "text", "text": POISON}],
                      "metadata": {"matches": POISON, "truncated": POISON}},
            "time": {"created": TS_MS, "completed": TS_MS + 3000},
            **extra}


def _assistant(content: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"content": content, "time": {}, "agent": "build",
            "model": {"id": "deepseek-chat", "providerID": "deepseek"},
            "finish": "stop", "rawFinish": "stop",
            "cost": 0.1234,
            "tokens": {"input": 14940, "output": 8, "reasoning": 1828,
                       "cache": {"read": 0, "write": 0}},
            **extra}


def _feed(tmp_path: Path, rows: list[tuple[str, dict[str, Any]]],
          **kwargs: Any) -> OpenCodeAdapter:
    """建库 → **先建适配器**（水位取"现在"）→ 再追加消息。

    顺序要紧：适配器建在消息之后，水位就从那些消息的末尾起跑，
    poll 出来是空的——那是"启动跳历史"那条路，不是这批要测的。
    """
    # 普通轮询用例不用 WAL；只有 live-WAL 专项才需要它。
    # CI 的 WAL checkpoint 时序不应影响三角色断言。
    db, _ = _make_db(tmp_path, wal=False, **kwargs)
    adapter = OpenCodeAdapter(db)
    _add_messages(db, rows)
    return adapter


def _drain(rows: list[tuple[str, dict[str, Any]]]) -> list:
    """纯函数那一侧：不建库，直接喂 ``parse_message``。"""
    events: list[Any] = []
    for index, (mtype, data) in enumerate(rows):
        events.extend(parse_message(SESSION, mtype, TS_ISO, data))
    return events


def _blob(event: Any) -> str:
    return " ".join(str(getattr(event, field, "") or "")
                    for field in type(event).model_fields)


# ── 1. 三角色 ───────────────────────────────────────────────────────────

def test_all_three_roles_come_out(tmp_path: Path) -> None:
    """tool part 那条路是通的（升级到 ≥ v2.4.0 就有数据），
    边界与成败今天就有。"""
    adapter = _feed(tmp_path, [
        ("user", _user()),
        ("assistant", _assistant([_tool_part("call_1")])),
        ("idle", _idle("succeeded")),
    ])
    kinds = {event.event for event in adapter.poll()}
    assert EVENT_TOOL_USE in kinds
    assert EVENT_TOOL_RESULT in kinds
    assert EVENT_TURN_END in kinds
    assert all(event.agent == AGENT_OPENCODE for event in adapter.poll())


def test_action_and_outcome_pair_on_the_part_id(tmp_path: Path) -> None:
    events = _drain([("assistant", _assistant([_tool_part("call_7")]))])
    use = next(e for e in events if e.event == EVENT_TOOL_USE)
    res = next(e for e in events if e.event == EVENT_TOOL_RESULT)
    assert use.tool_use_id == res.tool_use_id == "call_7"
    assert use.tool == "grep"


def test_a_failed_idle_raises_both_a_boundary_and_an_error(tmp_path: Path) -> None:
    """一条 idle 行出两个事件：boundary 喂停滞/兜圈子，error 喂失败链。
    合成一条会丢掉另一半（网关适配器是合成一条的，那是它的取舍）。"""
    events = _drain([("idle", _idle("failed"))])
    kinds = [event.event for event in events]
    assert kinds == [EVENT_TURN_END, EVENT_ERROR]
    assert events[1].is_error is True


def test_a_succeeded_idle_is_only_a_boundary(tmp_path: Path) -> None:
    events = _drain([("idle", _idle("succeeded"))])
    assert [event.event for event in events] == [EVENT_TURN_END]
    assert events[0].is_error is None


def test_an_unknown_outcome_is_not_guessed(tmp_path: Path) -> None:
    """判不出成败必须不出 error 事件——猜会压掉真失败或造假警报。"""
    events = _drain([("idle", _idle("aborted"))])
    assert [event.event for event in events] == [EVENT_TURN_END]
    assert "中止" in events[0].summary


def test_a_failed_tool_part_is_an_error_outcome(tmp_path: Path) -> None:
    events = _drain([("assistant", _assistant([_tool_part(status="error")]))])
    res = next(e for e in events if e.event == EVENT_TOOL_RESULT)
    assert res.is_error is True


def test_an_unknown_tool_status_stays_unknown(tmp_path: Path) -> None:
    events = _drain([("assistant", _assistant([_tool_part(status="running")]))])
    res = next(e for e in events if e.event == EVENT_TOOL_RESULT)
    assert res.is_error is None


def test_the_executed_flag_does_not_decide_success(tmp_path: Path) -> None:
    """实测唯一那条 tool part 是 ``status="completed"`` 而 ``executed=false``。
    两者矛盾，所以只认 status——拿 executed 判会把一次成功的调用报成失败。"""
    events = _drain([("assistant",
                      _assistant([_tool_part(status="completed",
                                             executed=False)]))])
    res = next(e for e in events if e.event == EVENT_TOOL_RESULT)
    assert res.is_error is False


def test_a_tool_part_without_an_id_is_skipped(tmp_path: Path) -> None:
    """没有 id 就无法和 outcome 配对，而配对是 outcome 的全部意义。
    硬编一个 id 等于制造一对假配对。"""
    part = _tool_part()
    part.pop("id")
    events = _drain([("assistant", _assistant([part]))])
    assert events == []


# ── 2. 隐私白名单（这批的重头） ─────────────────────────────────────────

def test_content_fields_never_leak(tmp_path: Path) -> None:
    """**20 张表全建出来、内容列全投毒**，输出里一个字符都不许有。

    18 张表由 ``_poison_every_text_column`` 逐列投（走 ``pragma
    table_info``，上游加列自动被毒到）；``session_v2`` 与 ``session_message``
    由测试显式喂——它们的白名单列有真实取值，内容列同样投毒。
    """
    adapter = _feed(tmp_path, [
        ("user", _user()),
        ("assistant", _assistant([
            {"type": "text", "text": POISON, "state": POISON, "time": {}},
            {"type": "reasoning", "text": POISON,
             "state": {"reasoningField": POISON}, "time": {}},
            _tool_part("call_1"),
        ])),
        ("idle", _idle("succeeded", error={"message": POISON})),
        ("something_new", {"whatever": POISON, "text": POISON}),
    ], poison=True)
    events = adapter.poll()
    assert events, "一条事件都没产出，测试没意义"
    for event in events:
        assert POISON not in _blob(event), f"{event.event} 漏了内容字段"
    # 会话表那几列是白名单，但**其余的**（title / summary_diffs /
    # metadata / path / slug / revert…）必须一个字都没进来
    assert all(event.working_directory in (None, CWD) for event in events)


def test_the_prompt_text_is_not_carried(tmp_path: Path) -> None:
    events = _drain([("user", _user())])
    assert events[0].event == EVENT_TURN_END
    assert POISON not in events[0].summary


def test_the_tool_part_input_and_output_are_not_carried(tmp_path: Path) -> None:
    """``state.input``（grep 的 pattern）与 ``state.content``（匹配行）
    都在白名单外——summary 只说"哪个工具"。"""
    events = _drain([("assistant", _assistant([_tool_part("call_1")]))])
    use = next(e for e in events if e.event == EVENT_TOOL_USE)
    assert "grep" in use.summary
    assert POISON not in use.summary
    # command 不填：那要读 state.input，而它是任意工具的入参，不只是 shell
    assert use.command is None


def test_the_credential_table_is_never_touched(tmp_path: Path) -> None:
    """本机实测 ``credential.value`` / ``account.access_token`` 是明文。
    这条由上面的全表投毒兜着，这里再点一次名。"""
    db, _ = _make_db(tmp_path, poison=True)
    adapter = OpenCodeAdapter(db)
    assert adapter.poll() == []


# ── 3. 会话归属 ────────────────────────────────────────────────────────

def test_the_message_id_is_not_the_session_id(tmp_path: Path) -> None:
    """``session_message.id`` 是**消息** id，``session_id`` 才是会话。
    拿消息 id 当会话 id，(agent, session) 桶会把一个会话劈成 N 个——
    轮次计数、失败链、「兜圈子」全部作废（codex 那边 turn_id 的同一个坑）。"""
    events = _feed(tmp_path, [("user", _user()), ("idle", _idle()),
                              ("user", _user()), ("idle", _idle())]).poll()
    assert events
    assert {event.session for event in events} == {SESSION}
    assert not any(event.session.startswith("msg_") for event in events), \
        "消息 id 被当成了会话 id"


def test_cwd_comes_from_session_v2(tmp_path: Path) -> None:
    events = _feed(tmp_path, [("user", _user())]).poll()
    assert events
    assert all(event.working_directory == CWD for event in events)


def test_a_session_without_a_row_gets_no_cwd(tmp_path: Path) -> None:
    """补不上就原样——不猜。少这一条线索会降级成 scope_unknown，
    由播报明说，而不是每次都对的红字。"""
    events = parse_message("ses_ghost", "user", TS_ISO, _user())
    assert events[0].working_directory is None


def test_usage_bits_come_from_the_session_row(tmp_path: Path) -> None:
    events = _feed(tmp_path, [("idle", _idle())], cost=0.5).poll()
    assert "token 16.8k" in events[0].summary
    assert "$0.5000" in events[0].summary
    assert "deepseek-chat" in events[0].summary


# ── 4. rowid 水位 / 启动跳历史 / 空库 ──────────────────────────────────

def test_only_new_rows_are_read(tmp_path: Path) -> None:
    adapter = _feed(tmp_path, [("user", _user())])
    assert len(adapter.poll()) == 1

    _add_messages(adapter.db_path, [("idle", _idle())], start_seq=2)
    assert len(adapter.poll()) == 1
    assert len(adapter.poll()) == 0


def test_rows_that_existed_at_startup_are_not_replayed(tmp_path: Path) -> None:
    """不把几个月历史倒进来播——构造时取当前 MAX(rowid)。"""
    db, _ = _make_db(tmp_path)
    _add_messages(db, [("user", _user()), ("idle", _idle())])
    adapter = OpenCodeAdapter(db)
    assert adapter.poll() == []

    _add_messages(db, [("user", _user())], start_seq=3)
    assert len(adapter.poll()) == 1


def test_an_empty_db_is_not_permanently_stuck(tmp_path: Path) -> None:
    """空库水位是 0；后来落进来的行 rowid 从 1 起，天然大于 0。
    所以这里**没有** CC/Codex 那个"offset==0 被当成没跳过"的坑。"""
    db, _ = _make_db(tmp_path)
    adapter = OpenCodeAdapter(db)
    assert adapter.poll() == []
    assert adapter.poll() == []          # 关键的第二轮

    _add_messages(db, [("user", _user())])
    assert len(adapter.poll()) == 1


def test_a_broken_data_row_does_not_kill_the_batch(tmp_path: Path) -> None:
    """一行坏 JSON 只跳过那一行——否则整个文件后面的都读不到。"""
    db, _ = _make_db(tmp_path)
    adapter = OpenCodeAdapter(db)
    connection = sqlite3.connect(db)
    connection.execute(
        "INSERT INTO session_message (id, session_id, type, seq, "
        "time_created, time_updated, data) VALUES "
        "('m1', ?, 'user', 1, ?, ?, '{ 这不是 json')",
        (SESSION, TS_MS, TS_MS))
    connection.execute(
        "INSERT INTO session_message (id, session_id, type, seq, "
        "time_created, time_updated, data) VALUES "
        "('m2', ?, 'idle', 2, ?, ?, ?)",
        (SESSION, TS_MS + 1000, TS_MS + 1000, json.dumps(_idle())))
    connection.commit()
    connection.close()
    events = adapter.poll()
    assert [event.event for event in events] == [EVENT_TURN_END]


def test_a_missing_db_yields_nothing(tmp_path: Path) -> None:
    assert read_new_message_rows(tmp_path / "nope.db") == ([], 0)
    adapter = OpenCodeAdapter(tmp_path / "nope.db")
    assert adapter.poll() == []
    assert adapter.available() is False


def test_a_db_without_the_table_fails_at_construction(tmp_path: Path) -> None:
    """最接近"表被改名"的真实故障。构造就要抛，让调用方记 init_failed，
    而不是建一个每轮 poll 出空的壳。"""
    db = _broken_db(tmp_path)
    try:
        OpenCodeAdapter(db)
    except OpenCodeReadError:
        pass
    else:
        raise AssertionError("表缺失时构造应该抛 OpenCodeReadError")


def test_a_broken_db_this_round_degrades_to_empty(tmp_path: Path) -> None:
    """这一轮读失败只降级这一个源，不把别源已经读到的事件带走。"""
    db, _ = _make_db(tmp_path)
    adapter = OpenCodeAdapter(db)
    assert adapter.watermark == 0
    adapter.db_path = _broken_db(tmp_path)
    try:
        adapter.poll()
    except OpenCodeReadError:
        pass
    else:
        raise AssertionError("库不见了这个 poll 应该抛 OpenCodeReadError")


def test_a_missing_session_table_only_loses_the_cwd(tmp_path: Path) -> None:
    """会话表没了只丢「目录 + 用量」这条线索，不丢事件——
    少一条线索降级成 scope_unknown，少一批事件是真的一条都没播。"""

    class ListLogger:
        def __init__(self) -> None:
            self.warnings: list[str] = []

        def warning(self, message: str, *args: object) -> None:
            self.warnings.append(str(message).format(*args) if args
                                 else str(message))

    logger = ListLogger()
    db, _ = _make_db(tmp_path)
    adapter = OpenCodeAdapter(db, logger=logger)
    connection = sqlite3.connect(db)
    connection.execute("DROP TABLE session_v2")
    connection.commit()
    connection.close()
    _add_messages(db, [("user", _user())])

    events = adapter.poll()
    assert [event.event for event in events] == [EVENT_TURN_END]
    assert events[0].working_directory is None
    assert any("会话表读取失败" in text for text in logger.warnings)


# ── 5. 只读打开：不新建 -wal / -shm ────────────────────────────────────

def test_read_only_open_creates_no_wal_or_shm(tmp_path: Path) -> None:
    """硬约束：「绝不 -wal/-shm 动手」。

    实测（2026-11-29，临时 WAL 库复现）：``mode=ro`` 在**没有 -wal** 的库上
    会**新建** ``-wal`` 与 ``-shm``。所以没有 -wal 时走 ``immutable=1``。
    这里建的是 WAL 库、干净关闭（-wal/-shm 被删），正好命中那条路。
    """
    db, writer = _make_db(tmp_path)
    assert writer is None
    assert not (tmp_path / "opencode.db-wal").exists()
    before = db.read_bytes()
    adapter = OpenCodeAdapter(db)
    adapter.poll()
    assert not (tmp_path / "opencode.db-wal").exists(), "新建了 -wal"
    assert not (tmp_path / "opencode.db-shm").exists(), "新建了 -shm"
    assert db.read_bytes() == before, "主库被改了"


def test_a_live_wal_is_read_in_readonly_mode(tmp_path: Path) -> None:
    """writer 还开着（-wal 里有未 checkpoint 的数据）时走 ``mode=ro``，
    读得到那些行，也不新建/不改 -wal 与 -shm。"""
    db, writer = _make_db(tmp_path, keep_open=True)
    assert writer is not None
    wal = tmp_path / "opencode.db-wal"
    shm = tmp_path / "opencode.db-shm"
    assert wal.is_file() and wal.stat().st_size > 0
    # 适配器要先建（水位取的是"现在"，之后写进去的才算新行）
    adapter = OpenCodeAdapter(db)
    writer.execute(
        "INSERT INTO session_message (id, session_id, type, seq, "
        "time_created, time_updated, data) VALUES "
        "('m1', ?, 'user', 1, ?, ?, ?)",
        (SESSION, TS_MS, TS_MS, json.dumps(_user())))
    writer.commit()
    # 快照要在**写完之后、读之前**取：-wal 变是 writer 的事，
    # 这里要证的是"只读的那一次没动它"。
    before_wal = wal.read_bytes()
    before_db = db.read_bytes()
    before_shm_size = shm.stat().st_size

    events = adapter.poll()
    assert [event.event for event in events] == [EVENT_TURN_END]
    assert wal.read_bytes() == before_wal, "-wal 被改了"
    assert db.read_bytes() == before_db, "主库被改了"
    # -shm 里是 WAL 的读者标记，**任何** WAL 读者都要写它一格
    # （网关适配器也一样）——那不是数据。能证的是：没被删、没变大。
    assert shm.is_file(), "-shm 被删了"
    assert shm.stat().st_size == before_shm_size, "-shm 变大了"
    writer.close()


def test_the_watermark_never_goes_backwards(tmp_path: Path) -> None:
    """会话被删导致 MAX(rowid) 下降时，水位不许倒退——
    倒退就会把已经播过的行再读一遍。"""
    adapter = _feed(tmp_path, [("user", _user())])
    adapter.poll()
    assert adapter.watermark == 1
    connection = sqlite3.connect(adapter.db_path)
    connection.execute("DELETE FROM session_message")
    connection.commit()
    connection.close()
    rows, watermark = read_new_message_rows(adapter.db_path, adapter.watermark)
    assert rows == []
    assert watermark == 1


# ── 6. 版本落差：不许静默 ──────────────────────────────────────────────

def test_the_note_names_the_version_gap(tmp_path: Path) -> None:
    """v2.0.18 不落工具调用 → action 这条路 ≈0。必须有一句话说明为什么，
    不然用户只觉得"opencode 的会话有开始有结束，但从来不知道它动了什么"。"""
    db, _ = _make_db(tmp_path, version="2.0.18")
    adapter = OpenCodeAdapter(db)
    note = adapter.unreadable_note()
    assert "2.0.18" in note
    assert "2.4.0" in note


def test_no_note_when_the_version_is_new_enough(tmp_path: Path) -> None:
    db, _ = _make_db(tmp_path, version="2.4.2")
    assert OpenCodeAdapter(db).unreadable_note() == ""


def test_no_note_when_the_version_is_unknown(tmp_path: Path) -> None:
    """判不出版本就不说话——不知道就不能乱说。"""
    assert tool_call_note(None) == ""


def test_the_note_clears_itself_after_an_upgrade(tmp_path: Path) -> None:
    """用户升级 opencode 之后这句提示要自己消失，不然它会继续说
    "看不到动作"，而那时已经能看到了。"""
    db, _ = _make_db(tmp_path, version="2.0.18")
    adapter = OpenCodeAdapter(db)
    assert adapter.unreadable_note()
    connection = sqlite3.connect(db)
    connection.execute("UPDATE session_v2 SET version = '2.4.0'")
    connection.commit()
    connection.close()
    adapter.poll()
    assert adapter.unreadable_note() == ""


def test_the_note_is_not_repeated_every_poll(tmp_path: Path) -> None:
    """同一句每 3 秒刷一遍会把删除记录冲出日志（B4 限频同一个理由）。"""

    class ListLogger:
        def __init__(self) -> None:
            self.warnings: list[str] = []

        def warning(self, message: str, *args: object) -> None:
            self.warnings.append(str(message).format(*args) if args
                                 else str(message))

    logger = ListLogger()
    db, _ = _make_db(tmp_path, version="2.0.18")
    adapter = OpenCodeAdapter(db, logger=logger)
    for _ in range(5):
        adapter.poll()
    assert len(logger.warnings) == 1, f"限频没生效，刷了 {len(logger.warnings)} 条"


def test_the_version_tuple_takes_the_numeric_prefix() -> None:
    assert _version_tuple("2.0.18") == (2, 0, 18)
    assert _version_tuple("2.0.18-beta.1") == (2, 0, 18)
    assert _version_tuple("2.4.0") == (2, 4, 0)
    assert _version_tuple("") is None
    assert _version_tuple("dev") is None
    # 数字比大小，不是字典序——否则 2.10.0 会输给 2.4.0
    assert (2, 10, 0) >= (2, 4, 0)


# ── 7. 会话元数据的读取形状 ────────────────────────────────────────────

def test_read_session_meta_ignores_everything_else(tmp_path: Path) -> None:
    """只取白名单列。上游给 session_v2 加内容列时，这里不该顺手带进来。"""
    db, _ = _make_db(tmp_path, poison=True)
    meta = read_session_meta(db, [SESSION])
    assert set(meta) == {SESSION}
    assert set(meta[SESSION]) == {
        "id", "directory", "agent", "model", "cost",
        "tokens_input", "tokens_output", "tokens_reasoning"}
    for value in meta[SESSION].values():
        assert POISON not in str(value)


def test_the_watermark_starts_at_the_end(tmp_path: Path) -> None:
    db, _ = _make_db(tmp_path)
    _add_messages(db, [("user", _user()), ("idle", _idle())])
    assert current_message_watermark(db) == 2
