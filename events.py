"""统一事件 schema 与纯解析函数。

设计依据：2026-11-21 对真实数据的实测（13 个转录文件、57146 行网关日志），不是照搬假设：

- ``tool_use``：``assistant`` 记录的 ``message.content[]`` 里 ``type == "tool_use"`` 的块。
  实测 689 个块，``Bash`` 357 次远超其他——L0 规则层的主要靶子。
- ``turn_end``：``assistant`` 记录的 ``message.stop_reason == "end_turn"``（实测 56 次）。
  ``stop_reason == "tool_use"`` 表示这一轮还在继续，不是结束。
- ``error``：``system`` 记录 ``level == "error"``（实测对应 ``subtype == "api_error"``，
  带 ``error`` dict 与 ``retryInMs``）。

其余 ``system`` 子类型（``turn_duration`` / ``away_summary`` / ``stop_hook_summary`` /
``compact_boundary``）暂不映射：一个事件类型只用一个信号，避免同一件事报多次。

``api-request-blob`` 也不映射：实测它带的 tool_use 块与 ``assistant`` 记录**完全重复**
（45 个 blob id 全是 77 个 assistant id 的子集），是请求回而不是第二次动作。
这里也解析的话每次 MCP 下派都会被记两遍——有单测守着。

本模块只放纯函数，不做任何 I/O，方便单测。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Iterable

from pydantic import BaseModel, Field, model_validator

from .project_facts import ProjectFacts, facts_from_tool_use
from .project_facts import timestamp as fact_timestamp

# 统一事件类型。waiting / waiting_input 用于把 Agent 自己的交互引导回会话。
EVENT_TOOL_USE = "tool_use"
EVENT_TURN_START = "turn_start"
EVENT_TURN_END = "turn_end"
EVENT_ERROR = "error"
# C 批新增：工具的结果。**今天之前它完全不解析**，而实测它是最大的未用信号源
# ——30 个转录文件里 3724 个 tool_result 块，其中 is_error=true 有 161 个。
# 「命令失败了但没报 error」这种最常见的失败，之前一条都看不见。
EVENT_TOOL_RESULT = "tool_result"
EVENT_WAITING = "waiting"
EVENT_WAITING_INPUT = "waiting_input"
EVENT_SESSION_TITLE = "session_title"
EVENT_TYPES = (EVENT_TOOL_USE, EVENT_TURN_START, EVENT_TURN_END, EVENT_ERROR, EVENT_TOOL_RESULT,
               EVENT_WAITING, EVENT_WAITING_INPUT, EVENT_SESSION_TITLE)

# summary 里工具输入摘要的最大长度。命令可能含敏感信息，一律截断。
#
# **关于"日志记不记命令原文"的统一口径**（2026-11-22 订正）：
# 这里原来写"插件日志不得记录 summary"，而 broadcast.py 那边说
# "脱敏后可以记"——两句话互相矛盾，而矛盾的说法等于没有说法。
# 现在两边都按同一条：日志**默认不记**命令原文（``log_commands=false``），
# 只记「长度 + 前 40 字」；打开之后也**必须先脱敏**再写。
# 权威实现在 ``broadcast.for_log``，本模块不重复第二套。
SUMMARY_INPUT_MAX = 80
FINAL_REPLY_TEXT_MAX = 16_384

AGENT_CLAUDE_CODE = "claude-code"
# Codex 的规范 agent id。**放在这里而不是 adapters/codex.py**：
# 投影读取（adapters/codex_history.py）与 rollout tail（adapters/codex.py）
# 都要用它，而后者要 import 前者——放哪一边都会成循环依赖。
# 与网关账本的 app_type = "codex" 对齐：不对齐的话 ProgressTracker 的
# (agent, session) 桶会把同一个会话劈成两半。
AGENT_CODEX = "codex"
AGENT_DSH = "dsh"

# Failed gateway requests that consumed no tokens are transport/auth failures,
# not reliable user sessions. Group them per Agent instead of creating one card
# per retry session_id.
TRANSPORT_SESSION_PREFIX = "__transport__:"


def transport_session(agent: str) -> str:
    return f"{TRANSPORT_SESSION_PREFIX}{agent}"


def is_transport_session(session: object) -> bool:
    return str(session or "").startswith(TRANSPORT_SESSION_PREFIX)

# 网关账本 ``proxy_request_logs.app_type`` → 规范 agent id。
#
# **为什么需要这张表**（2026-11-24 真机验收发现）：转录源的事件
# ``agent = "claude-code"``，而网关账本写的是 ``app_type = "claude"``——
# 同一个 session（docstring 自己都写着"session_id 与转录的 sessionId 是同一个
# UUID，可关联"）于是被 ``ProgressTracker`` 的 ``(agent, session)`` 桶键
# **劈成两个 SessionState**：轮次/动作计数被劈开、失败链被劈开、
# 「兜圈子」的"连续 3 次"可能跨桶永远凑不齐，播报主语也跟着抖
# （「claude-code 会话」vs「claude 会话」）。
#
# **认不出的原样放过，不猜**：cc-switch 会代理别家（codex 等），
# 把不认识的 app_type 硬映射成 claude-code 比不映射更坏——那会把两个
# 真的不同的 Agent 合成一个桶。
GATEWAY_APP_TYPE_ALIASES = {
    "claude": AGENT_CLAUDE_CODE,
    "claude_code": AGENT_CLAUDE_CODE,
    "claude-code": AGENT_CLAUDE_CODE,
    "claude code": AGENT_CLAUDE_CODE,
}

# ── 归因（2026-11-21 决策记录 §1/§5） ───────────────────────────────────────
# 核心原则：主语位只放「可证的请求源」；执行者降级到括号里；拿不准就写未知。
# 用户会把播报的主语读成「发起者」，所以主语位一旦放执行者，就等于把锅扣给手。

ATTRIBUTION_KNOWN = "known"
ATTRIBUTION_UNKNOWN = "unknown"
ATTRIBUTIONS = (ATTRIBUTION_KNOWN, ATTRIBUTION_UNKNOWN)

# requester_evidence 的可选值。**只有这四个**——加新的必须先有可证判据。
EVIDENCE_NONE = ""
EVIDENCE_SIDECHAIN = "sidechain"            # isSidechain：执行者是子代理
EVIDENCE_MCP_DELEGATION = "mcp-delegation"  # tool 以 mcp__ 开头：本会话是大脑
EVIDENCE_USER_DECLARED = "user-declared"    # cwd 落在用户声明的 roots 里
EVIDENCES = (EVIDENCE_NONE, EVIDENCE_SIDECHAIN, EVIDENCE_MCP_DELEGATION,
             EVIDENCE_USER_DECLARED)

# requester 的取值。session:<sid> 表示"这个会话（或其父级）"，user 表示用户本人。
REQUESTER_USER = "user"

# MCP 工具名形如 mcp__<server>__<tool>。只做字符串切分，不猜它要干什么。
MCP_PREFIX = "mcp__"


def check_attribution(requester: str | None, requester_evidence: str) -> None:
    """归因不变式：**requester 非空 ⟺ requester_evidence 非空**。

    无证据不许填 requester。这条是硬约束 4（不确定的信息不许编）的机械化执行：
    想写"是谁让的"，必须先说得出"凭什么"。
    """
    if bool(requester) != bool(requester_evidence):
        raise ValueError(
            "归因不变式被破坏：requester="
            f"{requester!r} 与 requester_evidence={requester_evidence!r} "
            "必须同时为空或同时非空（无证据不许填 requester）"
        )
    if requester_evidence and requester_evidence not in EVIDENCES:
        raise ValueError(
            f"未知的归因证据 {requester_evidence!r}；可用值：{EVIDENCES}"
        )


def attribution_of(requester: str | None, requester_evidence: str) -> str:
    """有证据才算 known。归因等级由证据推导，不是独立数据——写不歪。"""
    return ATTRIBUTION_KNOWN if (requester and requester_evidence) else ATTRIBUTION_UNKNOWN


def delegated_server(tool_name: str | None) -> str | None:
    """从 MCP 工具名取 server 名：``mcp__deepseek-worker__deepseek_task`` → ``deepseek-worker``。

    非 MCP 工具返回 None。只切字符串，不猜这个 worker 会干什么。
    """
    name = str(tool_name or "")
    if not name.startswith(MCP_PREFIX):
        return None
    parts = name.split("__")
    if len(parts) >= 3 and parts[1]:
        return parts[1]
    return None


class AttributionFields(BaseModel):
    """归因字段 + 不变式。``UnifiedEvent`` 与 ``RuleHit`` 共用同一份。

    放基类里而不是各写一遍：不变式必须在"事件"和"播报"两侧同时成立，
    否则会出现「事件说未知、播报说已知」这种自相矛盾的输出。
    """

    requester: str | None = Field(
        default=None, description="可证的请求源；None = 不可证（不许猜）")
    requester_evidence: str = Field(
        default=EVIDENCE_NONE, description="凭什么这么判；空 = 无证据")
    executor: str = Field(
        default="", description="实际执行层；空 = 与 agent 相同")
    working_directory: str | None = Field(
        default=None, description="会话工作目录；定位线索，不是归因依据")
    attribution: str = Field(
        default=ATTRIBUTION_UNKNOWN, description="known / unknown，由上面两者推导")

    @model_validator(mode="after")
    def _attribution_invariant(self) -> "AttributionFields":
        check_attribution(self.requester, self.requester_evidence)
        # attribution 不是独立数据：从证据推导，防止两边说漏嘴不一致。
        self.attribution = attribution_of(self.requester, self.requester_evidence)
        return self

    def model_copy(self, *, update: dict[str, Any] | None = None,
                   **kwargs: Any) -> "AttributionFields":
        """复制之后重算归因等级。

        Pydantic 的 ``model_copy`` **不跑校验器**。普通复制会让
        「requester 有值、attribution 却还是 unknown」这种自相矛盾的状态悄悄存在——
        而归因这件事最不该出的就是自相矛盾（用户刚被"到底是谁让的"搞糊涂过一次）。
        所以在基类里统一补上，而不是指望每个调用点都记得手写 attribution。
        """
        copied = super().model_copy(update=update, **kwargs)
        check_attribution(copied.requester, copied.requester_evidence)
        copied.attribution = attribution_of(copied.requester, copied.requester_evidence)
        return copied


def _under_any(cwd: str, roots: Iterable[Any]) -> bool:
    """cwd 是否落在某个声明的根目录下（Windows 大小写不敏感）。"""
    target = os.path.normcase(os.path.abspath(cwd))
    for root in roots:
        base = os.path.normcase(os.path.abspath(str(root)))
        if target == base or target.startswith(base + os.sep):
            return True
    return False


def attribute(event: "UnifiedEvent", *, mine_roots: Iterable[Any] = ()) -> "UnifiedEvent":
    """按**可证**证据填 requester / requester_evidence。纯函数，返回新事件。

    判据只有三条，全部可证（决策记录 §1/§2）：
      1. ``isSidechain``        → 执行者是子代理，请求源是本会话的父级；
      2. ``tool`` 以 ``mcp__`` 开头 → 本会话是大脑，下派给了外部 worker；
      3. cwd 落在用户声明的 roots 里 → 用户自己开的会话（**用户给的事实，不是猜测**）。
    三条都不中 → ``requester=None``（未知）。

    **不参与判定的**（决策记录 §5，别再升格成依据）：
    进程树（Windows 上父进程可能已退出、中间常隔 shell/node）、
    ``entrypoint``（``sdk-cli`` 是否等于"非用户启动"未经证实）。
    这两个只进日志供人肉排查。
    """
    if event.sidechain and event.session:
        requester: str | None = f"session:{event.session}"
        evidence = EVIDENCE_SIDECHAIN
    elif delegated_server(event.tool):
        requester = f"session:{event.session}" if event.session else None
        evidence = EVIDENCE_MCP_DELEGATION if requester else EVIDENCE_NONE
    elif event.working_directory and _under_any(event.working_directory, mine_roots):
        requester = REQUESTER_USER
        evidence = EVIDENCE_USER_DECLARED
    else:
        requester = None
        evidence = EVIDENCE_NONE
    return event.model_copy(update={
        "requester": requester,
        "requester_evidence": evidence,
    })


class UnifiedEvent(AttributionFields):
    """一个观测事件。字段与任务书一致，另加实测必需的与归因必需的两组。"""

    agent: str = Field(description="产生事件的 Agent，如 claude-code")
    session: str = Field(description="会话标识（Claude 的 sessionId）")
    event: str = Field(description=f"事件类型：{' / '.join(EVENT_TYPES)}")
    # 稳定事件 ID 只用于进程内去重/水位事务，不落日志、不进序列化出口。
    event_id: str = Field(default="", exclude=True, description="进程内稳定事件 ID")
    tool: str | None = Field(default=None, description="tool_use 时的工具名，否则 null")
    summary: str = Field(default="", description="一行人类可读描述")
    ts: str = Field(description="ISO8601 UTC 时间戳")

    # 以下两项是实测后补的，不是凭空加的：
    # sidechain —— 不区分就会把子代理的工具调用记到父会话头上，归因全错
    sidechain: bool = Field(default=False, description="是否来自子代理（isSidechain）")
    # subagent_id —— **sidechain 只说"是子代理"，这个才说"是哪一个"**。
    # 本机实测：子代理记录不在主转录里混着，而在
    # `<proj>/<session>/subagents/agent-<hex>.jsonl` 单独的文件里，
    # 那些行的 `sessionId` 与父会话完全相同，只有顶层 `agentId` 能区分。
    # 没有它，「在兜圈子」这类通知只能说到会话一级，用户无法判断
    # 是主线在打转还是某个子代理在打转（2026-11-29 真机截图反馈）。
    # 空串 = 父会话自己的事件。
    subagent_id: str = Field(
        default="", description="子代理标识（转录的 agentId）；空 = 父会话自己的事件")
    # source_type —— 出问题时能回溯到是哪种记录产生的，否则只能瞎猜
    source_type: str = Field(default="", description="产生该事件的源记录 type")
    # command —— summary 被截到 80 字，删除类规则需要完整命令才不漏判；
    #            只对 Bash 的 tool_use 填充。它**只在内存里流转**，
    #            任何出口（日志/审计）都要先过 broadcast.for_log 脱敏。
    command: str | None = Field(default=None, description="Bash 工具调用的完整命令，仅 tool_use 有")
    # status_code —— 失败类规则要按状态码定严重度，不能从 summary 文本反解析
    status_code: int | None = Field(default=None, description="网关请求的 HTTP 状态码")
    # C 批：这一步成了没有。**只有 outcome 类事件有意义**，其余留 None。
    # 判不出成败时必须留 None 而不是猜——猜 True 会压掉一次真失败（最坏方向），
    # 猜 False 会造一次假警报（精度原则禁止的方向）。
    # 由 progress.signal_from_event 执行"推不出就丢"。
    is_error: bool | None = Field(default=None, description="该步是否失败；判不出留 None")

    # 归因用的原始线索（2026-11-21）。都是转录里真实存在的字段，不是推测：
    # parent_uuid / tool_use_id —— 与 tool_result 配对，确认动作真的执行了
    parent_uuid: str | None = Field(default=None, description="转录记录的 parentUuid")
    tool_use_id: str | None = Field(default=None, description="tool_use 块的 id")
    # 阶段2只携带计数、固定枚举、时间与退出码；不进入序列化出口。
    # DSH 官方 session/title 投影的展示元数据；只在内存中进入 Hub，
    # 不进入 Signal、模型、日志或序列化出口。
    session_title: str = Field(default="", exclude=True, repr=False, description="官方会话标题；仅内存展示")
    # 解析时有界提取的用户目标与 agent 开场说明；只在内存中进入 Hub。
    intent_user_task: str = Field(default="", exclude=True, repr=False, description="当前用户目标；仅内存展示")
    intent_agent_lead: str = Field(default="", exclude=True, repr=False, description="当前意图说明；仅内存展示")
    project_facts: ProjectFacts | None = Field(default=None, exclude=True)


# ── 时间 ───────────────────────────────────────────────────────────────────

def _clean(value: Any) -> str | None:
    """转录字段的通用清洗：非字符串/空串一律返回 None，不把 ``None`` 当字符串存。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None

