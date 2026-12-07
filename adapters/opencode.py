"""opencode 观测适配器：本地 SQLite（``opencode.db``）→ 统一事件。

## 一句话结论：v2.0.18 拿不到三角色里的 action（工具调用）

打开本机 ``~/.local/share/opencode/opencode.db`` 实测（2026-11-29，v2.0.18，
37 个会话 / 111 条 ``session_message`` / ``event`` 表 0 行）：

| 角色 | 来源 | 实测条数 |
|---|---|---|
| `action` | ``session_message`` 里 ``type=assistant`` 的 ``data.content[]`` 中 ``type=="tool"`` 的 part | **111 条消息里只有 1 条** |
| `outcome` | 同一个 tool part 的 ``state.status``；以及 ``type=idle`` 行的 ``outcome`` | 37（idle） |
| `boundary` | ``type=user``（一轮开始）/ ``type=idle``（一轮结束） | 37 + 37 |
| `waiting` | **无** | 0 |

**为什么 tool part 几乎不存在**：官方 changelog v2.4.0（2026-11-23）才改成
"Assistant parts are now saved as their own rows"；本机 v2.0.18 的 assistant
消息 ``data.content`` 只有 ``text`` 与 ``reasoning`` 两种 part。
唯一那条 tool part 是 ``grep``，``state.status="completed"``、``executed=false``
（两者不一致，所以**不拿 ``executed`` 判成败**，只认 ``state.status``）。

所以本适配器的形状是：**tool part 那条路照实写着**（升级到 ≥ v2.4.0 就自动有
数据，不用改代码），但**今天它产出 ≈0**；真正在出事件的是 user/idle 两条边界
和 idle 的成败。这个落差由 ``unreadable_note()`` 说出口，不静默——
"读不到"的默认表现是零事件，用户只会觉得"同桌猫最近不说话了"。

## `waiting` 为什么不碰

opencode 的审批有三条路（本地 HTTP API 的 ``session.permission.list``、
ACP 子进程、TS/JS 插件的 ``permission.hook("evaluate")``），**全是另一条
工作线**——本适配器只读本地落盘数据，不发请求、不当中介。
顺带一提，库里的 ``permission`` 表存的是「Always allow」落成的**持久规则**，
不是待处理请求，读它也出不了 `waiting`。

## 隐私红线：只读白名单字段

这个库存着用户的代码和 prompt。实测含内容的字段：
``session_message.data.content[].text`` / ``.state.content`` /
``.state.input`` / ``.state.metadata`` / ``user.text`` / ``user.files`` /
``session_v2.title`` / ``.summary_diffs`` / ``.metadata`` / ``.path`` /
``event.data`` / ``instruction_*.value``。

**本适配器只取这些**：``session_message`` 的 ``session_id`` / ``type`` /
``seq`` / ``time_created`` / ``rowid``，``data`` 里的 ``outcome`` 与
``content[].{type,id,name,state.status,time}``（**只有 tool part**）；
``session_v2`` 的 ``id`` / ``directory`` / ``agent`` / ``model`` / ``cost`` /
``tokens_input`` / ``tokens_output`` / ``tokens_reasoning`` / ``version``。
**明确不读**：``assistant`` 消息体里的 ``tokens`` / ``cost`` / ``finish``
（这些从 ``session_v2`` 拿，不碰消息体）、``event`` 表（payload 形状未定
且是内容）、``credential`` / ``account``（本机实测有明文 access_token /
refresh_token，任何读它的代码都在碰凭据）。

这条由 ``tests/test_opencode_adapter.py`` 的投毒用例钉着：建出全部 20 张表，
18 张表逐列投毒（``session_v2`` / ``session_message`` 由测试显式喂，
内容列同样投毒），断言 ``POISON_SHOULD_NEVER_LEAK`` 一个字都不在输出里。
**不是注释。**

## 三个实现要点

1. **时间戳是毫秒**（实测 ``time_created=1795604334086``）。
   ``events.to_iso_utc`` 把 int 当**秒**，直接喂会 ``OverflowError`` 再退化成
   一串数字——所以这里先除 1000。
2. **水位用 ``rowid``**：``session_message`` 是 append-only 的，
   ``seq`` 只在**会话内**唯一（实测 37 个会话的 seq 都是 2..4），拿它当全局
   水位会把不同会话的行混成一个桶。启动时取当前 ``MAX(rowid)``，不播历史。
3. **只读打开，且不写数据**：见 ``_connect`` 的说明。没有 ``-wal`` 时
   ``immutable=1``，因为实测 ``mode=ro`` 会在"没有 -wal"的库上**新建**
   ``-wal`` 与 ``-shm``；有 ``-wal`` 时 ``mode=ro``（会动 ``-shm``
   里的读者标记一格，那是 WAL 的固有代价，不是数据）。

## 已知限制

- **≥ v2.4.0 之后这条 action 路可能失效**：part 行如果是**原地更新**
  （跑之前写一条、跑完改 ``state.status``），``rowid`` 水位看不到状态变化，
  同一个 ``call_id`` 只会出一次 outcome。届时可能要改成按
  ``(session_id, part id)`` 重读。v2.0.18 不存在这个问题（整条消息一次落盘）。
- **会话归属不猜父子**：``session_v2.parent_id`` / ``fork_session_id``
  本机 0 行，语义未经实测，所以不据此填 ``sidechain``。
- **token / cost 是会话累计值**，不是这一轮的增量——放在 boundary 的
  summary 里当快照看，不当 delta 用。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..events import (
    EVENT_ERROR,
    EVENT_TOOL_RESULT,
    EVENT_TOOL_USE,
    EVENT_TURN_END,
    UnifiedEvent,
    to_iso_utc,
)

#: 规范 agent id。没有网关账本要对齐，但**必须与接线处
#: ``_source_state`` / 播报主语用的是同一个字符串**，否则
#: ``ProgressTracker`` 的 (agent, session) 桶会把同一个会话劈成两半。
AGENT_OPENCODE = "opencode"

#: opencode 的本地库。**只写进 config.schema.json / config.example.toml 的
#: 说明文字**，代码里不做兜底——「没有配置就没有适配器」，
#: 和 codex_sessions_dir 是同一条规矩（兜底会让测试意外读到开发者真库）。
DEFAULT_DB_PATH = "~/.local/share/opencode/opencode.db"

#: 从这个版本起 assistant 的工具调用才落库（官方 changelog v2.4.0：
#: "Assistant parts are now saved as their own rows"）。
#: 低于它的版本，``action`` 这条路产出 ≈0——见模块 docstring。
TOOL_PART_MIN_VERSION = (2, 4, 0)

#: 一次 poll 最多读几行 ``session_message``。与网关适配器同值同理由：
#: 防止第一轮就吞掉几万行。按 rowid 水位取增量，不是全量重读。
MESSAGE_BATCH = 500

#: ``WHERE id IN (...)`` 的绑定参数上限。SQLite 老构建是 999；
#: 一批最多 MESSAGE_BATCH 行、去重后会话数不会超过它，这里只是别让
#: 直接调 ``read_session_meta`` 的调用方（测试、将来的面板）踩到。
MAX_SESSION_IDS = 900

_SESSION_TABLE = "session_v2"
_MESSAGE_TABLE = "session_message"

#: ``session_v2`` 里只取这几列。**不写 ``*``**：这张表有 30 多列，
#: 含 ``title`` / ``summary_diffs`` / ``metadata`` / ``path`` / ``revert``
#: 这些内容列。显式列名 = 依赖写在明面上，上游加列不会顺手把它们带进来。
_SESSION_COLUMNS = ("id", "directory", "agent", "model", "cost",
                    "tokens_input", "tokens_output", "tokens_reasoning")

#: ``session_message.data.content[]`` 里算一次工具执行的 part 类型。
#: 其余（``text`` / ``reasoning``）是对话内容，读了也没有 role 可落。
_TOOL_PART_TYPE = "tool"

#: 状态词。同一个字典同时服务 idle 的 ``outcome`` 与 tool part 的
#: ``state.status``——两处的取值本来就重叠（completed / failed / error）。
_WORDS = {
    "succeeded": "成功", "success": "成功", "completed": "完成",
    "failed": "失败", "error": "出错", "aborted": "中止",
    "cancelled": "取消", "canceled": "取消",
    "running": "进行中", "pending": "等待中",
}

#: 只有这两个算这一轮失败。**"aborted"/"cancelled" 不算**：
#: 用户自己中断的一轮不是事故，而 codex 那边的 ``turn_aborted``
#: 同样只落 boundary 不落 error（同一个取舍）。
_FAILED_OUTCOMES = frozenset({"failed", "error"})

#: tool part 的 ``state.status`` → 成败。只认这几个词，
#: 其余留 None 让上层按「推不出就丢」处理——猜 True 压掉真失败，
#: 猜 False 造假警报。
_OK_STATUSES = frozenset({"completed", "succeeded", "success"})


def _text(value: Any) -> str:
    return str(value or "").strip()


def _iso_from_ms(value: Any) -> str:
    """opencode 的时间戳是**毫秒** epoch。``to_iso_utc`` 把 int 当秒，
    直接喂会 OverflowError 再退化成原始数字，所以先除 1000。"""
    try:
        seconds = float(value) / 1000.0
    except (TypeError, ValueError):
        return ""
    return to_iso_utc(seconds)


def _loads(value: Any) -> dict[str, Any] | None:
    """``data`` 列 → dict。解析不出来的返回 None（那一行只贡献水位，不出事件）。"""
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _word(value: str) -> str:
    return _WORDS.get(value, value or "状态未知")


def _is_error_of(status: str) -> bool | None:
    if status in _OK_STATUSES:
        return False
    if status in _FAILED_OUTCOMES:
        return True
    return None


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result else None  # 排掉 NaN


def _k(count: int) -> str:
    return f"{count / 1000:.1f}k" if count >= 1000 else str(count)


def _model_name(value: Any) -> str:
    """``session_v2.model`` 是 JSON 串 ``{"id":…,"providerID":…}`` → 只要 id。"""
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        parsed = json.loads(value)
    except ValueError:
        return ""
    if not isinstance(parsed, dict):
        return ""
    return _text(parsed.get("id"))


def _usage_suffix(sessions: dict[str, dict[str, Any]] | None,
                  session: str) -> str:
    """会话累计用量，接在 boundary 的 summary 后面。**快照，不是增量。**

    取不到就返回空串——不猜。少这一段只是少一句"花了多少钱"，
    编一个数字就是假信息。
    """
    info = (sessions or {}).get(session)
    if not isinstance(info, dict):
        return ""
    bits: list[str] = []
    model = _model_name(info.get("model"))
    if model:
        bits.append(f"模型 {model}")
    tokens = sum(_int(info.get(key)) or 0 for key in
                 ("tokens_input", "tokens_output", "tokens_reasoning"))
    if tokens > 0:
        bits.append(f"token {_k(tokens)}")
    cost = _float(info.get("cost"))
    if cost:
        bits.append(f"累计 ${cost:.4f}")
    return "；" + "、".join(bits) if bits else ""


# ── 纯解析：一行 session_message → 0..n 个统一事件 ────────────────────────

def _with_cwd(event: UnifiedEvent,
              sessions: dict[str, dict[str, Any]] | None) -> UnifiedEvent:
    """给没有 cwd 的事件补上会话目录（``session_v2.directory``）。

    补不上就原样——**不猜**。少这一条线索会让播报落 ``scope_unknown``
    并明说"不知道在哪个目录"，而不是每次都对的红字。
    """
    info = (sessions or {}).get(event.session)
    directory = _text(info.get("directory")) if isinstance(info, dict) else ""
    if event.working_directory or not directory:
        return event
    return event.model_copy(update={"working_directory": directory})


def parse_message(session: str, mtype: str, ts: str, data: Any,
                  sessions: dict[str, dict[str, Any]] | None = None,
                  ) -> list[UnifiedEvent]:
    """一条 ``session_message`` 行 → 0..n 个统一事件。**纯函数**，便于单测。

    ``sessions`` 是会话 id → 白名单字段的映射（``read_session_meta`` 的产物），
    只用来补 cwd 与用量；传 None 就都不补。
    """
    if not isinstance(data, dict):
        return []
    if mtype == "user":
        # 用户按下回车 = 一轮开始。**不读 ``text``**——那是 prompt 原文。
        events = [_boundary(session, ts, "一轮开始", "session_message/user")]
    elif mtype == "idle":
        events = _idle_events(session, ts, data, sessions)
    elif mtype == "assistant":
        events = _tool_part_events(session, ts, data.get("content"))
    else:
        # 其余类型（上游要加就直接落在这里之外）：不认识就不出声，
        # 不猜一个 role 硬塞。
        return []
    return [_with_cwd(event, sessions) for event in events]


def _boundary(session: str, ts: str, summary: str,
              source_type: str) -> UnifiedEvent:
    return UnifiedEvent(
        agent=AGENT_OPENCODE,
        session=session,
        event=EVENT_TURN_END,
        tool=None,
        summary=summary,
        ts=ts,
        source_type=source_type,
        executor=AGENT_OPENCODE,
    )


def _idle_events(session: str, ts: str, data: dict[str, Any],
                 sessions: dict[str, dict[str, Any]] | None,
                 ) -> list[UnifiedEvent]:
    """``idle`` 行 = 这一轮交接了。**一条行出两个事件**：

    boundary（这一轮结束了）+ 失败时再一条 ``error``。
    合成一条会丢掉另一半——网关适配器那边是合成一条的
    （``is_error`` 就没有 boundary 了），而这里两者都要：
    boundary 喂「停滞 / 兜圈子」，error 喂失败链与播报。
    """
    outcome = _text(data.get("outcome"))
    events = [_boundary(
        session, ts,
        f"一轮结束（{_word(outcome)}）{_usage_suffix(sessions, session)}",
        "session_message/idle",
    )]
    if outcome in _FAILED_OUTCOMES:
        events.append(UnifiedEvent(
            agent=AGENT_OPENCODE,
            session=session,
            event=EVENT_ERROR,
            tool=None,
            summary=f"这一轮失败（{_word(outcome)}）",
            ts=ts,
            source_type="session_message/idle",
            # 这一行本身就是失败，is_error=True 是它的全部意义。
            is_error=True,
            executor=AGENT_OPENCODE,
        ))
    return events


def _tool_part_events(session: str, ts: str,
                      content: Any) -> list[UnifiedEvent]:
    """assistant 的 ``content[]`` 里 ``type=="tool"`` 的 part → action + outcome。

    **只取五个键**：``id`` / ``name`` / ``state.status`` /
    ``time.created`` / ``time.completed``。
    ``state.input``（工具入参）与 ``state.content``（工具输出，grep 的匹配行）
    一律不碰——那正是隐私红线要挡的东西。
    """
    if not isinstance(content, list):
        return []
    events: list[UnifiedEvent] = []
    for part in content:
        if not isinstance(part, dict) or _text(part.get("type")) != _TOOL_PART_TYPE:
            continue
        call_id = _text(part.get("id"))
        if not call_id:
            # 没有 id 就无法和 outcome 配对，而配对是 outcome 的全部意义。
            # 硬编一个 id 等于制造一对假配对，比没有更坏。
            continue
        name = _text(part.get("name"))
        times = part.get("time")
        times = times if isinstance(times, dict) else {}
        state = part.get("state")
        state = state if isinstance(state, dict) else {}
        status = _text(state.get("status"))
        events.append(UnifiedEvent(
            agent=AGENT_OPENCODE,
            session=session,
            event=EVENT_TOOL_USE,
            tool=name or None,
            # summary 只说"哪个工具"，**不说入参**——入参是内容。
            summary=f"工具 {name or '?'} 被调用",
            ts=_iso_from_ms(times.get("created")) or ts,
            source_type="session_message/assistant/tool",
            tool_use_id=call_id,
            executor=AGENT_OPENCODE,
        ))
        events.append(UnifiedEvent(
            agent=AGENT_OPENCODE,
            session=session,
            event=EVENT_TOOL_RESULT,
            tool=None,
            summary=f"工具执行{_word(status)}",
            ts=_iso_from_ms(times.get("completed")) or ts,
            source_type="session_message/assistant/tool",
            tool_use_id=call_id,
            # **不拿 ``executed`` 判**：实测唯一那条 tool part 是
            # ``status="completed"`` 而 ``executed=false``，两者矛盾，
            # 信哪一个都没有依据。只认 status。
            is_error=_is_error_of(status),
            executor=AGENT_OPENCODE,
        ))
    return events


# ── I/O：只读打开 ────────────────────────────────────────────────────────

def _uri(path: Path, params: str) -> str:
    """SQLite file URI。路径要 percent-encode：``C:/Users/Some User/``
    里的空格会截断 URI（``?`` / ``#`` 更是直接坏）。"""
    return "file:" + quote(path.as_posix()) + "?" + params


