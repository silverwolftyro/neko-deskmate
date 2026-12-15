"""Codex CLI 适配器：rollout tail → 统一事件。

## 它覆盖哪三个角色，第四个今天拿不到

| 角色 | rollout 来源 | 实测条数（59 个文件） |
|---|---|---|
| `action` | `response_item / function_call`、`custom_tool_call` | 178 + 24 |
| `outcome` | `event_msg / item_completed`（`item.type` 为 `CommandExecution` / `FileChange`） | 170 |
| `boundary` | `event_msg / task_started` / `task_complete` / `turn_aborted` | 62 + 49 + 1 |
| `waiting` | **无** | 0 |

`waiting` 拿不到的原因见 `06-随手笔记/Codex适配-接口侦查-2026-11-23.md` §8.3：
审批事件只在 **app-server**（experimental）或 **stdin 中继**里出现，rollout 不落。
所以本适配器**不做审批中继**——那是另一条工作线，要交互式终端才能验。

## 配对是真的（不是猜的）

跨全部 59 个文件实测：

    function_call.call_id          202
    function_call_output.call_id   193   与 action 交集 193
    item_completed.item.id         170   与 call_id 交集 170  ← item.id 就是 call_id

所以 `item.id` 直接当 `tool_use_id` 用，action ↔ outcome 配得上。

## 隐私红线：只读白名单字段

rollout 里存着用户的代码和 prompt。实测含内容的字段：
`item.changes.<路径>.content` / `.unified_diff` / `item.stderr` / `item.stdout` /
`function_call.arguments` / `function_call_output.output` / `reasoning.content` /
`raw_content` / `summary_text` / `agent_message.message`。

**本适配器只取这些键**：`name` / `call_id` / `id` / `status` / `exit_code` /
`duration` / `cwd` / `turn_id` / `session_id` / 外层 `timestamp`。
其余一律不碰——这条由 `tests/test_codex_adapter.py` 的投毒用例钉着，不是注释。

## 已知限制：删除类规则看不见 codex 的命令

`UnifiedEvent.command` 本适配器**不填**（那要读 `function_call.arguments`，
在白名单外）。后果：codex 跑的 `rm -rf …` 不会被删除类规则定档、不会弹卡。
CC 那条路是填的（读 `tool_input.command`），所以两边能力不对称。

**这是有意的第一步**：先拿到"谁在跑、跑完了没有、有没有失败"，
命令内容那条要单独拍板（codex 的 `arguments` 是任意工具的入参，不只是 shell）。

## 升级 Codex 会静默失效的那条路（2026-11-29 补）

上游 ``migrate-rollouts`` 之后 rollout 不再是单文件 jsonl，而是
``*.jsonl.zst`` 压缩分片 + SQLite 投影（上游 main
``thread-store/src/local/rollout_migration.rs:1334-1390``）。
CPython 到 3.13 没有 zstd（3.14 才有 ``compression.zstd``），本插件零依赖，
所以**不引压缩库**。代价是升级之后这一路读不到新会话——而"读不到"的默认
表现是零事件，用户只会觉得"同桌猫最近不说话了"。

所以适配器显式认这种文件、并给一句 ``unreadable_note``（数量变化时上报一次，
不每轮刷）。要真读到，得单独一轮：引 ``zstandard`` 或让插件走 app-server。

## 2026-11-30：改读 SQLite 投影，上面那个"单独一轮"已经不需要了

侦查（`06-随手笔记/Codex迁移后读取方案-2026-11-29.md`）发现投影
``~/.codex/thread_history_1.sqlite`` **不是迁移的产物，是平时就在写的**
（上游 ``thread-store/src/local/live_writer.rs:302`` / ``:340``），
而且它自带游标 ``next_rollout_ordinal``——比 jsonl 的字节 offset 可靠，
也不会被 ``MAX_FILES`` 窗口挤掉。

所以 ``CodexAdapter`` 现在**优先读投影**（见 ``adapters/codex_history.py``，
含隐私白名单），**投影不可用时才退回 jsonl tail** 并告警。
jsonl 那条路留着不是冗余：legacy 模式下两者都在写，而万一某版 codex
不再维护投影（上游 main 把那次调用 gate 在 ``history_mode == Paginated``，
本机 0.162.1 实测没这个 gate——**这是唯一的版本风险**），jsonl 还能兜一阵。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from ..agent_intent import (
    IntentCache,
    codex_record_intent,
    copy_intent_cache,
    intent_from_cache,
    update_intent_cache,
)
from ..events import (
    AGENT_CODEX,
    EVENT_TOOL_RESULT,
    EVENT_TOOL_USE,
    EVENT_TURN_END,
    UnifiedEvent,
)
from ..project_facts import facts_from_tool_use
from ..project_facts import timestamp as fact_timestamp
from .codex_history import (
    HistoryReadError,
    HistoryTemporarilyUnavailable,
    current_cursor,
    history_db_path,
    probe,
    read_new_history_events,
    read_new_history_intents,
    stale_note,
)
from .file_window import (
    FileWindow,
    event_timestamp,
    iter_file_snapshots,
    parse_timestamp,
    prune_missing_file_state,
    sort_events_chronologically,
)

# 单轮最多读 1 MiB，避免巨型转录/rollout 一次读入内存。
JSONL_READ_MAX_BYTES = 1024 * 1024

#: rollout 根目录。``~/.codex/sessions/YYYY/MM/DD/rollout-<ISO>-<uuid>.jsonl``
DEFAULT_SESSIONS_DIR = "~/.codex/sessions"

#: 一次 poll 最多读几个文件。与 CC 适配器同值——这是"看一眼现在什么情况"，
#: 不是监控墙；真有人同时开几十个会话，他需要的是另一个工具。
MAX_FILES = 20

#: **迁移后的新格式后缀**（2026-11-29 联网侦查，上游 main 已核实：
#: ``thread-store/src/local/rollout_migration.rs:1334-1390`` 的
#: ``.jsonl.zst`` 分支）。``migrate-rollouts`` 之后 rollout 不再是单文件
#: jsonl，而是 zstd 压缩分片 + 一份 SQLite 投影。
#:
#: **我们读不了它，而且不许静默**：CPython 到 3.13 都没有 zstd（3.14 才加
#: ``compression.zstd``），本插件零依赖，所以不为它引一个压缩库。
#: 但"升级 Codex 之后三角色播报全部静默失效"是这个适配器唯一一条
#: 会自己坏掉的路——所以这里显式认它、显式报出来，
#: 见 ``CodexAdapter.unreadable_note``。
COMPRESSED_SUFFIX = ".jsonl.zst"

#: 哪些 ``item.type`` 算一次工具执行的结果。其余（Reasoning / AgentMessage /
#: UserMessage）是对话内容，不是动作，读了也没有 role 可落。
_OUTCOME_ITEM_TYPES = frozenset({"CommandExecution", "FileChange"})

#: rollout 记录的外层类型 → 我们关心的事件类型。
_OUTER_TYPES = frozenset({
    "session_meta", "response_item", "event_msg", "turn_context",
})


def iter_rollout_files(sessions_dir: Any) -> list[Path]:
    """列出所有 rollout 文件，按修改时间从新到旧。

    **只收 ``.jsonl``**：``.jsonl.zst``（迁移后的新格式）由
    ``iter_compressed_rollout_files`` 单独报，不进这个列表——
    混在一起的话 ``read_new_rollout_events`` 会按 jsonl 逐行解压缩字节，
    每一行都解析失败，结果是"零事件"而不是"读不了"，那正是要避免的静默。
    """
    root = Path(str(sessions_dir or "").replace("~", str(Path.home())))
    return [item.path for item in iter_file_snapshots(root, "rollout-*.jsonl")]


def iter_compressed_rollout_files(sessions_dir: Any) -> list[Path]:
    """迁移后的新格式（``rollout-*.jsonl.zst``）。读不了，但要看得见。"""
    root = Path(str(sessions_dir or "").replace("~", str(Path.home())))
    if not root.is_dir():
        return []
    try:
        candidates = list(root.rglob(f"rollout-*{COMPRESSED_SUFFIX}"))
    except OSError:
        return []
    files: list[tuple[int, Path]] = []
    for path in candidates:
        try:
            if path.is_file():
                files.append((path.stat().st_mtime, path))
        except OSError:
            continue
    files.sort(key=lambda item: item[0], reverse=True)
    return [path for _mtime, path in files]


def _text(value: Any) -> str:
    return str(value or "").strip()


def _ts_of(record: dict[str, Any]) -> str:
    """外层 ``timestamp`` 是 ISO8601 带 ``Z``，原样可用。"""
    return _text(record.get("timestamp"))


def read_new_rollout_events(path: Any, offset: int = 0,
                            cwd_cache: Any = None, *,
                            intent_cache: IntentCache | None = None) -> tuple[list[UnifiedEvent], int]:
    """从 ``offset`` 起读一个 rollout 文件，返回 (事件, 新 offset)。

    **按行读、按字节推进 offset**：rollout 是 append-only 的 jsonl，
    与 CC 的转录同构。任何一行解析失败都**跳过该行**——一行坏不该让
    整个文件后面的都读不到（那是"少播一条"最常见的形态）。
    """
    path = Path(path)
    events: list[UnifiedEvent] = []
    with path.open("rb") as handle:
        handle.seek(offset)
        chunk = handle.read(JSONL_READ_MAX_BYTES)
        newline = chunk.rfind(b"\n")
        if newline == -1:
            if len(chunk) < JSONL_READ_MAX_BYTES:
                return events, offset
            # 超大单行：分块扫到下一个换行再整体丢弃，随后从合法行继续。
            skipped = len(chunk)
            while True:
                more = handle.read(65536)
                if not more:
                    return events, offset + skipped
                start = offset + skipped
                skipped += len(more)
                found = more.find(b"\n")
                if found >= 0:
                    return events, start + found + 1
    line_start = offset
    intents = intent_cache if intent_cache is not None else {}
    for raw in chunk[:newline].split(b"\n"):
        line = raw.strip()
        current_line_start = line_start
        line_start += len(raw) + 1
        if not line:
            continue
        try:
            record = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        parsed = _events_of(record, cwd_cache)
        payload = record.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        session_id = _session_of(cwd_cache, payload)
        user_task, assistant_text = codex_record_intent(record)
        if session_id:
            update_intent_cache(intents, AGENT_CODEX, session_id,
                                user_task, assistant_text)
        for event_index, event in enumerate(parsed):
            identifier = event.tool_use_id or _text(payload.get("turn_id"))
            if identifier:
                event = event.model_copy(update={
                    "event_id": f"codex:{identifier}:{event.source_type or event.event}",
                })
            else:
                event = event.model_copy(update={
                    "event_id": f"codex:{path}:{current_line_start}:{event_index}",
                })
            if event.event == "tool_use":
                task, lead = intent_from_cache(intents, AGENT_CODEX, event.session)
                event = event.model_copy(update={
                    "intent_user_task": task,
                    "intent_agent_lead": lead,
                })
            elif event.event == "turn_end":
                task, _lead = intent_from_cache(intents, AGENT_CODEX, event.session)
                event = event.model_copy(update={
                    "intent_user_task": task,
                })
            events.append(event)
    return events, offset + newline + 1


def _events_of(record: dict[str, Any],
               cwd_cache: Any = None) -> list[UnifiedEvent]:
    """一条 rollout 记录 → 0..n 个统一事件。**纯函数**，便于单测。"""
    outer = _text(record.get("type"))
    if outer not in _OUTER_TYPES:
        return []
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return []
    ts = _ts_of(record)

    if outer == "session_meta":
        # 会话身份 + 工作目录。**cwd 是「指名道姓」要用的那个字段**——
        # 比一串 UUID 可读（侦查笔记 §2）。
        session = _text(payload.get("session_id"))
        cwd = _text(payload.get("cwd"))
        if session and cwd and cwd_cache is not None:
            cwd_cache.remember(session, cwd, parse_timestamp(ts))
        return []

    if outer == "turn_context":
        # 只用来补 cwd（session_meta 之后的轮次可能换目录）。
        # 审批策略、沙箱、reviewer 这些**不读**——它们不产生 role。
        cwd = _text(payload.get("cwd"))
        if cwd and cwd_cache is not None:
            cwd_cache.remember_last(cwd)
        return []

    inner = _text(payload.get("type"))
    if outer != "event_msg":
        return _events_of_response_item(outer, inner, payload, ts, cwd_cache)
    return _events_of_event_msg(inner, payload, ts, cwd_cache)


def _events_of_response_item(outer: str, inner: str, payload: dict[str, Any],
                             ts: str, cwd_cache: Any) -> list[UnifiedEvent]:
    """``response_item`` → action。"""
    if inner not in ("function_call", "custom_tool_call"):
        return []
    call_id = _text(payload.get("call_id"))
    if not call_id:
        return []
    name = _text(payload.get("name"))
    facts = None
    if name == "update_plan":
        raw = payload.get("arguments")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                raw = None
        facts = facts_from_tool_use(
            name, raw, observed_at=fact_timestamp(ts))
    return [UnifiedEvent(
        agent=AGENT_CODEX,
        session=_session_of(cwd_cache, payload),
        event=EVENT_TOOL_USE,
        tool=name or None,
        # summary 只说"哪个工具"，**不说参数**——参数是内容。
        summary=f"工具 {name or '?'} 被调用",
        ts=ts,
        source_type=f"{outer}/{inner}",
        tool_use_id=call_id,
        project_facts=facts,
    )]


def _events_of_event_msg(inner: str, payload: dict[str, Any], ts: str,
                         cwd_cache: Any) -> list[UnifiedEvent]:
    """``event_msg`` → outcome 或 boundary。"""
    if inner == "item_completed":
        return _outcome_of(payload, ts, cwd_cache)
    if inner in ("task_started", "task_complete", "turn_aborted"):
        return [_UnifiedEvent_boundary(inner, payload, ts, cwd_cache)]
    return []


def _outcome_of(payload: dict[str, Any], ts: str,
                cwd_cache: Any) -> list[UnifiedEvent]:
    """``item_completed`` → outcome。**只取白名单里的那几个键。**"""
    item = payload.get("item")
    if not isinstance(item, dict):
        return []
    if _text(item.get("type")) not in _OUTCOME_ITEM_TYPES:
        return []
    call_id = _text(item.get("id"))
    if not call_id:
        return []
    status = _text(item.get("status"))
    # 只有 completed / failed 两种能判；其余（理论上的中间态）留 None，
    # 让上层按"推不出就丢"处理——猜 True 会压掉真失败，猜 False 会造假警报。
    is_error = True if status == "failed" else (
        False if status == "completed" else None)
    code = item.get("exit_code")
    try:
        status_code = int(code) if code is not None else None
    except (TypeError, ValueError):
        status_code = None
    duration = item.get("duration")
    detail = f"{status or '状态未知'}"
    if status_code is not None:
        detail += f"（退出码 {status_code}）"
    if isinstance(duration, (int, float)) and duration:
        detail += f" {int(duration)}ms"
    return [UnifiedEvent(
        agent=AGENT_CODEX,
        session=_session_of(cwd_cache, item),
        event=EVENT_TOOL_RESULT,
        tool=None,
        summary=f"工具执行{detail}",
        ts=ts,
        source_type="event_msg/item_completed",
        tool_use_id=call_id,
        is_error=is_error,
        status_code=status_code,
    )]


def _UnifiedEvent_boundary(inner: str, payload: dict[str, Any], ts: str,
                           cwd_cache: Any) -> UnifiedEvent:
    """轮次边界。`turn_aborted` 是异常结束，但**不读 `reason`**（那是内容）。"""
    what = {"task_started": "开始", "task_complete": "结束",
            "turn_aborted": "中止"}.get(inner, inner)
    return UnifiedEvent(
        agent=AGENT_CODEX,
        session=_session_of(cwd_cache, payload),
        event=EVENT_TURN_END,
        tool=None,
        summary=f"一轮{what}",
        ts=ts,
        source_type=f"event_msg/{inner}",
    )


def _session_of(cwd_cache: Any, payload: dict[str, Any]) -> str:
    """会话 id。**只用会话级标识，不用 ``turn_id``**。

    ⚠️ 2026-11-29 修：第一版把 ``turn_id`` 也当备选，而 rollout 里
    ``session_meta.session_id`` 是会话、``task_started.turn_id`` 是**轮次**，
    两者不是一个东西（实测同一文件里 turn_id 每条 boundary 都不同）。
    拿 turn_id 当会话 id，``ProgressTracker`` 的 (agent, session) 桶会把
    一个会话劈成 N 个——轮次计数、失败链、「兜圈子」的连续次数全部作废，
    和 CC 那边 2026-11-24 修过的「app_type 不归一把会话劈成两半」同一类事故。

    所以顺序是：``session_id`` → ``thread_id`` → 适配器记住的当前会话。
    """
    for key in ("session_id", "thread_id"):
        value = _text(payload.get(key))
        if value:
            return value
    if cwd_cache is not None:
        return cwd_cache.last_session() or ""
    return ""


class CwdCache:
    """会话 → cwd。放在适配器里而不是全局：它是"这一批观测源"的状态，
    跟 offset 一样重启即失效。与 CC 适配器那个同名类**同构不同实现**——
    那边从事件继承，这边从 ``session_meta`` 显式记。
    """

    def __init__(self) -> None:
        self._by_session: dict[str, str] = {}
        self._ts_by_session: dict[str, float] = {}
        self._last: str = ""
        self._last_session: str = ""

    def copy(self) -> "CwdCache":
        copied = CwdCache()
        copied._by_session = self._by_session.copy()
        copied._ts_by_session = self._ts_by_session.copy()
        copied._last = self._last
        copied._last_session = self._last_session
        return copied

    def remember(self, session: str, cwd: str, ts: float | None = None) -> None:
        if session and cwd:
            if ts is not None and session in self._ts_by_session and ts < self._ts_by_session[session]:
                return
            self._by_session[session] = cwd
            self._last = cwd
            self._last_session = session
            if ts is not None:
                self._ts_by_session[session] = ts

    def remember_last(self, cwd: str) -> None:
        if cwd:
            self._last = cwd

    def last_session(self) -> str:
        return self._last_session

    def workspace_of(self, session: str) -> str:
        return self._by_session.get(session, "")

    def fill(self, events: list[UnifiedEvent]) -> list[UnifiedEvent]:
        """给没有 cwd 的事件补上。补不上就原样——不猜。"""
        out: list[UnifiedEvent] = []
        for event in events:
            if event.working_directory or not event.session:
                out.append(event)
                continue
            inherited = self._by_session.get(event.session)
            if not inherited:
                out.append(event)
                continue
            out.append(event.model_copy(
                update={"working_directory": inherited}))
        return out


class CodexAdapter:
    """一次会话一个 offset 的 tail 器。offset 存在内存里，重启后从末尾开始。

    **启动时已存在的文件从末尾开始**（不把几个月历史倒进来播），
    **运行期新出现的文件从 0 开始读**——否则新会话的头几条事件会被
    "首次见到就当历史"整段吃掉。

    "跳过历史没有"记在 ``_initialized`` 里，**不拿 ``offset == 0`` 顶替**：
    空文件跳完 offset 仍是 0，会被下一轮误判成"还没跳过"，从此永久读不到。
    （2026-11-28 L 条②，CC 那边踩过。）
    """

    def __init__(self, sessions_dir: Any = DEFAULT_SESSIONS_DIR,
                 logger: Any = None) -> None:
        self.sessions_dir = Path(
            str(sessions_dir or DEFAULT_SESSIONS_DIR).replace(
                "~", str(Path.home())))
        self._offsets: dict[str, int] = {}
        self._prefixes: dict[str, bytes] = {}
        self._mtimes: dict[str, int] = {}
        # 启动基线必须在构造时固定；等窗口首次选中会吞掉其间追加的事件。
        startup = iter_file_snapshots(self.sessions_dir, "rollout-*.jsonl")
        self._initialized: set[str] = {str(item.path) for item in startup}
        for item in startup:
            key = str(item.path)
            self._offsets[key] = item.size
            self._mtimes[key] = item.mtime_ns
            self._prefixes[key] = self._prefix(item.path, min(item.size, 256))
        self._cwd = CwdCache()
        self._intents: IntentCache = {}
        self._file_window = FileWindow()
        self._logger = logger
        #: 见过的新格式文件数（``.jsonl.zst``）。只增不减，用来让
        #: ``unreadable_note`` 报一次实话——见那边的说明。
        self._compressed_seen = 0
        #: 投影的游标，``(thread_items 的 rowid, thread_turns 的 rowid)``。
        #: **优先走投影**，见 poll()。**两张表各一个**——它们的 rowid 是
        #: 两套独立序列，合成一个整数会让序号小的那张表永远读不到。
        #: 为什么不是 `rollout_ordinal`：本机实测它**按 thread 各自数**，
        #: 全局收单个整数会让新会话被永久过滤（codex_history 模块 docstring
        #: 「游标是 rowid」那节）。
        self._history_cursor: tuple[int, int] = (0, 0)
        self._history_intent_cursor = 0
        self._history_cursor_pending = False
        #: 投影路径。None = 这台机器上没有（那 jsonl tail 是唯一的路）。
        self._history_db = history_db_path(self.sessions_dir.parent)
        #: 投影结构性不可用（打不开 / 缺表 / 形状不对）。**构造时探一次**，
        #: 不合格就弃用改走 jsonl——原先那种"读不了却表现成零事件"的失败模式
        #: 就是这个开关要消灭的（2026-11-30 真机测试抓到，见 codex_history.probe）。
        self._history_broken = False
        self._history_note = ""
        self._empty_history_polls = 0
        self._last_rollout_signature = self._rollout_signature()
        # Semantic keys already emitted by the SQLite projection. Rollout
        # fallback can replay the same calls with different event ids.
        self._projected_event_keys: set[tuple[str, str, str, str]] = set()
        if self._history_db is not None:
            try:
                why = probe(self._history_db)
            except HistoryTemporarilyUnavailable as exc:
                self._history_cursor_pending = True
                self._history_note = f"Codex 历史投影暂时读不了，下轮重试：{exc}"
                if self._logger is not None:
                    self._logger.warning("%s", self._history_note)
            else:
                if why:
                    self._history_broken = True
                    self._history_note = f"Codex 历史投影不可用，已改走 rollout tail：{why}"
                    if self._logger is not None:
                        self._logger.warning(
                            "Codex 历史投影不可用，已弃用改走 rollout tail：{}", why)
                else:
                    # **跳过已有历史**（2026-11-30 真机抓到，见
                    # `codex_history.current_cursor`）：游标从 0 开始会让每次
                    # 插件启动都把投影里全部历史当新事件重播——本机 63 个历史
                    # 会话在一轮 poll 里全部重播，用户看到几十条假警报。
                    # jsonl 那条路早就做了「启动时已存在的文件从末尾开始」
                    # （本类的 `_seen_at_startup`），投影这条路补齐同一个口径。
                    self._history_cursor = current_cursor(self._history_db)
                    self._history_intent_cursor = self._history_cursor[0]

    def available(self) -> bool:
        return self.sessions_dir.is_dir()

    @staticmethod
    def _prefix(path: Path, length: int) -> bytes:
        try:
            with path.open("rb") as handle:
                return handle.read(length)
        except OSError:
            return b""

    def unreadable_note(self) -> str:
        """这一路读不了东西时，一句能往外显示的话。正常就空串。"""
        return self._note_text(
            self._history_note, self._history_broken, self._compressed_seen)

    def _note_text(self, history_note: str, history_broken: bool,
                   compressed_seen: int) -> str:
        notes: list[str] = []
        if history_note:
            notes.append(history_note)
        if self._history_db is not None and not history_broken:
            note = stale_note(self._history_db, sessions_dir=self.sessions_dir)
            if note:
                notes.append(note)
        if compressed_seen > 0:
            notes.append(
                f"Codex 的会话记录已升级成压缩格式（.jsonl.zst，"
                f"{compressed_seen} 个文件），本插件读不了它；"
                "这一路暂时看不到 Codex 的动作。")
        return " ".join(notes)

    def _rollout_signature(self) -> tuple[tuple[str, int, int], ...]:
        """rollout 文件的大小/mtime 指纹，用来发现投影停滞。"""
        found: list[tuple[str, int, int]] = []
        try:
            paths = iter_rollout_files(self.sessions_dir)
        except OSError:
            return ()
        for path in paths:
            try:
                stat = path.stat()
            except OSError:
                continue
            found.append((str(path), stat.st_size, stat.st_mtime_ns))
        return tuple(found)

    def _poll_history(self, state: dict[str, Any]) -> list[UnifiedEvent]:
        """读 SQLite 投影。结构损坏才弃用；瞬时 locked/I/O 下轮重试。"""
        if self._history_db is None or state["history_broken"]:
            return []
        if not self._history_db.is_file():
            state["history_broken"] = True
            state["history_note"] = "Codex 历史投影文件已被删除，已改走 rollout tail"
            return []
        if state["history_cursor_pending"]:
            try:
                state["history_cursor"] = current_cursor(self._history_db)
                state["history_intent_cursor"] = state["history_cursor"][0]
            except HistoryTemporarilyUnavailable:
                return []
            state["history_cursor_pending"] = False
        try:
            events, new_items, new_turns = read_new_history_events(
                self._history_db, *state["history_cursor"])
            intent_rows, intent_cursor = read_new_history_intents(
                self._history_db, state["history_intent_cursor"])
        except HistoryTemporarilyUnavailable as exc:
            if self._logger is not None:
                self._logger.warning(
                    "Codex 历史投影暂时读不了，下轮重试（{}）：{}",
                    type(exc).__name__, exc)
            return []
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if any(word in message for word in ("locked", "busy", "i/o", "io error")):
                if self._logger is not None:
                    self._logger.warning(
                        "Codex 历史投影暂时读不了，下轮重试（{}）：{}",
                        type(exc).__name__, exc)
                return []
            state["history_broken"] = True
            state["history_note"] = (
                f"Codex 历史投影读不了，已改走 rollout tail（{type(exc).__name__}）：{exc}")
            return []
        except (OSError, sqlite3.Error, HistoryReadError) as exc:
            state["history_broken"] = True
            state["history_note"] = (
                f"Codex 历史投影读不了，已改走 rollout tail（{type(exc).__name__}）：{exc}")
            if self._logger is not None:
                self._logger.warning(
                    "Codex 历史投影读不了，已弃用改走 rollout tail（{}）：{}",
                    type(exc).__name__, exc)
            return []
        intents = state["intents"]
        by_session: dict[str, list[dict[str, Any]]] = {}
        for row in intent_rows:
            session = _text(row["thread_id"])
            if session:
                by_session.setdefault(session, []).append(dict(row))
        filled: list[UnifiedEvent] = []
        for event in sorted(events, key=event_timestamp):
            seen: set[str] = set()
            for row in by_session.get(event.session, []):
                if event_timestamp(event) and row["created_at_ms"]:
                    try:
                        if int(row["created_at_ms"]) > event_timestamp(event) * 1000:
                            continue
                    except (TypeError, ValueError):
                        pass
                marker = str(row["row_id"])
                if marker in seen:
                    continue
                seen.add(marker)
                update_intent_cache(
                    intents, AGENT_CODEX, event.session,
                    _text(row["text"]) if row["item_type"] == "userMessage" else "",
                    _text(row["text"]) if row["item_type"] == "agentMessage" else "")
            if event.event == "tool_use":
                task, lead = intent_from_cache(intents, AGENT_CODEX, event.session)
                event = event.model_copy(update={
                    "intent_user_task": task, "intent_agent_lead": lead})
            elif event.event == "turn_end":
                task, _lead = intent_from_cache(intents, AGENT_CODEX, event.session)
                event = event.model_copy(update={"intent_user_task": task})
            filled.append(event)
        # Message-only polls still advance the recent-direction cache for the
        # next tool event. Event-time filtering above prevents future text from
        # leaking backwards into an earlier tool call in the same batch.
        for row in intent_rows:
            session = _text(row["thread_id"])
            if session:
                update_intent_cache(
                    intents, AGENT_CODEX, session,
                    _text(row["text"]) if row["item_type"] == "userMessage" else "",
                    _text(row["text"]) if row["item_type"] == "agentMessage" else "")
        state["history_cursor"] = (new_items, new_turns)
        state["history_intent_cursor"] = intent_cursor
        return filled

    def poll(self, max_files: int = MAX_FILES) -> list[UnifiedEvent]:
        """兼容旧调用方：读取后立即提交水位。"""
        batch = self.poll_batch(max_files)
        batch.commit()
        return batch.events

    @staticmethod
    def _event_dedup_key(event: UnifiedEvent) -> tuple[str, str, str, str]:
        identity = event.tool_use_id or event.ts
        return (str(event.agent), str(event.session), str(event.event), str(identity))

    @staticmethod
    def _was_projected(event: UnifiedEvent,
                       projected: set[tuple[str, str, str, str]]) -> bool:
        key = CodexAdapter._event_dedup_key(event)
        if key in projected:
            return True
        # A rollout file already present at startup is tailed from its saved
        # offset, so its session_meta was never loaded into CwdCache. Such
        # events have an empty session even though the projection knows it.
        # Tool call ids identify the same semantic call across the two
        # sources. Id-less events keep the exact-session rule: matching those
        # by timestamp alone could suppress a different session's event.
        if not event.session and event.tool_use_id:
            agent, _session, kind, identity = key
            return any(item[0] == agent and item[2:] == (kind, identity)
                       for item in projected)
        return False

    def poll_batch(self, max_files: int = MAX_FILES):
        """读一轮并暂存全部水位/降级状态；``commit()`` 后才生效。"""
        from . import PollBatch

        state: dict[str, Any] = {
            "offsets": self._offsets.copy(),
            "prefixes": self._prefixes.copy(),
            "mtimes": self._mtimes.copy(),
            "initialized": self._initialized.copy(),
            "cwd": self._cwd.copy(),
            "intents": copy_intent_cache(self._intents),
            "file_window": self._file_window.copy(),
            "history_cursor": self._history_cursor,
            "history_intent_cursor": self._history_intent_cursor,
            "history_cursor_pending": self._history_cursor_pending,
            "history_broken": self._history_broken,
            "history_note": self._history_note,
            "empty_history_polls": self._empty_history_polls,
            "last_rollout_signature": self._last_rollout_signature,
            "compressed_seen": self._compressed_seen,
            "projected_event_keys": self._projected_event_keys.copy(),
            "warnings": [],
        }
        events: list[UnifiedEvent] = []
        history_events = self._poll_history(state)
        events.extend(history_events)
        if history_events:
            for event in history_events:
                key = self._event_dedup_key(event)
                state["projected_event_keys"].add(key)
                if len(state["projected_event_keys"]) > 4096:
                    state["projected_event_keys"].pop(next(iter(state["projected_event_keys"])))
            state["empty_history_polls"] = 0
            state["last_rollout_signature"] = self._rollout_signature()
        elif self._history_db is None or state["history_broken"]:
            rollout_events = self._poll_rollouts(max_files, state)
            events.extend(event for event in rollout_events
                          if not self._was_projected(event, state["projected_event_keys"]))
        else:
            signature = self._rollout_signature()
            if signature != state["last_rollout_signature"]:
                state["last_rollout_signature"] = signature
                state["empty_history_polls"] = max(
                    state["empty_history_polls"] + 1, 1)
            elif state["empty_history_polls"]:
                state["empty_history_polls"] += 1
            if state["empty_history_polls"] >= 2:
                state["history_broken"] = True
                state["history_note"] = (
                    "Codex 历史投影已停滞但 rollout 仍在增长，已改走 rollout tail")
                state["warnings"].append(state["history_note"])
                rollout_events = self._poll_rollouts(max_files, state)
                events.extend(event for event in rollout_events
                              if not self._was_projected(event, state["projected_event_keys"]))
        self._note_compressed(state)
        filled = state["cwd"].fill(sort_events_chronologically(events))
        committed = False

        def commit() -> None:
            nonlocal committed
            if committed:
                return
            self._offsets = state["offsets"]
            self._prefixes = state["prefixes"]
            self._mtimes = state["mtimes"]
            self._initialized = state["initialized"]
            self._cwd = state["cwd"]
            self._intents = state["intents"]
            self._file_window = state["file_window"]
            self._history_cursor = state["history_cursor"]
            self._history_intent_cursor = state["history_intent_cursor"]
            self._history_cursor_pending = state["history_cursor_pending"]
            self._history_broken = state["history_broken"]
            self._history_note = state["history_note"]
            self._empty_history_polls = state["empty_history_polls"]
            self._last_rollout_signature = state["last_rollout_signature"]
            self._compressed_seen = state["compressed_seen"]
            self._projected_event_keys = state["projected_event_keys"]
            committed = True
            if self._logger is not None:
                for warning in state["warnings"]:
                    self._logger.warning("%s", warning)

        return PollBatch(filled, commit)

    def _poll_rollouts(self, max_files: int,
                       state: dict[str, Any]) -> list[UnifiedEvent]:
        """jsonl tail。投影不可用时的退路（没有投影，或 `_poll_history` 失败）。"""
        events: list[UnifiedEvent] = []
        offsets = state["offsets"]
        prefixes = state["prefixes"]
        mtimes = state["mtimes"]
        initialized = state["initialized"]
        snapshots = iter_file_snapshots(self.sessions_dir, "rollout-*.jsonl")
        prune_missing_file_state(
            set(offsets) | set(prefixes) | set(mtimes) | initialized,
            {str(item.path) for item in snapshots}, offsets=offsets,
            prefixes=prefixes, mtimes=mtimes, initialized=initialized)
        dirty = [
            item for item in snapshots
            if str(item.path) not in initialized
            or item.size != offsets.get(str(item.path), 0)
            or item.mtime_ns != mtimes.get(str(item.path))
        ]
        paths = state["file_window"].select(
            [item.path for item in dirty], max_files)
        by_path = {str(item.path): item for item in dirty}
        for path in paths:
            key = str(path)
            snapshot = by_path[key]
            old_offset = offsets.get(key)
            old_prefix = prefixes.get(key)
            old_mtime = mtimes.get(key)
            old_initialized = key in initialized
            try:
                offset = offsets.get(key, 0)
                if offset and key in prefixes:
                    current_prefix = self._prefix(path, min(offset, 256))
                    if current_prefix != prefixes[key]:
                        offset = 0
                        initialized.discard(key)
                new_events, new_offset = read_new_rollout_events(
                    path, offset, state["cwd"], intent_cache=state["intents"])
                offsets[key] = new_offset
                mtimes[key] = snapshot.mtime_ns
                if new_offset:
                    prefixes[key] = self._prefix(path, min(new_offset, 256))
                events.extend(new_events)
            except OSError as exc:
                if old_offset is None:
                    offsets.pop(key, None)
                else:
                    offsets[key] = old_offset
                if old_prefix is None:
                    prefixes.pop(key, None)
                else:
                    prefixes[key] = old_prefix
                if old_mtime is None:
                    mtimes.pop(key, None)
                else:
                    mtimes[key] = old_mtime
                if old_initialized:
                    initialized.add(key)
                else:
                    initialized.discard(key)
                # 被删/被移走/被锁：只跳过这一个文件，其余照常读。
                if self._logger is not None:
                    self._logger.warning(
                        "rollout 文件读取失败（{}），已跳过：{}",
                        type(exc).__name__, exc)
        self._note_compressed(state)
        return events

    def _note_compressed(self, state: dict[str, Any]) -> None:
        """看见新格式就报。只在数量变化时报，避免每轮刷屏。"""
        try:
            found = len(iter_compressed_rollout_files(self.sessions_dir))
        except OSError:
            return
        if found <= state["compressed_seen"]:
            return
        state["compressed_seen"] = found
        state["warnings"].append(self._note_text(
            state["history_note"], state["history_broken"],
            state["compressed_seen"]))


# 兼容旧导入名（CC 适配器那边叫 AGENT_CLAUDE_CODE，这边给个对称的）
__all__ = [
    "AGENT_CODEX",
    "COMPRESSED_SUFFIX",
    "CodexAdapter",
    "CwdCache",
    "DEFAULT_SESSIONS_DIR",
    "iter_compressed_rollout_files",
    "iter_rollout_files",
    "read_new_rollout_events",
]