def to_iso_utc(value: Any) -> str:
    """把转录的 ISO 串或网关的 unix 秒统一成 ISO8601 UTC 字符串。"""
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            # **这一层 try 是 2026-11-29 补的，不能不补。**
            # ``OverflowError`` / ``OSError`` 既不是 ``sqlite3.Error`` 也不是
            # ``OSError`` 之外的什么可捕获类型——具体说，``OSError`` 上层会兜，
            # 但 ``OverflowError`` 不会。``GatewayAdapter.poll`` 只兜
            # ``sqlite3.Error``，``_poll_source`` 兜的是另一组，两个都漏它。
            # 于是一条脏 row（实测 1e20 → OverflowError，
            # 99999999999999999 → OSError）让异常冒出 ``watch_tick`` 的
            # ``except Exception``，**整轮两个观测源的事件一起丢**——
            # 正是 B4 声称已经修好的那个形状，只是换了个触发点。
            # 而 ``created_at`` 在网关表里就是 integer，每个网关行都走这条。
            # 退回头文本：至少这一行还显示得出时间，别让整轮陪葬。
            return str(value)
    text = str(value).strip()
    if not text:
        return ""
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


# ── 工具输入摘要 ───────────────────────────────────────────────────────────

def _clip(text: str, limit: int = SUMMARY_INPUT_MAX) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _tool_summary(tool_name: str, tool_input: Any) -> str:
    """从工具输入里取一句人能看懂的话。

    只取各类工具最有信息量的一个字段，绝不把整个 input 倒出来（可能含密钥/长文本）。
    """
    if not isinstance(tool_input, dict):
        return tool_name
    if tool_name == "Bash":
        command = tool_input.get("command")
        if isinstance(command, str) and command.strip():
            return f"Bash: {_clip(command)}"
    for key in ("file_path", "path", "pattern", "query", "url", "prompt", "description"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return f"{tool_name}: {_clip(value)}"
    return tool_name


def _full_command(tool_name: str, tool_input: Any) -> str | None:
    """取出未经截断的完整命令。只有 Bash 有；其他工具返回 None。"""
    if tool_name != "Bash" or not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    return command if isinstance(command, str) and command.strip() else None


# ── Claude Code 转录解析 ───────────────────────────────────────────────────

def _is_thinking_only_end_turn(message: dict[str, Any]) -> bool:
    """Claude may emit a thinking-only end_turn before the visible text record.

    That first record is not a user-visible turn boundary. Treating it as one
    creates a duplicate completion that can race ahead of the real summary.
    """
    if message.get("stop_reason") != "end_turn":
        return False
    content = message.get("content")
    return bool(
        isinstance(content, list)
        and content
        and all(
            isinstance(block, dict)
            and block.get("type") in {"thinking", "redacted_thinking"}
            for block in content
        )
    )


def parse_transcript_line(line: str, *, with_event_ids: bool = False) -> list[UnifiedEvent]:
    """把一行转录 JSONL 解析成 0..n 个统一事件。纯函数，不碰文件系统。"""
    text = line.strip()
    if not text:
        return []
    try:
        record = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return []
    if not isinstance(record, dict):
        return []

    def with_ids(events: list[UnifiedEvent]) -> list[UnifiedEvent]:
        if not with_event_ids:
            return events
        record_uuid = _clean(record.get("uuid"))
        if not record_uuid:
            return events
        return [
            event.model_copy(update={
                "event_id": (
                    f"claude-code:{record_uuid}:{event.event}:"
                    f"{event.tool_use_id or index}"
                ),
            })
            for index, event in enumerate(events)
        ]

    record_type = str(record.get("type") or "")
    session = str(record.get("sessionId") or "")
    sidechain = bool(record.get("isSidechain"))
    ts = to_iso_utc(record.get("timestamp"))
    common = {
        "agent": AGENT_CLAUDE_CODE,
        "session": session,
        "ts": ts,
        "sidechain": sidechain,
        # 子代理标识（2026-11-30，F 批）。**这是判别式，不是装饰**：
        # 子代理的记录在**另一个文件**里
        # （`<proj>/<session>/subagents/agent-<hex>.jsonl`），本机实测 32 个；
        # 那些文件里 `sessionId` 与父会话 100% 相同（8126/8126），
        # 于是主会话与全部子代理落进同一个 `(agent, session)` 桶——
        # 轮次、失败链、「在兜圈子」全部混算，报了也说不出是谁。
        #
        # `agentId` 是唯一 100% 在场的判别式：主转录 79626 行里 0 次，
        # 子代理文件里每行都有、每文件只有一个取值、且等于自己的文件名后缀。
        # **它本来就在数据里，是解析器扔了它。**
        #
        # 隐私：这是个 16 位 hex，不是内容。要人话标签得读 `Agent` 工具的
        # `input.description`，那是另一条线（要走拍板），见
        # `06-随手笔记/子代理无独立标注-2026-11-29.md` §隐私那条。
        # `or ""`：`_clean` 对缺失字段返回 None，而字段类型是 `str`——
        # 主转录没有 `agentId`，那是绝大多数行，不能让它们全部 ValidationError。
        "subagent_id": _clean(record.get("agentId")) or "",
        "source_type": record_type,
        # executor 现在就等于 agent；等将来要区分"判断的人"和"动手的人"时才有别。
        # 留成空串会让播报层分不清"没填"和"就是 agent"，所以这里显式填。
        "executor": AGENT_CLAUDE_CODE,
        # cwd 是顶层字段（实测 1816 条记录都有）。
        # 决策记录素材里写的 attachment.environment.snapshot.workingDirectory
        # 在这批数据里不存在——按实测用 cwd。
        "working_directory": _clean(record.get("cwd")),
        "parent_uuid": _clean(record.get("parentUuid")),
    }

    message = record.get("message")
    if not isinstance(message, dict):
        message = {}

    # error：system 记录且 level == error
    if record_type == "system" and str(record.get("level") or "") == "error":
        detail = record.get("error")
        reason = ""
        if isinstance(detail, dict):
            reason = _clip(str(detail.get("message") or detail.get("type") or ""), 60)
        elif detail:
            reason = _clip(str(detail), 60)
        subtype = str(record.get("subtype") or "")
        summary = f"出错：{subtype or 'unknown'}"
        if reason:
            summary += f"（{reason}）"
        # is_error=True：error 记录本身就是失败。progress 层据此推 ok，
        # 没有这个标记它就只能把这条信号丢掉（推不出成败就不判）。
        return with_ids([UnifiedEvent(event=EVENT_ERROR, tool=None, summary=summary,
                                      is_error=True, **common)])

    # C 批：user 记录里的 tool_result。**这条分支之前不存在**——
    # 下面那句 `if record_type != "assistant": return []` 把 user 记录整条丢掉，
    # 于是「命令失败了但没报 error」这种最常见的失败一条都看不见。
    #
    # 实测（2026-11-23，30 个转录文件）：3724 个 tool_result 块，
    # 其中 is_error 缺失 1735（47%）、false 1828、true 161。
    # **缺失必须当成功**——当成失败的话误报翻 12 倍。
    if record_type == "user":
        events = _parse_tool_results(message, common)
        if _has_user_prompt(message):
            events.insert(0, UnifiedEvent(
                event=EVENT_TURN_START, tool=None,
                summary="用户发起新任务", **common))
        return with_ids(events)

    if record_type != "assistant":
        return []

    content = message.get("content")
    events: list[UnifiedEvent] = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            name = str(block.get("name") or "")
            interaction = name in {"ExitPlanMode", "AskUserQuestion"}
            tool_input = block.get("input")
            summary = ("等待用户回到 Agent 交互" if interaction
                       else _tool_summary(name, tool_input))
            if name in {"TodoWrite", "TaskCreate", "TaskUpdate", "TaskList"}:
                summary = "更新任务清单"
            events.append(UnifiedEvent(
                event=EVENT_WAITING if interaction else EVENT_TOOL_USE,
                tool=name or None,
                summary=summary,
                # 完整命令单独放一份：summary 截断后规则会漏判长命令里的 rm
                command=_full_command(name, tool_input),
                tool_use_id=_clean(block.get("id")),
                project_facts=facts_from_tool_use(
                    name, tool_input, observed_at=fact_timestamp(ts)),
                **common,
            ))

    if (message.get("stop_reason") == "end_turn"
            and not _is_thinking_only_end_turn(message)):
        events.append(UnifiedEvent(event=EVENT_TURN_END, tool=None,
                                   summary="这一轮说完了", **common))
        events.append(UnifiedEvent(event=EVENT_WAITING_INPUT, tool=None,
                                   summary="等待用户输入", **common))
    return with_ids(events)


def parse_transcript_line_with_text(
        line: str, *, with_event_ids: bool = False,
        include_final_text: bool = False) -> tuple[list[UnifiedEvent], dict[int, str]]:
    """Parse events and, only when requested, the user-visible final reply.

    The second result maps the turn_end event index to text.  It is a sidecar
    for the Claude adapter, never a UnifiedEvent field, so the normal parser
    and every existing caller keep the no-content contract.
    """
    events = parse_transcript_line(line, with_event_ids=with_event_ids)
    if not include_final_text:
        return events, {}
    turn_index = next((i for i, event in enumerate(events)
                       if event.event == EVENT_TURN_END), None)
    if turn_index is None:
        return events, {}
    try:
        record = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return events, {}
    if not isinstance(record, dict) or record.get("type") != "assistant":
        return events, {}
    if bool(record.get("isSidechain")) or _clean(record.get("agentId")):
        return events, {}
    message = record.get("message")
    if not isinstance(message, dict) or message.get("stop_reason") != "end_turn":
        return events, {}
    content = message.get("content")
    if isinstance(content, str):
        # Claude message content may legally be a plain string.  It is still
        # user-visible assistant text and must follow the same privacy gates.
        text = content.strip()
    elif isinstance(content, list):
        parts = [block.get("text") for block in content
                 if isinstance(block, dict) and block.get("type") == "text"
                 and isinstance(block.get("text"), str)]
        text = chr(10).join(parts).strip()
    else:
        return events, {}
    if not text or len(text) > FINAL_REPLY_TEXT_MAX:
        return events, {}
    return events, {turn_index: text}


# ── 网关元数据解析 ─────────────────────────────────────────────────────────

def _has_user_prompt(message: dict[str, Any]) -> bool:
    """Detect a real user turn without retaining or returning its text."""
    content = message.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        return False
    return any(
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and bool(block["text"].strip())
        for block in content
    )


def _parse_tool_results(message: dict[str, Any],
                        common: dict[str, Any]) -> list[UnifiedEvent]:
    """user 记录里的 tool_result 块 → 统一事件。纯函数。

    **只读三个字段**：`tool_use_id`、`is_error`、记录自带的时间戳。
    **`content` 一律不碰**——那是命令输出，可能是一整个文件的内容，
    既是隐私红线也是性能陷阱（实测转录里单行能到几十 KB）。

    实测过两种非工具结果的 user 内容，都不许炸：
    `content` 是字符串（用户直接说话，192 条）、块里有 image / text（12 条）。

    没有 `tool_use_id` 的块跳过：配对是 outcome 的全部意义，
    而 tool_result 块本身不带工具名，认不出是哪个动作的结果就没有价值。
    """
    content = message.get("content")
    if not isinstance(content, list):
        return []

    events: list[UnifiedEvent] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        tool_use_id = _clean(block.get("tool_use_id"))
        if not tool_use_id:
            continue
        # 缺失 = 成功。实测 47% 的块没有这个字段，默认值只能是 False。
        is_error = bool(block.get("is_error"))
        events.append(UnifiedEvent(
            event=EVENT_TOOL_RESULT,
            # 工具名不在这个块里；靠 tool_use_id 让上层去配。
            tool=None,
            summary=f"工具执行{'失败' if is_error else '完成'}",
            tool_use_id=tool_use_id,
            is_error=is_error,
            **common,
        ))
    return events


def parse_gateway_row(row: dict[str, Any]) -> UnifiedEvent | None:
    """把 ``proxy_request_logs`` 的一行转成统一事件。纯函数。

    实测：``app_type`` 是 ``claude``/``codex`` 等；``total_cost_usd`` 是 TEXT，
    必须容错解析；``session_id`` 与转录的 ``sessionId`` 是同一个 UUID，可关联。
    """
    if not isinstance(row, dict):
        return None
    status_raw = row.get("status_code")
    try:
        status = int(status_raw)
    except (TypeError, ValueError):
        status = 0
    status_invalid = status == 0

    error_message = str(row.get("error_message") or "").strip()
    is_error = status >= 400 or bool(error_message) or status_invalid
    event = EVENT_ERROR if is_error else EVENT_TURN_END

    app_type = str(row.get("app_type") or "").strip()
    # 归一成规范 agent id。同一个会话在转录侧叫 claude-code、在网关侧叫
    # claude，不归一的话 tracker 的 (agent, session) 桶键会把一个会话
    # 劈成两半（见 GATEWAY_APP_TYPE_ALIASES 的注释）。
    agent = GATEWAY_APP_TYPE_ALIASES.get(app_type.lower(), app_type or "gateway")
    model = str(row.get("model") or "").strip()

    total_cost = _to_float(row.get("total_cost_usd"))
    tokens_in = _to_int(row.get("input_tokens"))
    tokens_out = _to_int(row.get("output_tokens"))
    latency = _to_int(row.get("latency_ms"))

    bits = [f"模型 {model or '?'}"]
    if status:
        bits.append(f"状态 {status}")
    if total_cost is not None:
        bits.append(f"花费 ${total_cost:.4f}")
    if tokens_in is not None or tokens_out is not None:
        bits.append(f"token {tokens_in or 0}→{tokens_out or 0}")
    if latency is not None:
        bits.append(f"耗时 {latency}ms")
    if error_message:
        bits.append(f"错误 {_clip(error_message, 60)}")

    session = str(row.get("session_id") or "")
    if is_error and tokens_in == 0 and tokens_out == 0:
        session = transport_session(agent)
    return UnifiedEvent(
        agent=agent,
        session=session,
        event=event,
        tool=None,
        summary="；".join(bits),
        ts=to_iso_utc(row.get("created_at")),
        sidechain=False,
        source_type="proxy_request_logs",
        status_code=status or None,
        is_error=is_error,
        executor=agent,
    )


def _to_float(value: Any) -> float | None:
    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return result if result == result else None  # 排掉 NaN


def _to_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None