def _connect(path: Path) -> sqlite3.Connection:
    """只读打开 ``opencode.db``，**不新建 ``-wal`` / ``-shm``。

    两种模式，按 ``-wal`` 侧文件在不在选：

    - **有 ``-wal``** → ``mode=ro``。说明 writer 活着（或崩过没清），
      未 checkpoint 的数据都在 ``-wal`` 里，``-shm`` 也在。
      实测只读打开**不改主库、不改 -wal、不新建任何文件**，
      且读得到未 checkpoint 的行。
    - **没有 ``-wal``** → ``immutable=1``。数据全在主库里。
      这里**不能**用 ``mode=ro``：实测（2026-11-29，临时 WAL 库复现）它会在
      用户目录里**新建** ``-wal`` 与 ``-shm``，而硬约束是「绝不 -wal/-shm
      动手」。``immutable=1`` 不建文件也不加锁；代价是假定库不会变，
      万一读撕裂会抛 ``sqlite3.DatabaseError``，由上层降级成空。

    为什么不只用 ``immutable=1``：实测它在**有** ``-wal`` 的库上直接
    ``no such table``——它整个忽略 WAL，读到的是过期快照。那比不读更坏。

    **``-shm`` 有一格必须动**：WAL 的读者标记写在 ``-shm`` 里，
    任何 WAL 读者（网关适配器也一样）都要写它一格。那不是数据，
    也不是我们主动去写——是 ``mode=ro`` 读一个活着的 WAL 的固有代价。
    换来的是不丢最近几秒的会话；用 ``immutable=1`` 能一格不碰，
    但会把 live WAL 整个跳过。取舍写在
    ``tests/test_opencode_adapter.py::test_a_live_wal_is_read_in_readonly_mode``。
    """
    wal = Path(str(path) + "-wal")
    if wal.is_file() and wal.stat().st_size > 0:
        return sqlite3.connect(_uri(path, "mode=ro"), uri=True)
    return sqlite3.connect(_uri(path, "immutable=1"), uri=True)


