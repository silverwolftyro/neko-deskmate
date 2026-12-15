"""Codex 的 SQLite 历史投影：比 rollout tail 更稳的那个数据源。

## 为什么有这一个模块

`adapters/codex.py` tail 的是 `~/.codex/sessions/**/rollout-*.jsonl`。那条路有两个
已知问题，2026-11-29 联网侦查（`06-随手笔记/Codex迁移后读取方案-2026-11-29.md`）
连同第三个一起查清：

1. **迁移之后读不到**：`codex migrate-rollouts --apply` 之后 rollout 变成
   `.jsonl.zst` 压缩分片。CPython 到 3.13 没有 zstd，宿主是 3.11，
   而本插件零依赖——所以那条路会**静默**变成零事件。
2. **会话一多就漏**：`iter_rollout_files` 是 `rglob` + 按 mtime 取前
   `MAX_FILES=20`。本机实测 71 个 jsonl 里前 20 有 18 个是子代理文件，
   主转录可能被挤出读取窗口。
3. **offset 要自己猜**：jsonl 是 append-only，靠字节 offset 推进；
   空文件跳完 offset 仍是 0，得另立 `_initialized` 记账（L② 那个坑）。

而投影 `~/.codex/thread_history_1.sqlite` **不是迁移的产物，是平时就在写的**：
上游 `thread-store/src/local/live_writer.rs:302`（每条 durable rollout 之后）
与 `:340`（shutdown）都调 `materialize_to_sqlite`。
本机 0.162.1 实测：64 个 legacy jsonl 里 **63 个已在投影中**，最新 item 时间戳
与磁盘同步——是活投影，不是残留。

而且它自带游标：`thread_history_projection_state.next_rollout_ordinal`。
**不用猜 offset，也不用数文件。**

## 隐私红线：原样搬过来，不因为换了数据源就豁免

投影里 `thread_items.item_json` 是**整条 item 的 JSON 原文**，含
`text` / `content` / `summary` / `changes[].diff` / `command` /
`aggregatedOutput` / reasoning。`thread_turns.error_json` 可能带堆栈与路径。

所以本模块**只取这些**：

| 角色 | 表 | 列 |
| --- | --- | --- |
| action | `thread_items` | `rowid` / `thread_id` / `turn_id` / `item_id` / `rollout_ordinal` / `created_at_ms` / `item_type` |
| outcome | `thread_items` | 同上 + `json_extract(item_json,'$.status')` / `'$.exitCode')` / `'$.durationMs')` / `'$.cwd')` |
| boundary | `thread_turns` | `rowid` / `thread_id` / `turn_id` / `rollout_ordinal` / `status` / `started_at` / `completed_at` / `duration_ms` |
| 游标 | `thread_history_projection_state` | `next_rollout_ordinal` |

> **这张表与两条 SELECT 逐列对齐，由测试盯着**：
> `tests/test_codex_history.py` 的 `_SAFE_COLUMNS` 是同一份清单，
> 漏同步就红。2026-11-30 交叉审阅发现原表漏了实际 SELECT 的
> `turn_id`（action）与 `rollout_ordinal`（boundary）——都是元数据不是内容，
> 但文档与代码不一致，后人容易照文档改，所以补上并加了这道闸。

`item_json` 原文**整列不取**——只用 `json_extract` 从里面抠四个元数据键。
`thread_realtime_items` 整表不碰。

## 游标是 `rowid`，不是 `rollout_ordinal`（2026-11-30 真机抓到，两个 bug）

第一版游标用 `rollout_ordinal` + **单个全局整数**，真机一跑就炸出两个 bug：

1. **冷启动整段重放**。适配器把游标初始化成 0，于是每次插件启动都把投影里
   全部历史当新事件读进来。本机 63 个历史会话在一轮 poll 里全部重播，
   用户看到几十条「出事了」「在兜圈子」的**假警报**。jsonl 那条路早就做了
   「启动时已存在的文件从末尾开始」（`codex.py` 的 `_seen_at_startup`），
   只有投影漏了——所以 `current_cursor()` 现在在构造时把游标推到末尾。
2. **`rollout_ordinal` 不是全局单调，是按 thread 各自数的**。本机实测：
   63 个 thread，每个的区间都是 `min=9 max=92` 这种，48 个 thread 的整体
   区间压在全局 max 的一半以下。而 `WHERE rollout_ordinal > ?` 收的是单个
   整数——一旦任何会话累计超过约 90 条，**新开会话从序号 9、10、11 开始写，
   会被永久过滤掉**。症状是"跑一阵之后 Codex 观测静默失效"，
   比第一个 bug 更难发现，因为没有任何报错。

`created_at_ms` 也试过，**不行**：它与 `rowid` 不同序（本机前 500 行里 17 次
逆序，多个 thread 并发写会交错），当游标会漏。

所以游标用 `rowid`：两张表各自一个（`thread_items` 与 `thread_turns` 的
rowid 是**两套独立序列**，合成一个整数会让其中一张表永远读不到），
本机实测无空洞（items 546/546、turns 67/67）。

**这条游标依赖"投影是纯追加写"**。本机实测支持：546 行的
`updated_at_ordinal` **全部等于** `rollout_ordinal`（0 行例外）、
无重复 `(thread_id, turn_id, item_id)`、`item_json.status` 只有
`completed` / `failed` 两种值。上游若改成原地 UPDATE（表里那个
`updated_at_ordinal` 列与它的索引就是为这个留的），rowid 游标会漏掉
状态变化——**失败方向是漏播一次「跑完了/失败」，不是误放行**，
那是可以接受的那一侧。真出这种事会伴随 `stale_note` 一起显形。

**`$.cwd` 是特意放进白名单的**（侦查笔记把它列在"不取"里，这里改主意，理由：
`session_meta.cwd` 在 jsonl 那条路本来就是白名单字段，而 cwd 是"这条命令在哪个
目录跑的"，是元数据不是内容；不取它，Codex 的事件就全都没有 `working_directory`，
「在目录 X」与 mine.roots 归因两项功能对 Codex 全部失效——那是功能退化，不是谨慎）。
**除此之外一个内容键都不多取。**

## 已知未决风险（实现时必须自检）

上游 main 的 `live_writer.rs:302` 把 `materialize_to_sqlite` 那次调用 gate 在
`history_mode == Paginated`，而本机 0.162.1 实测**没有**这个 gate（投影在实时更新）。
0.162.1 的源码不在手上，所以**只有实测证据、没有源码证据**——这是本模块唯一的
版本风险。因此 `stale_note()` 会在"投影明显落后于磁盘上的 rollout"时说实话，
调用方把它显示出来，而不是让用户以为 Codex 观测还活着。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from ..agent_intent import clean_intent_text
from ..events import (
    AGENT_CODEX,
    EVENT_ERROR,
    EVENT_TOOL_RESULT,
    EVENT_TOOL_USE,
    EVENT_TURN_END,
    UnifiedEvent,
)
from ._sqlite import connect_readonly, sqlite_uri

#: 投影文件名。上游 `state/src/sqlite.rs:55` 写的固定名；
#: 数字后缀是给多账户/多 profile 分的，所以用 glob 兜。
DEFAULT_HISTORY_DB = "~/.codex/thread_history_1.sqlite"
_HISTORY_GLOB = "thread_history_*.sqlite"

#: 一次 poll 最多读多少行。与另两个源同量级——这是"看一眼现在什么情况"，
#: 不是回放历史。真有人在几小时里跑了一万步，他要的是另一个工具。
MAX_ROWS = 500

class HistoryReadError(Exception):
    """投影**结构上**读不了（打不开 / 缺表 / 列被改名）。

    **为什么要有这个类型而不返回空表**：2026-11-30 交叉审阅实测——老代码把
    `sqlite3.Error` 吞成 `([], cursor)`，于是"文件不是数据库""表被改名"
    "一行 item_json 是坏 JSON"全都表现成**零事件**：适配器不置 broken、
    不退 jsonl、不告警、`unreadable_note` 也不说话，游标冻在原地每轮重撞。
    用户看到的是"同桌猫最近不说话了"，没有任何东西告诉他为什么。

    抛出来让调用方能区分"这轮没有新事件"和"这一路坏了"——
    前者是正常状态，后者要弃用并改走 jsonl。
    """


class HistoryTemporarilyUnavailable(HistoryReadError):
    """投影暂时读不了；保留游标，下轮重试，不永久弃用。"""


#: 算"工具执行结果"的 item 类型。其余（reasoning / agentMessage / userMessage）
#: 是对话内容，读了也没有 role 可落。
_OUTCOME_TYPES = ("commandExecution", "fileChange")

#: `probe` 要求在场的表。缺任何一张都说明这一版 codex 的形状不对——
#: 那时该弃用投影改走 jsonl，而不是让它表现成零事件。
_REQUIRED_TABLES = ("thread_items", "thread_turns",
                    "thread_history_projection_state")

#: `thread_turns.status` → 这一轮成没成。**只认这四个词**，
#: 认不出的留 None——猜 True 会压掉真失败，猜 False 会造假警报。
_TURN_FAILED = "failed"
_TURN_DONE = "completed"


def iter_history_dbs(codex_home: Any) -> list[Path]:
    """列出投影文件，新的在前。没有就空表。"""
    root = Path(str(codex_home or "").replace("~", str(Path.home())))
    if not root.is_dir():
        return []
    found = [p for p in root.glob(_HISTORY_GLOB)
             if p.is_file() and not p.name.endswith(("-wal", "-shm"))]
    found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return found


def history_db_path(codex_home: Any) -> Path | None:
    """要读的那个投影。多个就取最新的那个，不猜别的。"""
    found = iter_history_dbs(codex_home)
    return found[0] if found else None


def _sqlite_uri(path: Path, query: str) -> str:
    return sqlite_uri(path, query)


def _connect(path: Path) -> sqlite3.Connection:
    """只读打开。

    **有 `-wal` 才用 `mode=ro`，没有就走 `immutable=1`**——这条纪律是从
    opencode 那边学来的（`adapters/opencode.py` 同款）：实测 `mode=ro` 会在一个
    没有 `-wal` 的库上**新建** `-wal` 与 `-shm`，为了"只读"去动用户的库不行。
    而 `immutable=1` 在**有** `-wal` 的库上会整个忽略 WAL（直接 `no such table`），
    所以两种模式按 `-wal` 在不在选，不能只用一个。

    WAL 存在但 SHM 缺失（崩溃恢复形态）时，`mode=ro` 仍会新建 SHM。此时
    **不再复制整库**：临时副本没有磁盘上限，也无法保证 DB/WAL 是同一快照。
    抛暂时不可用，让调用方保留游标下轮重试；持续不可用时会按既有逻辑改走
    rollout tail。
    """
    wal = path.with_name(path.name + "-wal")
    shm = path.with_name(path.name + "-shm")
    if wal.is_file() and not shm.is_file():
        raise HistoryTemporarilyUnavailable(
            "WAL 存在但 SHM 缺失，跳过临时整库复制，等待 Codex 重建或改走 rollout")
    return connect_readonly(path)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _iso_from_ms(value: Any) -> str:
    """投影的时间戳是**毫秒**epoch。转成 ISO8601 UTC。

    判不出就返回空串——调用方会退回记录自带的时间，不会硬编一个。
    """
    try:
        millis = int(value)
    except (TypeError, ValueError):
        return ""
    if millis <= 0:
        return ""
    from ..events import to_iso_utc
    # to_iso_utc 吃的是**秒**，所以这里除 1000。
    # （2026-11-29 实测踩过：直接喂毫秒会 OverflowError。）
    return to_iso_utc(millis / 1000.0)


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def read_new_history_events(db_path: Any, items_cursor: int = 0,
                            turns_cursor: int = 0,
                            max_rows: int = MAX_ROWS
                            ) -> tuple[list[UnifiedEvent], int, int]:
    """从两个游标起读投影，返回 ``(事件, items 新游标, turns 新游标)``。

    游标是 `rowid`，**两张表各一个**：`thread_items` 与 `thread_turns` 的
    rowid 是两套独立序列（本机 1..546 与 1..67），合成一个整数会让序号小的
    那张表永远读不到。为什么不是 `rollout_ordinal`、为什么不是
    `created_at_ms`，见模块 docstring「游标是 rowid」那节。

    **任何一行读失败只跳过那一行**：一行坏不该让后面的都读不到
    （那是"少播一条"最常见的形态）。
    """
    path = Path(db_path)
    events: list[UnifiedEvent] = []
    if not path.is_file():
        return events, items_cursor, turns_cursor
    try:
        connection = _connect(path)
    except sqlite3.Error as exc:
        # 打不开（不是数据库 / 被占 / 权限）——**结构性问题，不许吞成零事件**。
        raise HistoryReadError(
            f"打不开（{type(exc).__name__}）：{exc}") from exc
    try:
        connection.row_factory = sqlite3.Row
        new_items = items_cursor
        new_turns = turns_cursor
        try:
            rows = connection.execute(
                # `rowid` 是游标，必须取出来——两张表各自的序列。
                "SELECT rowid AS row_id, thread_id, turn_id, item_id, "
                "rollout_ordinal, created_at_ms, item_type, "
                # 只抠四个元数据键。**item_json 原文整列不取**——
                # 那是隐私红线，见模块 docstring。
                "json_extract(item_json, '$.status') AS status, "
                "json_extract(item_json, '$.exitCode') AS exit_code, "
                "json_extract(item_json, '$.durationMs') AS duration_ms, "
                "json_extract(item_json, '$.cwd') AS cwd "
                f"FROM thread_items WHERE item_type IN ({_placeholders()}) "
                # **`json_valid` 是"一行坏只跳过那一行"的落点**：实测
                # `json_extract` 对畸形 JSON 抛 `malformed JSON`
                # （`OperationalError`）。没有这个谓词，一条坏行会让整次读
                # 抛出来——而老代码把它吞成 `([], cursor)`，于是两个源一起
                # 零事件、无日志、游标冻在 0 每轮重撞同一行。
                "AND json_valid(item_json) "
                "AND rowid > ? ORDER BY rowid LIMIT ?",
                (*_OUTCOME_TYPES, items_cursor, max_rows),
            )
            for row in rows:
                new_items = max(new_items, int(row["row_id"]))
                events.extend(_item_events(row))
            turns = connection.execute(
                "SELECT rowid AS row_id, thread_id, turn_id, rollout_ordinal, "
                "status, started_at, completed_at, duration_ms FROM thread_turns "
                "WHERE rowid > ? ORDER BY rowid LIMIT ?",
                (turns_cursor, max_rows),
            )
            for row in turns:
                new_turns = max(new_turns, int(row["row_id"]))
                event = _turn_event(row)
                if event is not None:
                    events.append(event)
        except sqlite3.Error as exc:
            # 表不在 / 列被改名 / 别的结构性问题：这一版 codex 的形状不同。
            # **抛出去，不返回空表**——返回空表就是"静默的零事件"，
            # 而那正是本模块立身要防的失败模式（2026-11-30 交叉审阅抓到：
            # 实测五种坏法全被吞，适配器的 except 一个都捕不到，
            # 投影坏着也永远不回退 jsonl）。
            # 调用方（`CodexAdapter._poll_history`）捕它 → 弃用投影 + 告警
            # + 改走 jsonl tail。
            raise HistoryReadError(
                f"读不了（{type(exc).__name__}）：{exc}") from exc
        return events, new_items, new_turns
    finally:
        connection.close()


def read_new_history_intents(db_path: Any, items_cursor: int = 0,
                             max_rows: int = MAX_ROWS
                             ) -> tuple[list[dict[str, Any]], int]:
    """Read only bounded user/agent display text from new projection items.

    Tool output, reasoning, diffs, commands and the raw ``item_json`` column are
    never selected. The dedicated cursor prevents message-only polls from being
    starved by the outcome-event cursor.
    """
    path = Path(db_path)
    if not path.is_file():
        return [], items_cursor
    try:
        connection = _connect(path)
    except sqlite3.Error as exc:
        raise HistoryReadError(
            f"打不开（{type(exc).__name__}）：{exc}") from exc
    try:
        connection.row_factory = sqlite3.Row
        new_cursor = items_cursor
        try:
            rows = connection.execute(
                "SELECT rowid AS row_id, thread_id, created_at_ms, item_type, "
                # Exact content key and a hard SQL bound; never select item_json.
                "substr(json_extract(item_json, '$.text'), 1, 512) AS text "
                "FROM thread_items "
                "WHERE item_type IN ('userMessage', 'agentMessage') "
                "AND json_valid(item_json) AND rowid > ? "
                "ORDER BY rowid LIMIT ?",
                (items_cursor, max_rows),
            )
            out: list[dict[str, Any]] = []
            for row in rows:
                new_cursor = max(new_cursor, int(row["row_id"]))
                text = clean_intent_text(_text(row["text"]))
                if text:
                    out.append({
                        "row_id": int(row["row_id"]),
                        "thread_id": _text(row["thread_id"]),
                        "created_at_ms": _int_or_none(row["created_at_ms"]) or 0,
                        "item_type": _text(row["item_type"]),
                        "text": text,
                    })
            return out, new_cursor
        except sqlite3.Error as exc:
            raise HistoryReadError(
                f"读不了（{type(exc).__name__}）：{exc}") from exc
    finally:
        connection.close()


def current_cursor(db_path: Any) -> tuple[int, int]:
    """现在的游标该落在哪——**构造适配器时用，跳过已有历史**。

    2026-11-30 真机抓到：`CodexAdapter` 把游标初始化成 0，于是每次插件
    启动都把投影里**全部历史**当新事件读进来。本机 63 个历史会话在一轮
    poll 里全部重播，用户看到几十条「出事了」「在兜圈子」的假警报。
    jsonl 那条路早就做了「启动时已存在的文件从末尾开始」
    （`codex.py` 的 `_seen_at_startup`），只有投影漏了。

    取值是两张表各自的 `MAX(rowid)`。取不到就 0——那是"什么都没有"，
    从 0 开始读正好。

    **代价说清楚**：构造瞬间之前刚好写完最后一个 item 的会话，它的
    「这一轮跑完了」不会再播。这是有意选的——为了不漏一条而去重播 63 个
    死会话，代价大到不值得。与 jsonl 那条路同一个口径。
    """
    path = Path(db_path)
    if not path.is_file():
        return 0, 0
    try:
        connection = _connect(path)
    except HistoryTemporarilyUnavailable:
        raise
    except sqlite3.Error:
        return 0, 0
    try:
        connection.row_factory = sqlite3.Row
        found: list[int] = []
        for table in ("thread_items", "thread_turns"):
            try:
                row = connection.execute(
                    f"SELECT MAX(rowid) AS m FROM {table}").fetchone()
            except sqlite3.Error:
                found.append(0)
                continue
            found.append(_int_or_none(row["m"]) or 0 if row is not None else 0)
        return found[0], found[1]
    finally:
        connection.close()


def _placeholders() -> str:
    return ",".join("?" for _ in _OUTCOME_TYPES)


def _history_event_id(row: sqlite3.Row, role: str) -> str:
    return f"{'thread_items' if role in (EVENT_TOOL_USE, EVENT_TOOL_RESULT) else 'thread_turns'}:{int(row['row_id'])}:{role}"


def _item_events(row: sqlite3.Row) -> list[UnifiedEvent]:
    """一个 item → action + outcome。**只取白名单里的那几个键。**"""
    call_id = _text(row["item_id"])
    if not call_id:
        # 没有 id 就无法配对，而配对是 outcome 的全部意义。
        # 硬编一个 id 等于制造一对假配对，比没有更坏。
        return []
    session = _text(row["thread_id"])
    if not session:
        return []
    ts = _iso_from_ms(row["created_at_ms"])
    cwd = _text(row["cwd"]) or None
    kind = _text(row["item_type"])
    # 工具名不填：item_json 里的 `command` 是内容，不读。
    # summary 只说"哪个类型的执行"，不说执行了什么。
    return [
        UnifiedEvent(
            agent=AGENT_CODEX, session=session, event=EVENT_TOOL_USE,
            tool=kind or None,
            summary=f"Codex 执行了 {kind or '某类操作'}",
            ts=ts, source_type=f"history/{kind}",
            tool_use_id=call_id, working_directory=cwd,
            event_id=_history_event_id(row, EVENT_TOOL_USE),
        ),
        *_outcome_events(row, session, call_id, ts, kind, cwd),
    ]


def _outcome_events(row: sqlite3.Row, session: str, call_id: str, ts: str,
                    kind: str, cwd: str | None) -> list[UnifiedEvent]:
    status = _text(row["status"])
    # 只有 completed / failed 两种能判；其余（inProgress 等）留 None，
    # 让上层按"推不出就丢"处理——猜 True 压掉真失败，猜 False 造假警报。
    is_error = True if status == "failed" else (
        False if status == "completed" else None)
    if is_error is None:
        return []
    code = _int_or_none(row["exit_code"])
    duration = _int_or_none(row["duration_ms"])
    detail = status
    if code is not None:
        detail += f"（退出码 {code}）"
    if duration:
        detail += f" {duration}ms"
    return [UnifiedEvent(
        agent=AGENT_CODEX, session=session, event=EVENT_TOOL_RESULT,
        tool=None, summary=f"执行{detail}",
        ts=ts, source_type=f"history/{kind}",
        tool_use_id=call_id, is_error=is_error, status_code=code,
        working_directory=cwd,
        event_id=_history_event_id(row, EVENT_TOOL_RESULT),
    )]


def _turn_event(row: sqlite3.Row) -> UnifiedEvent | None:
    """一轮 → boundary。status 只用来选措辞，不读 `error_json`（可能带堆栈）。"""
    session = _text(row["thread_id"])
    if not session:
        return None
    status = _text(row["status"])
    what = {"completed": "结束", "failed": "失败", "interrupted": "中止",
            "inProgress": "进行中"}.get(status, status or "状态未知")
    ts = _iso_from_ms(row["completed_at"]) or _iso_from_ms(row["started_at"])
    if status == "inProgress":
        return None
    failed = status == "failed"
    return UnifiedEvent(
        agent=AGENT_CODEX, session=session,
        event=EVENT_ERROR if failed else EVENT_TURN_END,
        tool=None, summary=f"一轮{what}",
        ts=ts, source_type="history/thread_turns",
        is_error=True if failed else None,
        event_id=_history_event_id(row, EVENT_ERROR if failed else EVENT_TURN_END),
    )


def projection_state(db_path: Any) -> dict[str, int]:
    """游标表的当前值。只读，给自检用（判断投影是不是活着）。"""
    path = Path(db_path)
    if not path.is_file():
        return {}
    try:
        connection = _connect(path)
    except (sqlite3.Error, HistoryTemporarilyUnavailable):
        return {}
    try:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT thread_id, next_rollout_ordinal "
            "FROM thread_history_projection_state")
        return {_text(r["thread_id"]): int(r["next_rollout_ordinal"])
                for r in rows if _text(r["thread_id"])}
    except sqlite3.Error:
        return {}
    finally:
        connection.close()


def probe(db_path: Any) -> str:
    """这个投影**结构上能不能用**。能用返回空串，否则返回一句原因。

    **为什么单独一个探针，而不是让 `read_new_history_events` 抛**

    2026-11-30 真机测试抓到的一个设计漏洞：原先 `read_new_history_events` 把
    `sqlite3.Error` 整类吞掉返回空表，于是"文件不是数据库" / "表被改名" /
    "根本打不开"全都表现成**零事件**——而这正是本模块立身要防的那个失败模式
    （用户只会觉得"同桌猫最近不说话了"，没有任何东西告诉他为什么）。
    实测五种坏法（垃圾字节、垃圾字节+WAL、表改名、截断的库、目录冒充库）
    全部被吞，`codex.py` 的 except 一个都捕不到。

    但**"不往调用方抛"不等于"假装健康"**。所以分两层：

    * `read_new_history_events` 保持宽容——运行期表被 drop 时返回空表 +
      原游标，不炸调用方那一轮（同文件 `test_a_table_that_is_not_there_is_not_fatal`
      钉的就是这条）；
    * **结构性问题在构造时探一次**（就是这个函数），不合格就让适配器
      弃用投影、改走 jsonl tail，并往日志说一句。只说一次，不每轮刷。

    判据两条，都是"这台机器/这个版本的 codex 与我们期望的形状不一样"：
    连库都连不上，或我们要的三张表缺任何一张。
    """
    path = Path(db_path)
    if not path.is_file():
        return f"投影文件不在：{path}"
    try:
        connection = _connect(path)
    except HistoryTemporarilyUnavailable:
        raise
    except sqlite3.Error as exc:
        return f"投影打不开（{type(exc).__name__}）：{exc}"
    try:
        names = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error as exc:
        return f"投影读不出表清单（{type(exc).__name__}）：{exc}"
    finally:
        connection.close()
    missing = [t for t in _REQUIRED_TABLES if t not in names]
    if missing:
        return (f"投影缺表 {', '.join(missing)}——这一版 Codex 的形状与"
                "插件期望的不一致")
    return ""


def stale_note(db_path: Any, *, sessions_dir: Any = None) -> str:
    """投影看着不对劲时，一句能往外显示的话。正常就空串。

    **为什么必须有**：本模块唯一的版本风险是"某些 codex 版本不实时维护投影"
    （上游 main 把那次调用 gate 在 `history_mode == Paginated`，而本机 0.162.1
    实测没有这个 gate）。那种"读不到"的默认表现是零事件，用户只会觉得
    同桌猫最近不说话了——所以这里显式认，把话说出口。

    判据只有一条且刻意保守：**投影里一个会话都没有，而磁盘上明明有 rollout**。
    只少几行不算（那可能只是刚跑完还没 materialize）。
    """
    path = Path(db_path)
    if not path.is_file():
        return ""
    state = projection_state(path)
    if state:
        return ""
    if sessions_dir is None:
        return ""
    from .codex import iter_rollout_files
    try:
        if iter_rollout_files(sessions_dir):
            return ("Codex 的历史投影是空的，但磁盘上有 rollout 记录——"
                    "这一版 Codex 可能不维护投影，观测不到它的动作。")
    except OSError:
        return ""
    return ""


__all__ = [
    "DEFAULT_HISTORY_DB",
    "MAX_ROWS",
    "HistoryReadError",
    "HistoryTemporarilyUnavailable",
    "current_cursor",
    "history_db_path",
    "iter_history_dbs",
    "probe",
    "projection_state",
    "read_new_history_events",
    "stale_note",
]
