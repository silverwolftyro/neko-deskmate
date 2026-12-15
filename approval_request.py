"""Approval request models and hook payload normalization.

This leaf module owns the pure request boundary used by ``ApprovalGateway``.
It intentionally has no dependency on the stateful ``approval`` module.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from pydantic import BaseModel, Field

from .adapters.codex import AGENT_CODEX
from .agent_intent import tool_input_digest
from .approval_cards import PLAN_REVIEW_TOOL, UPSTREAM_FIELD, UPSTREAM_MAX, _clip
from .approval_http import AGENT_FIELD, _agent_of
from .approval_policy import _argv_of, _command_text
from .events import AGENT_CLAUDE_CODE


class ApprovalRequest(BaseModel):
    """一次审批请求。request_id 由我们生成，不用 Claude 的 tool_use_id——
    那个 id 在父子代理间会重复，而我们可能要同时挂多个请求。"""

    session_id: str = Field(default="", description="Claude Code 的 session_id")
    request_id: str = Field(description="我们生成的请求 id")
    tool_name: str = Field(default="", description="要执行的工具名")
    # Claude Code 那次调用的 tool_use_id。用于转录 tool_result 配对与定位
    # 当前 tool_use，避免复核上下文借用已完成调用的说明。
    # 不当请求 id（见类 docstring：那个 id 在父子代理间会重复，而我们可能同时
    # 挂多个请求）。P1c 靠它把"审批没放行 → 紧随其后的 is_error"认成自伤失败。
    # hook 负载没带就留空——留空有降级路径，猜一个会把无关的失败一起静音。
    tool_use_id: str = Field(default="", description="Claude Code 的 tool_use_id，仅用于配对")
    #: 工具输入的稳定指纹；PermissionRequest 没有 tool_use_id 时用于唯一定位当前调用。
    tool_input_digest: str = Field(default="", exclude=True, repr=False,
                                   description="工具输入指纹，仅内存定位")
    #: ExitPlanMode 的计划正文；只用于展示与 allow 时原样回填，不写审计。
    plan: str = Field(default="", exclude=True, repr=False,
                      description="计划正文，仅内存流转")
    #: 原始工具输入；只用于文件/工具说明，不写审计、不进日志。
    tool_input: dict[str, Any] = Field(default_factory=dict, exclude=True, repr=False,
                                       description="工具输入，仅内存流转")
    #: Codex hook 的轮次 id；仅用于把当前调用限制在正确轮次，不参与审批决定。
    turn_id: str = Field(default="", description="Codex 的 turn_id，仅内存流转")
    tool_summary: str = Field(default="", description="工具调用的一行摘要（给人看）")
    # 完整命令/目标原文，**不截断**。存在的理由（2026-11-22 A 批）：
    # 风险判定用的是完整命令，而卡片与模型原来都只有截到 120 字的
    # tool_summary——一条 150 字的命令在末尾挂 `&& rm -rf ~`，
    # 判定看得见、人和模型都看不见。所以这里单独存一份全文，
    # 卡片/解释卡/模型 prompt 统一用它，不再从 summary 反推。
    # **只在内存里流转**：任何出口（日志/审计）都要先过 broadcast.for_log。
    full_command: str = Field(default="", description="未经截断的命令原文，仅内存流转")
    #: 是否来自 shell 工具的 ``command`` 键。B9 只审查这类请求，
    #: 不能把 Write/Edit 的 file_path 或 MCP 参数当命令送审。
    has_command: bool = Field(default=False, description="是否来自 shell command 键")
    #: 原始 argv 结构。分类直接消费它，不把 Windows 展示文本反解析成命令。
    command_argv: tuple[str, ...] | None = Field(
        default=None, description="shell 工具的原始 argv，仅内存流转")
    #: Claude Code / Codex hook 提供的转录路径。仅内存流转；是否读取由复核开关决定。
    transcript_path: str = Field(default="", description="Claude Code / Codex 转录路径，仅内存流转")
    working_directory: str | None = Field(default=None, description="会话 cwd")
    agent: str = Field(default="claude-code", description="来源 Agent")
    # 上游进程链：谁拉起了这个 Agent。由中继在转发时爬进程树填
    # （规格 §11：**只展示，不参与任何决策**）。空 = 没爬到 → 显示「上游未知」。
    upstream: list[dict[str, str]] = Field(
        default_factory=list, description="上游进程链 [{name, path}]，从近到远")
    received_at: float = Field(default_factory=time.time)


def _field_text(value: Any) -> str:
    """tool_input 里那个字段的**可读原文**。

    Codex 0.162.1 的 ``shell`` 工具入参当前是**字符串**；数组兼容分支留给
    旧版或别的集成方，不能因为当前版是字符串就删掉。
    2026-11-29 E 批实测：不认数组的后果不是"显示难看"，而是
    ``_primary_key`` 直接跳过这个字段 → 摘要只剩工具名、**全文是空串**
    → 规则层看不到命令 → codex 的删除压根不进删除类、不弹卡。

    所以数组按空格拼起来（argv 的常规表示），其余按 ``str()``。
    **只拼一层**：嵌套数组说明形状又变了，那时宁可按空处理——
    硬拼一个看不懂的东西上去，比没有更危险（用户会拿它做判断）。
    """
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        parts = [str(item).strip() for item in value
                 if isinstance(item, (str, int, float)) and str(item).strip()]
        return " ".join(parts).strip()
    return str(value or "").strip()


def _tool_summary(tool_name: str, tool_input: Any) -> str:
    """从 tool_input 里取一句人能看懂的话。

    只取一个最有信息量的字段，不把整个 input 倒出来（可能含密钥/长文本）。
    取不到的就只写工具名——**不猜它要干什么**。
    """
    key = _primary_key(tool_input)
    if key is None:
        return tool_name or "未知工具"
    value = (_command_text(tool_input[key]) if key == "command"
             else _field_text(tool_input[key]))
    return f"{tool_name}: {_clip(value)}"


def _primary_key(tool_input: Any) -> str | None:
    """tool_input 里"最有信息量的那个字段"的键名。取不到返回 None。

    ``_tool_summary`` 与 ``_full_command`` **共用这一个顺序表**：
    两份各自维护一份的话，摘要显示 A 字段、全文取 B 字段，
    卡片上就会出现"看得见的不完整、完整的不对应"。

    **字符串与数组都算**：当前 Codex 发字符串，但旧版/别家可能发 argv 数组，
    只认字符串会把整条跳过。
    """
    if not isinstance(tool_input, dict):
        return None
    for key in ("command", "file_path", "path", "pattern", "query", "url",
                "prompt", "description"):
        value = tool_input.get(key)
        text = (_command_text(value) if key == "command"
                else _field_text(value))
        if text:
            return key
    return None


def _full_command(tool_name: str, tool_input: Any) -> str:
    """未经截断的命令/目标原文。取不到就空串——**不猜、不补**。

    刻意保留换行：多行脚本在等宽块里才读得下去，压成一行会把
    ``if …; then rm -rf x; fi`` 这种结构读错。清洗只去掉首尾空白。
    """
    key = _primary_key(tool_input)
    if key is None:
        return ""
    value = tool_input[key]
    return (_command_text(value) if key == "command"
            else _field_text(value))


def build_request(payload: Any) -> ApprovalRequest:
    """把 hook 的 JSON 体转成 ApprovalRequest。

    容忍缺字段：``session_id`` 可能是空的（后台/无会话场景），
    那时键变成 ``("", request_id)``，照样能工作——只是定位信息少一截。
    ``upstream`` 由中继爬进程树填，**不是 hook 原生字段**；直接打
    ``/hook/permission`` 的请求没有它，那时显示「上游未知」而不是猜一个。

    ``agent`` 由**中继**填（``AGENT_FIELD``，带前缀的理由同
    ``UPSTREAM_FIELD``：请求体本身是别家的，不带前缀就会跟它的字段撞名）。
    2026-11-29 E 批：接 Codex 的 hooks 之后，同一个端点会收到 Codex 的
    请求，而卡片、播报主语、``ProgressTracker`` 的 (agent, session) 桶
    全按它归因。缺省仍是 ``claude-code``——CC 那条路一个字节都没变。
    """
    data = payload if isinstance(payload, dict) else {}
    tool_name = str(data.get("tool_name") or "")
    tool_input = data.get("tool_input")
    agent = _agent_of(data.get(AGENT_FIELD))
    transcript_path = (str(data.get("transcript_path") or "")
                       if agent in (AGENT_CLAUDE_CODE, AGENT_CODEX) else "")
    turn_id = str(data.get("turn_id") or "") if agent == AGENT_CODEX else ""
    plan = (str(tool_input.get("plan") or "")
            if tool_name == PLAN_REVIEW_TOOL and isinstance(tool_input, dict) else "")
    summary = _tool_summary(tool_name, tool_input)
    if plan:
        summary = f"{tool_name}: {_clip(plan)}"
    return ApprovalRequest(
        session_id=str(data.get("session_id") or ""),
        request_id=uuid.uuid4().hex[:12],
        tool_name=tool_name,
        # 中继原样转发整个 hook 体（只加一个 upstream 字段），所以
        # tool_use_id 能从负载里直接拿到。拿不到就留空，走降级路径。
        tool_use_id=str(data.get("tool_use_id") or ""),
        tool_input_digest=tool_input_digest(tool_input),
        plan=plan,
        tool_input=tool_input if isinstance(tool_input, dict) else {},
        turn_id=turn_id,
        tool_summary=summary,
        # 全文单独存一份：卡片、解释卡、模型 prompt 都用它，
        # 不再有人从截断的 summary 里反推命令。非 shell 工具的路径/内容
        # 不是命令，必须留空，避免后续规则层把文件路径当 shell 解析。
        full_command=(_full_command(tool_name, tool_input)
                      if _primary_key(tool_input) == "command" else ""),
        has_command=_primary_key(tool_input) == "command",
        command_argv=_argv_of(tool_input),
        transcript_path=transcript_path,
        working_directory=(str(data["cwd"]) if data.get("cwd") else None),
        agent=agent,
        upstream=_clean_upstream(data.get(UPSTREAM_FIELD)),
    )


def _clean_upstream(raw: Any) -> list[dict[str, str]]:
    """把中继报上来的进程链洗干净：只留 ``{name, path}``，最多三条。

    中继是独立脚本，它读到的进程名/路径不能当可信内容——拼进 HTML 前
    必须过一遍类型与长度。形状不对就当没有（显示「上游未知」），
    **不猜、不补**：猜错归因比没有归因更危险。
    """
    if not isinstance(raw, (list, tuple)):
        return []
    cleaned: list[dict[str, str]] = []
    for entry in raw:
        if len(cleaned) >= UPSTREAM_MAX:
            break
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        # **只收字符串**：数字/None 说明中继那头出了问题，那种条目显示出来
        # 也读不懂（"7"是谁？），不如当没有。宽容留给展示层，严格留给边界。
        if not isinstance(name, str) or not name.strip():
            continue
        path = entry.get("path")
        cleaned.append({"name": _clip(name, 64).strip(),
                        "path": _clip(path, 260).strip()
                        if isinstance(path, str) else ""})
    return cleaned