def current_message_watermark(db_path: Any) -> int:
    """当前最大 ``rowid`` ——「从现在开始看」，不把几个月历史倒进来播。

    **可能抛 ``sqlite3.Error``**：构造适配器时就会走到这里，
    所以构造本身也要能被调用方单独兜住（网关那边同一个理由：
    库坏了，不该让另两个源也永远起不来）。
    """
    path = Path(db_path)
    if not path.is_file():
        return 0
    connection = _connect(path)
    try:
        row = connection.execute(
            f"SELECT MAX(rowid) FROM {_MESSAGE_TABLE}").fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    finally:
        connection.close()


def read_new_message_rows(db_path: Any, watermark: int = 0,
                          limit: int = MESSAGE_BATCH,
                          ) -> tuple[list[dict[str, Any]], int]:
    """按 ``rowid`` 水位读增量，返回 ``(行, 新水位)``。

    **可能抛 ``sqlite3.Error``**：库被锁、表被改名、读撕裂都在这里。
    调用方必须自己兜住（见 ``OpenCodeAdapter.poll``）——一个源炸掉
    不该把同轮已经读到的别源事件一起带走。
    """
    path = Path(db_path)
    if not path.is_file():
        return [], watermark
    rows: list[dict[str, Any]] = []
    new_watermark = watermark
    connection = _connect(path)
    try:
        connection.row_factory = sqlite3.Row
        cursor = connection.execute(
            "SELECT rowid AS _rowid, session_id, type, seq, time_created, "
            "CASE WHEN json_valid(data) THEN json_object("
            "'outcome', json_extract(data, '$.outcome'), "
            "'content', COALESCE(json((SELECT json_group_array(json_object("
            "'type', json_extract(value, '$.type'), "
            "'id', json_extract(value, '$.id'), "
            "'name', json_extract(value, '$.name'), "
            "'time', json_object("
            "'created', json_extract(value, '$.time.created'), "
            "'completed', json_extract(value, '$.time.completed')), "
            "'state', json_object("
            "'status', json_extract(value, '$.state.status')))) "
            "FROM json_each(data, '$.content') "
            "WHERE json_extract(value, '$.type') = 'tool')), json('[]'))) "
            "ELSE NULL END AS data "
            f"FROM {_MESSAGE_TABLE} WHERE rowid > ? ORDER BY rowid LIMIT ?",
            (watermark, limit),
        )
        for row in cursor:
            data = dict(row)
            # 保留 rowid：event_id 需要它把同一行的多个 part/事件区分开。
            new_watermark = max(new_watermark, int(data["_rowid"]))
            rows.append(data)
    finally:
        connection.close()
    return rows, new_watermark


def read_session_meta(db_path: Any,
                      session_ids: Any) -> dict[str, dict[str, Any]]:
    """按会话 id 取白名单字段（cwd / model / cost / tokens）。

    **只取 ``_SESSION_COLUMNS`` 那几列**：``session_v2`` 有 30 多列，
    含 title / summary_diffs / metadata / path 这些内容列，``SELECT *``
    会把它们一并拉进内存——那正是隐私红线要挡的。
    """
    ids = sorted({str(value) for value in session_ids if str(value)})
    ids = ids[:MAX_SESSION_IDS]
    if not ids:
        return {}
    path = Path(db_path)
    if not path.is_file():
        return {}
    placeholders = ",".join("?" for _ in ids)
    connection = _connect(path)
    try:
        connection.row_factory = sqlite3.Row
        cursor = connection.execute(
            f"SELECT {', '.join(_SESSION_COLUMNS)} FROM {_SESSION_TABLE} "
            f"WHERE id IN ({placeholders})", ids)
        return {str(row["id"]): dict(row) for row in cursor}
    finally:
        connection.close()


def _version_tuple(value: Any) -> tuple[int, ...] | None:
    """``"2.0.18"`` → ``(2, 0, 18)``；``"2.0.18-beta.1"`` 同样 → ``(2, 0, 18)``。

    规则：逐段取数字前缀，**第一段带后缀就停**——预发布号不参与比较，
    否则 ``2.0.18-beta.1`` 会变成 ``(2, 0, 18, 1)``，比 ``2.0.18`` 还大。
    一段数字都没有（``"dev"`` / ``""``）返回 None：判不出就不说话。
    """
    parts: list[int] = []
    for chunk in _text(value).split("."):
        digits = ""
        for char in chunk:
            if not char.isdigit():
                break
            digits += char
        if not digits:
            break
        parts.append(int(digits))
        if digits != chunk:
            break
    return tuple(parts) or None


def _read_version(db_path: Any) -> tuple[int, ...] | None:
    """库里见过的最新 opencode 版本。取不到（0 个会话）返回 None。"""
    path = Path(db_path)
    if not path.is_file():
        return None
    connection = _connect(path)
    try:
        cursor = connection.execute(
            f"SELECT DISTINCT version FROM {_SESSION_TABLE}")
        best: tuple[int, ...] | None = None
        for (text,) in cursor:
            parsed = _version_tuple(text)
            if parsed is not None and (best is None or parsed > best):
                best = parsed
        return best
    finally:
        connection.close()


def tool_call_note(version: tuple[int, ...] | None) -> str:
    """低于 ``TOOL_PART_MIN_VERSION`` 时，一句能往外显示的话。

    **为什么必须有一句**：v2.0.18 不落工具调用，于是 ``action`` 这条路
    产出 ≈0。而"读不到"的默认表现是**只剩边界事件**——用户看到的是
    "opencode 的会话有开始有结束，但从来不知道它动了什么"，
    没有任何东西告诉他为什么。

    面板 / 诊断拿这句显示；插件自己的日志也走它。
    版本判不出（库里还没有会话）时返回空串——不知道就不能乱说。
    """
    if version is None or version >= TOOL_PART_MIN_VERSION:
        return ""
    return (f"opencode {'.'.join(str(part) for part in version)} 不把工具调用"
            "写进本地库（官方 changelog：v2.4.0 才把 assistant parts 存成"
            "独立行），所以这一路只覆盖「会话开始/结束/成败」与 token、花费，"
            "看不到具体做了哪个动作；要看到动作得升级到 ≥ v2.4.0。")


class OpenCodeReadError(Exception):
    """opencode 库**现在**读不了：构造时取水位失败，或这一轮读失败。

    单独一个异常类型而不是让 ``sqlite3.Error`` 直接冒出去：调用方要按
    "降级这一个源"处理它，类型写明白了，就不会有人顺手写成
    ``except Exception`` 把别源的 bug 一起吞掉。

    它**不代表永久故障**：库锁会解开、表会被建回来，下一轮照常重试。
    """


class OpenCodeAdapter:
    """按 ``rowid`` 水位 tail ``session_message``。水位在内存里，
    重启后从当前 ``MAX(rowid)`` 开始（不播历史）。

    **没有"空文件永久读不到"那个坑**：CC / Codex 那边靠 ``offset == 0``
    判断"跳过历史没有"，空文件跳完 offset 仍是 0，会被下一轮误判成
    还没跳，从此永久读不到（L 条②，要靠 ``_initialized`` 集合另记账）。
    这里不存在：启动时取的是 ``MAX(rowid)``，空库水位就是 0，
    之后落进来的行 rowid 从 1 起，天然大于 0。
    """

    def __init__(self, db_path: Any, *, logger: Any = None) -> None:
        self.db_path = Path(str(db_path))
        self._watermark = 0
        self._logger = logger
        self._note = ""
        self._logged_note = ""
        try:
            self._watermark = current_message_watermark(self.db_path)
            self._note = tool_call_note(_read_version(self.db_path))
        except (sqlite3.Error, OSError) as exc:
            # 构造期就要读库（取水位 + 判版本）。库被锁 / 表被改名 /
            # 读撕裂都在这里抛——不兜住的话 _ensure_watchers 每轮失败，
            # 另两个源永远建不起来：**opencode 坏了，删了什么都不播**。
            raise OpenCodeReadError(str(exc)) from exc
        self._announce_note(self._note)

    def available(self) -> bool:
        return self.db_path.is_file()

    @property
    def watermark(self) -> int:
        """当前 rowid 水位。测试与诊断用；不提供 setter——水位只能由 poll 推进。"""
        return self._watermark

    def unreadable_note(self) -> str:
        """拿不到 tool part 时的一句实话。空串 = 没问题，别说话。"""
        return self._note

    def poll(self) -> list[UnifiedEvent]:
        """兼容旧调用方：读取后立即提交水位。"""
        batch = self.poll_batch()
        batch.commit()
        return batch.events

    def poll_batch(self):
        """读一轮增量并暂存水位/版本提示；``commit()`` 后才生效。"""
        from . import PollBatch

        try:
            rows, watermark = read_new_message_rows(
                self.db_path, self._watermark)
        except sqlite3.Error as exc:
            raise OpenCodeReadError(str(exc)) from exc
        sessions = self._session_meta(rows)
        events: list[UnifiedEvent] = []
        for row in rows:
            row_events = parse_message(
                session=_text(row.get("session_id")),
                mtype=_text(row.get("type")),
                ts=_iso_from_ms(row.get("time_created")),
                data=_loads(row.get("data")),
                sessions=sessions,
            )
            rowid = int(row["_rowid"])
            for event_index, event in enumerate(row_events):
                part_id = event.tool_use_id or event_index
                events.append(event.model_copy(update={
                    "event_id": (
                        f"opencode:session_message:{rowid}:"
                        f"{event.event}:{part_id}"
                    ),
                }))
        note, logged_note, warning = self._staged_note()
        committed = False

        def commit() -> None:
            nonlocal committed
            if committed:
                return
            self._watermark = watermark
            self._note = note
            self._logged_note = logged_note
            committed = True
            if warning and self._logger is not None:
                self._logger.warning("%s", warning)

        return PollBatch(events, commit)

    def _staged_note(self) -> tuple[str, str, str]:
        """重判版本落差；返回暂存状态与提交后再发的提示。"""
        note = self._note
        logged_note = self._logged_note
        try:
            refreshed = tool_call_note(_read_version(self.db_path))
        except (sqlite3.Error, OSError):
            return note, logged_note, ""
        if refreshed != logged_note:
            logged_note = refreshed
            note = refreshed
            return note, logged_note, note
        return note, logged_note, ""

    def _session_meta(self, rows: list[dict[str, Any]]
                      ) -> dict[str, dict[str, Any]]:
        """这批行的会话元数据。读不到只丢「目录 + 用量」，不丢事件。"""
        ids = sorted({_text(row.get("session_id")) for row in rows} - {""})
        if not ids:
            return {}
        try:
            return read_session_meta(self.db_path, ids)
        except (sqlite3.Error, OSError) as exc:
            # 与 B4「一个源失败只降级它自己」同一条理由，只是粒度更细：
            # 少一条 cwd 线索会降级成 scope_unknown（播报明说"不知道在哪"），
            # 少一批事件是真的一条都没播。
            if self._logger is not None:
                self._logger.warning(
                    "opencode 会话表读取失败（{}），本轮事件不带目录与用量：{}",
                    type(exc).__name__, exc)
            return {}

    def _announce_note(self, note: str) -> None:
        """note 变了才说一次。同一句每 3 秒刷一遍会把删除记录冲出日志
        （B4 限频同一个理由）。"""
        if note == self._logged_note:
            return
        self._logged_note = note
        self._note = note
        if note and self._logger is not None:
            self._logger.warning("%s", note)


__all__ = [
    "AGENT_OPENCODE",
    "DEFAULT_DB_PATH",
    "MESSAGE_BATCH",
    "OpenCodeAdapter",
    "OpenCodeReadError",
    "TOOL_PART_MIN_VERSION",
    "current_message_watermark",
    "parse_message",
    "read_new_message_rows",
    "read_session_meta",
    "tool_call_note",
]
