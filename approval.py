"""M0-lite-5 审批中继：Claude Code PermissionRequest hook → 本地 HTTP → 卡片 → 回填。

**核心原则（2026-11-21 修订）：插件永不代替用户做判断，除非用户显式授权。**

三层门控（规格《审批自动化-授权层级》§1）：

* **L0 转发**——无任何配置即可用：只转发审批、常驻提醒未决，不解释不判断；
* **L1 建议**——``ai_judgement = true`` **且** ``api_key`` 非空：给出
  「建议 + 理由 + 依据」并摆在卡片上，仍然等用户点；
* **L2 自动**——L1 两条 + ``auto_decide = "low_risk_only"`` + 风险 ≤ 阈值：
  在低风险动作上替用户点，并留可审计记录。

**任何一层都不能跳级**：L2 必须建立在 L1 之上——没解释能力的自动决定等于黑箱代办。
删除类/危险写**永远不进 L2**，无论阈值怎么设。

到期（``timeout_mark_expired``，默认 570s = hook 600s 前 30s）时：
用户没点 → **只把 pending 标成 ``expired``**——不拒绝、不回填、不记成"已拒绝"，
响应体里不得出现任何 decision。用 503 + 无 decision 的响应体告诉宿主"插件没有
决定"；中继把 503 翻成空对象 ``{}`` 打出来，Claude Code 回退到它自己的原生权限
流程。文案只写「宿主已自行处理，本插件未做判断」。

**``onFailure`` 刻意不配**（2026-11-22 更正，此前这里写反了）：
早年的设想是让 ``hooks.json`` 带上 ``onFailure:"block"``，插件没启动时靠它拦住。
真机实测否定了它：command hook 配上 block 之后，插件没启动 = 连接失败 =
宿主按 block 处理 = **用户每一个权限请求全部卡死**。
而 command hook 的默认失败语义本来就是非阻断——正好是我们要的。
所以我们这边只保证"插件没决定时不假装有决定"，不靠宿主的 block 兜底。

**L2 自动放行的时机是事件发生的那一刻，不是等到期。** 四条全中才自动 allow：
用户已在 ``approval_authorize`` 确认授权文案、配置里 L1/L2 全开、风险 ≤ 阈值、
判断后端就绪。自动放行后立刻发一条 blind 通知 + 写一条含授权人/规则/模型/理由的
审计。其余情况一律不自动决定——**包括后端说 deny**（永不 auto-deny）、后端异常、
没授权、没 key。没接后端时也不自己拍一个，把请求留给用户，走到期。

这是三条红线里第 2 条的执行体：**审批交互只能走 create_card + data-neko-action**。

设计要点（都来自官方资料或踩过的坑，不是拍的）：

1. **HTTP 服务跑在守护线程里**，不是 startup 里的 asyncio 任务。
   AGENTS.md 明确写着"startup 返回时它创建的任务会被取消"——任务活不到
   用户点按钮那一刻，线程可以。
2. **回填靠"还挂着的那条连接"，不靠 chain_id 推断身份。** hook 是"挂起等响应"
   语义：handler 线程一直阻塞到用户决定或到期，身份由连接本身保证。
   所以 chain_id 只用于显示，不参与回填（2026-11-21 归因结论 2）。
3. **pending 键是 (session_id, request_id)，request_id 由我们生成。**
   sessionId 在父子代理之间是同一个值（实测：子代理记录的 sessionId 恒等于父会话），
   拿它区分不了父子；但回填不需要区分，所以不影响正确性。
4. **pending 到期不删**，标 ``expired`` 后按 ``retention_seconds`` 保留，
   以便事后查"当时到底问过什么"。
5. **hooks.json 刻意不带 ``onFailure:"block"``**（2026-11-22 更正，此前写反了）。
   command hook 的默认失败语义是**非阻断**：插件没起来、返回非 2xx、超时，
   Claude Code 都回退到它自己的原生权限弹窗。配上 ``onFailure:"block"`` 的话，
   插件没启动就等于用户每一个权限请求全部卡死——真机实测确认过这个代价。
   我们这边只保证"插件没有决定时不假装有决定"（503 + 空 decision），
   不靠宿主的 block 兜底。

官方回填格式（03-调研证据/06 §3.3）：::

    {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                            "decision": {"behavior": "allow"|"deny",
                                         "updatedInput": {}, "updatedPermissions": []}}}

deny 可另带 ``message`` 与 ``interrupt``。``interrupt`` 默认 False——
拒绝这一次调用就好，不要顺手掐掉整个回合（那会让 Claude 中途闭嘴）。

本模块**不 import 任何 SDK**：状态机与 HTTP 服务是纯标准库，
才能在没宿主的环境里单测（允许/拒绝/到期/连接断开/无会话/门控）。
"""

from __future__ import annotations

import hmac
import json
import os
import re
import select
import shlex
import socket
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from .adapters.codex import AGENT_CODEX
from .agent_intent import tool_input_digest
from .allowrules import SCOPE_ALWAYS, SCOPE_SESSION, AllowRules, rule_key
from .auto_review import REVIEW_MAX_COMMAND_CHARS
from .background import background_snapshot

# redact 只有一份，在 broadcast 里（A 批 A4：三条出口共用一套形状）。
# 审批自己不再长第二套——两套脱敏规则等于没有规则。
from .broadcast import redact
from .command_cards import unknown_actions_are_shell_noise
from .command_facts import path_safety_fact
from .command_types import SAFETY_RULES
from .commands import (
    ACTION_CLASS_IRREVERSIBLE,
    COMMAND_DISPLAY_MAX,
    CONCLUSION_ALLOW,
    CONCLUSION_UNSURE,
    CONCLUSIONS,
    INVALID_COMMAND,
    MAX_CARD_ACTIONS,
    TIER_EXTREME,
    TIER_RECOVERABLE,
    TIER_UNKNOWN,
    action_phrase,
    all_action_phrases,
    all_action_phrases_from_analysis,
    analyze_command,
    basename,
    card_action_split,
    card_action_split_from_analysis,
    card_lines,
    command_body_unknown,
    command_from_argv,
    command_length,
    conclusion_for,
    delete_targets,
    destroys_irreversible_state,
    fact_line,
    has_redirect,
    has_unreadable_code,
    is_delete_command,
    parse_uncertainty,
    path_is_under,
    severity_for_tier,
    simple_commands,
    translate,
    translate_segments,
)
from .dry_run import (
    git_clean_dry_run_flags as _git_clean_dry_run_flags,
)
from .dry_run import (
    is_git_clean_dry_run as _is_git_clean_dry_run,
)
from .events import AGENT_CLAUDE_CODE
from .hooksetup import atomic_write_json
from .input_guard import deny_stop_response
from .rules import l2_readonly_allowed, match_delete
from .sensitive_paths import ACCESS_WRITE
from .warncount import WarningCounter

# ── 来源 Agent 的显示名（2026-11-29 E 批）────────────────────────────────
# 卡片原来写死「Claude Code 请求执行」。接 Codex 的 hooks 之后
# （``codex_hook_relay.py``），同一个 ``/hook/permission`` 会收到别家 Agent
# 的请求——那时卡片还写着 Claude Code，就是**错的归因**：用户会以为
# 自己批准的是 Claude Code 的那一步。
#
# **认不出来的原样显示 id**：那个 id 确实在跑，印出来是事实；
# 编一个好看的名字才是猜。而猜错主语比印一串 id 危险得多
# （用户按"这是 Claude Code"去判断要不要放行）。
AGENT_DISPLAY_NAMES = {
    AGENT_CLAUDE_CODE: "Claude Code",
    AGENT_CODEX: "Codex",
}


def agent_display(agent: str) -> str:
    """agent id → 卡片上显示的名字。空值给「未知 Agent」而不是空串。"""
    text = str(agent or "").strip()
    return AGENT_DISPLAY_NAMES.get(text) or text or "未知 Agent"


_TOOL_ACTION_TITLES = {
    "Edit": "想修改文件",
    "Write": "想写入文件",
    "Read": "想读取文件",
    "NotebookEdit": "想修改笔记本",
    "Glob": "想查找文件",
    "Grep": "想搜索文件内容",
    "WebFetch": "想读取网页",
    "WebSearch": "想搜索网页",
    "Task": "想启动子任务",
    "Agent": "想启动子代理",
}


def tool_action_title(tool_name: str) -> str:
    """非 shell 工具的卡片标题；不再统一说“想执行”。"""
    return _TOOL_ACTION_TITLES.get(str(tool_name or "").strip(), "想调用工具")


def _tool_path(tool_input: dict[str, Any]) -> str:
    for key in ("file_path", "path", "notebook_path"):
        value = str(tool_input.get(key) or "").strip()
        if value:
            return value
    return ""


def _bounded_tool_preview(text: str, limit: int = 1600) -> str:
    value = str(text or "")
    if len(value) <= limit:
        return value
    return value[:limit] + "\n…（预览已截断）"


def tool_action_summary(tool_name: str, tool_input: dict[str, Any]) -> str:
    """非 shell 工具的一句话事实；只读输入，不执行、不猜测。"""
    name = str(tool_name or "").strip()
    data = tool_input if isinstance(tool_input, dict) else {}
    path = _tool_path(data)
    if name == "Edit":
        old = str(data.get("old_string") or "")
        new = str(data.get("new_string") or "")
        scope = "所有匹配项" if data.get("replace_all") is True else "一处旧文本"
        return f"修改文件 {path or '（路径未提供）'}：替换{scope}，旧内容 {len(old)} 字，新内容 {len(new)} 字"
    if name == "Write":
        content = str(data.get("content") or "")
        return f"写入文件 {path or '（路径未提供）'}：新内容 {len(content)} 字"
    if name in {"Read", "NotebookEdit"}:
        return f"{'读取' if name == 'Read' else '修改'}文件 {path or '（路径未提供）'}"
    if name in {"Glob", "Grep"}:
        pattern = str(data.get("pattern") or "").strip()
        return f"{'查找' if name == 'Glob' else '搜索'}文件：{pattern or '（未提供关键词）'}"
    if name in {"WebFetch", "WebSearch"}:
        target = str(data.get("url") or data.get("query") or "").strip()
        return f"{'读取网页' if name == 'WebFetch' else '搜索网页'}：{target or '（未提供目标）'}"
    return f"调用工具 {name or '（未提供名称）'}"


def tool_action_explanation(*, tool_name: str, tool_input: dict[str, Any],
                            agent: str, working_directory: str | None,
                            session_id: str = "",
                            timeout_seconds: float = 570.0) -> dict[str, str]:
    """文件/工具审核的专用说明；不走命令翻译，也不调用模型。"""
    who = agent_display(agent)
    data = tool_input if isinstance(tool_input, dict) else {}
    summary = tool_action_summary(tool_name, data)
    path = _tool_path(data)
    short_session = (session_id or "")[:8]
    where = working_directory or "工作目录未知"
    location = (f"会话 {short_session} 的工作目录：{where}"
                if short_session else f"工作目录：{where}")
    change_preview = ""
    if tool_name == "Edit":
        old = _bounded_tool_preview(str(data.get("old_string") or ""))
        new = _bounded_tool_preview(str(data.get("new_string") or ""))
        change_preview = f"旧内容（预览）：\n{old}\n\n新内容（预览）：\n{new}"
    elif tool_name == "Write":
        change_preview = "新内容（预览）：\n" + _bounded_tool_preview(str(data.get("content") or ""))
    return {
        "title": "这是什么",
        "tool_review": "yes",
        "what": f"{who} {summary}。",
        "verdict": "这是工具调用，不是 shell 命令。",
        "does": ("允许后只执行这一次文件改动；后续命令仍按各自权限处理。"
                 if tool_name in {"Edit", "Write", "NotebookEdit"}
                 else "允许后只执行这一次工具调用；后续操作仍按各自权限处理。"),
        "ask": "确认目标和改动范围后，再决定是否允许。",
        "timeout": (f"允许后 {who} 继续；拒绝则中止这次调用。"
                    f"{_minutes(timeout_seconds)}后仍无人决定，这条视为未决定，"
                    f"交还给 {who} 原本的确认流程，插件不代你判断。"),
        "location": location + (f"\n目标：{path}" if path else ""),
        "change_preview": change_preview,
        "note": "允许这一次不等于批量批准后续操作。",
    }


def build_tool_explain_html(explanation: dict[str, str]) -> str:
    """文件/工具说明卡；不出现“它想运行 / 未识别命令”。"""
    parts = [
        '<p class="verdict"><strong>这是工具调用，不是命令执行</strong></p>',
        f"<p>{_escape(explanation.get('what') or '')}</p>",
    ]
    for key, label in (("does", "会影响什么"), ("ask", "你需要确认")):
        value = str(explanation.get(key) or "").strip()
        if value:
            parts.append(f"<p><strong>{label}：</strong>{_escape(value)}</p>")
    preview = str(explanation.get("change_preview") or "").strip()
    if preview:
        parts.append(
            '<details><summary>改动预览</summary>'
            f'<pre class="cmd">{_escape(preview)}</pre></details>'
        )
    location = str(explanation.get("location") or "").strip()
    if location:
        parts.append(f'<p class="src">{_escape(location)}</p>')
    note = str(explanation.get("note") or "").strip()
    if note:
        parts.append(f"<p>{_escape(note)}</p>")
    return "<section>" + "".join(parts) + "</section>"


# 决策取值。只有用户点按钮、或 L2 在用户显式授权下自动放行，才能产生这两个值。
APPROVE_ALLOW = "allow"
APPROVE_DENY = "deny"
DECISIONS = (APPROVE_ALLOW, APPROVE_DENY)
#: Agent TUI 自己负责交互的工具，不由插件创建审批。精确匹配，避免模糊扩权。
PASSTHROUGH_TOOLS = frozenset({"AskUserQuestion"})
#: 计划审核必须由用户明确选择，不进入自动放行或允许规则。
PLAN_REVIEW_TOOL = "ExitPlanMode"
PLAN_OPTION_ACCEPT_EDITS = "accept_edits"
PLAN_OPTION_MANUAL = "manual"
PLAN_OPTION_DENY = "deny"
PLAN_OPTIONS = (PLAN_OPTION_ACCEPT_EDITS, PLAN_OPTION_MANUAL, PLAN_OPTION_DENY)


def is_user_interaction_tool(payload: Any) -> bool:
    """只识别明确的用户交互工具；返回 True 表示插件不作决定。"""
    if not isinstance(payload, dict):
        return False
    return str(payload.get("tool_name") or "").strip() in PASSTHROUGH_TOOLS


# decided_by 的取值。
DECIDED_BY_USER = "user"                # 用户点了 → 回填
DECIDED_BY_EXPIRED = "expired"          # 我们先到期 → **不回填、不记成拒绝**
DECIDED_BY_HOST_TIMEOUT = "host_timeout"  # 连接被宿主断开 → **不回填**
DECIDED_BY_TERMINAL = "terminal"      # Agent 终端 / 原生流程已处理 → 同步卡片
DECIDED_BY_AI = "ai"                    # L2 自动放行 → 回填，但必须可审计
DECIDED_BY_RULE = "rule"                  # 用户点过「始终允许/这件事里都允许」→ 回填
# 只出现在 kind="authorization" 的审计行上：那是"谁确认了授权"，
# 不是一次审批决定。决定类的 decided_by 永远只有上面几个值。
DECIDED_BY_AUTHORIZATION = "authorization"

# ── 显式授权（规格 §2 硬规则 2） ────────────────────────────────────────────
# ai_judgement / auto_decide 只能由用户写配置打开；但**光写配置还不够**——
# 首次开启前必须先让用户确认授权文案。确认记录写进审计（时间、范围、授权版本）。
# 插件没有任何方法能在运行期自行打开授权。

AUTHORIZATION_VERSION = 2
AUTH_SCOPE_ADVICE = "ai_judgement"
AUTH_SCOPE_AUTO = "auto_decide"
# B9：自动审查档是**第三个**授权范围，与 auto_decide 分开签。
# 分开的理由：它放行的东西比 auto_decide 宽（后者今天只覆盖只读白名单），
# 用户该能只签"给建议"、或"给建议 + 只读白名单自动放行"而**不**签模型审查。
AUTH_SCOPE_REVIEW = "auto_review"
# 最终回复云端解读独立签字；不能借用 ai_judgement / auto_review 的授权。
AUTH_SCOPE_FINAL_REPLY_CLOUD = "final_reply_cloud"
AUTH_SCOPES = (AUTH_SCOPE_ADVICE, AUTH_SCOPE_AUTO, AUTH_SCOPE_REVIEW,
               AUTH_SCOPE_FINAL_REPLY_CLOUD)

# 授权文案里关于 B9 的那一句。**必须含"分类可能出错、错误放行需你承担后果"**——
# 任务书的硬要求，测试逐句盯着。
AUTHORIZATION_REVIEW_TEXT = (
    "自动审查档会让模型只看「命令、工作目录、目标本地事实、本地规则档位」"
    "这四类信息后给出风险分类；只有它判「低风险且允许」时才会替你放行，"
    "其余一律仍然问你。模型分类可能出错，错误放行需你承担后果。"
)

AUTHORIZATION_FINAL_REPLY_TEXT = (
    "最终回复解读会把脱敏后的用户可见最终回复发送到你配置的模型端点，"
    "用于生成附加解读；如果你另外开启「完成播报使用最终回复摘要」，"
    "同一授权也允许生成替换完成文字与语音的简短摘要。"
    "不发送隐藏思维链、工具输出或审批数据。"
    "解读与摘要都可能出错，不能代替 Agent 原文，也不能证明任务仍在运行。"
)

AUTHORIZATION_TITLE = "同桌猫 · 授权确认"
# 授权文案。必须包含"模型判断可能出错"与"决定由你授权并承担后果"——
# 这是用户签字前该看到的话，测试逐句盯着。
# **全文人话**：原来这里写着"命中的 L0 规则"，那是内部词，
# 用户在签字这一刻不该去猜 L0 是什么（C5 同类缺陷）。
AUTHORIZATION_TEXT = (
    "开启后，插件会把「命令原文、工作目录、本地规则判定的结果、会话标识」"
    "交给你的配置里指定的模型，由它给出建议，"
    "或者在你授权的低风险动作上替你放行。"
)
AUTHORIZATION_HEADLINE = "模型判断可能出错，决定由你授权并承担后果"
AUTHORIZATION_FOOTER = (
    "插件不会在运行时自行开启以上任何一项；想关闭只需把配置改回 "
    "关闭 / 不自动决定。确认记录会写进审批审计（含时间、范围、授权版本）。"
)

HOOK_PATH = "/hook/permission"
SESSION_END_PATH = "/hook/session-end"
STOP_PATH = "/hook/stop"
INPUT_PRE_PATH = "/hook/input-guard/pre"
INPUT_SKILL_PATH = "/hook/input-guard/skill"
INPUT_POST_PATH = "/hook/input-guard/post"
INPUT_PROMPT_PATH = "/hook/input-guard/prompt"
INPUT_PATHS = frozenset({
    INPUT_PRE_PATH, INPUT_SKILL_PATH, INPUT_POST_PATH, INPUT_PROMPT_PATH,
})
INPUT_MAX_BODY_BYTES = 4 * 1024 * 1024
# 探活端点。中继转发之前先打这里；插件没起来时中继据此交还原生权限流程。
HEALTH_PATH = "/health"
MAX_BODY_BYTES = 256 * 1024
# 同时挂起的审批请求上限。每个请求占一个 handler 线程，而且会一直阻塞到
# 用户点按钮或到期（默认 570s）——不设上限的话，一个乱发的客户端就能
# 把线程吃光。超出的请求回 503，中继把它当"没有决定"交还原生流程。
MAX_INFLIGHT = 32
# 探活应答里的身份标识。**中继靠它确认"对面是自己这一版插件"**：
# 端口上住的可能是别的程序（A 批 A3：插件没启动时若其它进程占了 48921，
# 中继会把完整命令发给它，还会把它返回的任意内容转交 Claude Code）。
# 只答 "ok" 是不够的——那只能证明"有个 HTTP 服务在听"。
HEALTH_SERVICE = "agent_deskmate"
HEALTH_TOKEN = "deskmate-approval-v1"

# 默认到期时间。必须**明显小于** hooks.json 里的 hook timeout（600s），
# 否则我们还没到期宿主就先断了。留 30 秒余量。
DEFAULT_TIMEOUT_SECONDS = 570.0
# 到期后的记录保留多久，供 pending_list 事后查。
DEFAULT_RETENTION_SECONDS = 3600.0
# 审计记录的内存条数上限。超了就丢最旧的——内存不能无限涨。
AUDIT_MEMORY_LIMIT = 500
# 审计文件的落盘滚动阈值（字节）。审计行含已脱敏的命令摘要，只追加不轮转的
# 话长期运行会无限涨，所以按大小滚动：超了就把当前文件改名成 ``.1``
# （覆盖旧备份）再写新的。只留「当前 + 一个 .1」两份——和内存条数上限
# 同一个取舍：查不了那么远，磁盘也不能被日志吃光。
AUDIT_FILE_MAX_BYTES = 1024 * 1024   # 1 MB

# ── 三层门控（规格 §1） ────────────────────────────────────────────────────

AUTO_OFF = "off"
AUTO_LOW_RISK_ONLY = "low_risk_only"
AUTO_DECIDE_VALUES = (AUTO_OFF, AUTO_LOW_RISK_ONLY)

# ── 动作类别：不可恢复 vs 可恢复 ────────────────────────────────────────────
# 闸门的排除判据是**动作类别**，不是规则名（规格 §16.3 C3）。
#
# 为什么不能按规则名排：规则名会随规则库增删而变——C1 之后"删除类"很可能拆成
# disk_root / system_dir / shadow_copy 好几条。靠 `rule == "delete"` 排除，
# 就等于每加一条规则都得回来改一遍门控；漏改的那条，配上
# `auto_decide_max_severity = "critical"` 就被 L2 自动放行了。按类别排，
# 新规则只要声明自己"不可恢复"就自动继承排除，不需要有人记得改门控。
ACTION_CLASS_RECOVERABLE = "recoverable"      # 可恢复：删了重建得回来
# 不可恢复类。**定义在 commands.py**——allowrules 也要读它，而那个模块
# 不能 import 本模块（会成环）。放叶子模块两个消费方拿同一个值。
# 只列"不可恢复"这一类。**未判定时按可恢复算**——宁可漏，不可错杀，
# 与闸门"精度优先"同向；这也意味着将来新规则要显式声明自己不可恢复。
IRREVERSIBLE_CLASSES = frozenset({ACTION_CLASS_IRREVERSIBLE})
DEFAULT_ACTION_CLASS = ACTION_CLASS_RECOVERABLE

# 严重度阶梯。与 rules.py 的取值一致，这里只用来比大小。
SEVERITY_ORDER = {"info": 0, "notice": 1, "warn": 2, "critical": 3}
# B1/B2 的兜底档：归一化之后仍看不懂的命令、以及解析不出目标的删除，
# 一律落到 warn——"没见过的默认待定"，绝不进低风险。
SEVERITY_WARN = "warn"
SEVERITY_CRITICAL = "critical"

# **极高危档本身不可被自动放行**（规格 §3 表：极高危"任何配置不得自动放行"）。
# 这是独立于动作类别的第二道墙：万一将来某条规则忘了声明类别，
# severity=critical 也照样挡住。于是 auto_decide_max_severity 这个旋钮
# 最高只能开到 warn——开到 critical 会被压回 warn 并在启动日志里说明。
AUTO_DECIDE_MAX_SEVERITY_CEILING = "warn"
DEFAULT_MAX_SEVERITY = "notice"

# 风险判定用的默认档：L0 规则没命中就当低风险。
DEFAULT_RISK_SEVERITY = "notice"

# 审计里的规则名。**都是 Plain words，不许出现内部术语**——审计行会经
# audit_list 显示给用户看，`irreversible` / `action_class` 这种词上过
# A 批的禁用词清单，不能从后门绕回来。
RULE_DELETE = "delete"        # 删除类（rm / del / rmdir / git clean …）
RULE_DISCARD = "discard"      # 词典认得的不可恢复动作（git reset --hard …）
RULE_UNCLEAR = "unclear"      # 归一化之后仍看不懂这条命令

UNCERTAINTY_LABELS = {
    "invalid_command": "命令形状无效",
    "empty_command": "命令内容为空",
    "line_continuation": "续行没有完整收尾",
    "unclosed_quote": "引号没有闭合",
    "ansi_c_quote": "包含 ANSI-C 引号",
    "unclosed_substitution": "命令替换没有闭合",
    "unclosed_heredoc": "heredoc 没有闭合",
    "dangerous_assignment": "前导环境赋值会改变命令行为",
    "escaped_command": "命令名被转义拼接",
    "dynamic_command": "命令名由变量动态生成",
    "dynamic_eval": "包含动态 eval",
}


def uncertainty_text(reasons: tuple[str, ...] | list[str]) -> str:
    labels = [UNCERTAINTY_LABELS.get(str(reason), "解析不完整")
              for reason in reasons]
    return "；".join(dict.fromkeys(labels))


def _argv_of(tool_input: Any) -> tuple[str, ...] | None:
    """返回合法的 argv 结构；字符串命令或非法形状返回 None。"""
    if not isinstance(tool_input, dict):
        return None
    value = tool_input.get("command")
    if not isinstance(value, (list, tuple)):
        return None
    if not value or any(not isinstance(item, str) for item in value):
        return None
    return tuple(value)


def _command_of(tool_input: Any) -> str:
    """从 tool_input 里取命令原文。只认 ``command`` 一个键——不猜。

    **字符串与 argv 数组都认**（2026-11-29 E 批，真机探针抓到的）：

    Claude Code 的 ``Bash`` 工具入参是 ``{"command": "rm -rf build/"}``（字符串），
    而 Codex 的 shell 类工具是 ``{"command": ["rm","-rf","build/"]}``（argv 数组，
    上游 ``ShellToolCallParams.command: Vec<String>``）。

    老实现只认字符串，于是 Codex 过来的每一条命令这里都返回空串 →
    ``assess_risk`` 的 ``if tool_name == "Bash" and command`` 整个为假 →
    落到 ``DEFAULT_RISK_SEVERITY``（notice）/ 无规则 / ``recoverable``。
    **后果不是"分类粗了一点"**：用户授权过 ``auto_decide`` 时，
    ``rm -rf /`` 会被静默放行、一张卡都不弹。真机探针实录：
    ``rule="-" severity="notice" decided_by="ai"``。

    合法 argv 走 ``command_from_argv`` 的无损内部表示；展示用的平台渲染只在
    ``_command_text`` / ``_full_command`` 那一层，不能反过来送进分类器。
    """
    if not isinstance(tool_input, dict):
        return ""
    argv = _argv_of(tool_input)
    if argv is not None:
        return command_from_argv(argv)
    return _command_text(tool_input.get("command"), platform="posix")


def _class_for_tier(tier: str) -> str:
    """目标档位 → 动作类别。只有极高危显式声明"不可恢复"，
    其余按可恢复算（与"未判定时按可恢复"同一理由：宁可漏，不可错杀）。"""
    return (ACTION_CLASS_IRREVERSIBLE if tier == TIER_EXTREME
            else DEFAULT_ACTION_CLASS)


@dataclass(frozen=True)
class Classification:
    severity: str
    rule: str
    action_class: str
    tier: str
    analysis: Any


def _with_safety(result: Classification, analysis: Any) -> Classification:
    """把非删除安全事实合并进分类；复合命令取最坏结论。"""
    findings = [fact for fact in analysis.actions if fact.safety_rule]
    if not findings:
        return result
    worst = max(findings, key=lambda fact: SEVERITY_ORDER.get(fact.safety_severity, 0))
    severity = str(worst.safety_severity or result.severity)
    if (SEVERITY_ORDER.get(severity, 0) > SEVERITY_ORDER.get(result.severity, 0)
            or (severity == result.severity and severity != SEVERITY_CRITICAL)):
        action_class = (ACTION_CLASS_IRREVERSIBLE
                        if severity == SEVERITY_CRITICAL else result.action_class)
        return Classification(severity, str(worst.safety_rule), action_class,
                              result.tier, analysis)
    return result


def classify_command(command: str, working_directory: str | None,
                     analysis: Any | None = None,
                     argv: tuple[str, ...] | list[str] | None = None) -> Classification:
    """一条 Bash 命令的完整判定，连同统一事实快照一起返回。

    ``argv`` 存在时先消费原始参数结构，再生成无损的内部表示；展示用的
    Windows 命令行不参与分类，避免反斜杠被 POSIX 词法器当转义。
    """
    if argv is not None:
        command = command_from_argv(argv)
    analysis = analysis or analyze_command(command, working_directory)
    uncertain = not analysis.certain
    if analysis.has_delete:
        tier = analysis.tier
        action_class = _class_for_tier(tier)
        if action_class != ACTION_CLASS_IRREVERSIBLE \
                and destroys_irreversible_state(command):
            action_class = ACTION_CLASS_IRREVERSIBLE
        rule = (RULE_DISCARD
                if any(fact.known and fact.irreversible
                       for fact in analysis.discard_actions)
                else RULE_DELETE)
        result = Classification(severity_for_tier(tier), rule, action_class,
                                tier, analysis)
        return _with_safety(result, analysis)

    if any(fact.known and fact.irreversible
           for fact in analysis.discard_actions):
        tier = analysis.tier
        result = Classification(severity_for_tier(tier), RULE_DISCARD,
                                _class_for_tier(tier), tier, analysis)
        return _with_safety(result, analysis)

    if uncertain or command_body_unknown(command) or has_unreadable_code(command):
        # 纯 shell 关键字/内建在卡片侧已是噪音，分类层不能再用另一套口径
        # 把它报成 unclear/warn。真正未知动作仍有事实，不会被放行。
        if (not uncertain and not has_unreadable_code(command)
                and unknown_actions_are_shell_noise(analysis)):
            result = Classification(DEFAULT_RISK_SEVERITY, "", DEFAULT_ACTION_CLASS,
                                    TIER_UNKNOWN, analysis)
        else:
            result = Classification(SEVERITY_WARN, RULE_UNCLEAR,
                                    DEFAULT_ACTION_CLASS, TIER_UNKNOWN, analysis)
        return _with_safety(result, analysis)
    result = Classification(DEFAULT_RISK_SEVERITY, "", DEFAULT_ACTION_CLASS,
                            TIER_UNKNOWN, analysis)
    return _with_safety(result, analysis)


def _classify(command: str, working_directory: str | None
              ) -> tuple[str, str, str, str]:
    """兼容旧调用方：返回 ``(severity, rule, action_class, tier)``。"""
    result = classify_command(command, working_directory)
    return result.severity, result.rule, result.action_class, result.tier


def _file_path_of(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return ""
    value = tool_input.get("file_path")
    return value if isinstance(value, str) else ""


def classify_tool_input(tool_name: str, tool_input: Any,
                        working_directory: str | None = None,
                        argv: tuple[str, ...] | list[str] | None = None) -> Classification:
    """命令与 Write/Edit 共用的唯一风险入口。"""
    command = _command_of(tool_input)
    if command:
        return classify_command(command, working_directory, argv=argv)
    default = Classification(DEFAULT_RISK_SEVERITY, "", DEFAULT_ACTION_CLASS,
                             TIER_UNKNOWN, None)
    if str(tool_name or "").lower() not in {"write", "edit", "notebookedit"}:
        return default
    fact = path_safety_fact(_file_path_of(tool_input), ACCESS_WRITE)
    if fact is None:
        return default
    severity = str(fact.safety_severity or DEFAULT_RISK_SEVERITY)
    action_class = (ACTION_CLASS_IRREVERSIBLE
                    if severity == SEVERITY_CRITICAL else DEFAULT_ACTION_CLASS)
    return Classification(severity, str(fact.safety_rule), action_class,
                          TIER_UNKNOWN, None)


def assess_risk(tool_name: str, tool_input: Any,
                working_directory: str | None = None) -> tuple[str, str, str]:
    """评估一次工具调用。纯函数，不接模型。

    返回 ``(severity, rule, action_class)``。档位另由 ``assess_tier`` 取——
    两者同一份判定，只是视图不同，不会打架。

    ``action_class`` 是**独立于规则名**的一维：规则名会随规则库变，类别不会。
    门控只认类别与极高危档，所以新规则只要声明自己不可恢复就自动继承排除，
    不需要有人记得改门控（规格 §16.3 C3）。

    刻意不看 ``tool_input`` 里除命令以外的字段：猜动作是归因错的高发区。

    **门是 ``command`` 在不在，不是工具名**（2026-11-29 E 批）：

    老写法 ``if tool_name == "Bash" and command`` 有两处会漏。
    ① ``_command_of`` 只认字符串时，旧版/别家 argv 数组会让它整个为假；
    ② 就算①修好了，工具名那半句仍是第二处漏——上游把 shell 类工具的
    hook 名从 ``Bash`` 改成别的（或我们接第三家 Agent）时，
    这里会**静默**退回 notice，而 notice 在 ``auto_decide`` 授权下是被放行的那一档。

    shell 类工具仍只看 ``command``，不靠工具名猜动作。Write / Edit /
    NotebookEdit 是明确例外：只按 ``file_path`` 做写路径敏感分类，其他字段
    不参与风险判定；Read / Grep 等非写入工具保持 DEFAULT。
    """
    classified = classify_tool_input(tool_name, tool_input, working_directory)
    return classified.severity, classified.rule, classified.action_class


def assess_tier(tool_name: str, tool_input: Any,
                working_directory: str | None = None) -> str:
    """这次请求的**目标档位**。闸门与警示计数共用它（B2）。

    不是删除、也不是词典认得的不可恢复动作时返回 ``TIER_UNKNOWN``——
    那种请求根本不亮红条，给它一个具体档位只会让计数键无意义地散开。

    门与 ``assess_risk`` 同口径：看 ``command`` 在不在，不看工具名。
    两处门不一致的话，会出现"严重度是 critical 而档位是 unknown"这种
    自相矛盾的组合，而警示计数与闸门各信一边。
    """
    return classify_tool_input(tool_name, tool_input, working_directory).tier


def _rule_may_allow(record: Any) -> bool:
    """规则放行的**第二道墙**：现算的严重度 / 目标档位 / 规则类别都还得是低的那一档。

    ``allowrules.rule_key`` 里那道墙问的是"这条命令够不够格**建**规则"；
    这道问的是"现在这条请求够不够格**放行**"。两道故意不共用判据：
    键是**当时**按当时那条命令算的，而命中是**以后**的事，中间只要有一环
    漂移（分类改了、词典加了新词、档位算法换了），只有一道墙就会跟着漂。
    B0 原则 6 说的是同一件事——不靠上游自觉，靠结构限制。

    2026-11-28 A 修复加上。原来这条路通篇不看严重度，于是
    「始终允许」可以把一条 critical 也放掉。
    """
    if SEVERITY_ORDER.get(getattr(record, "severity", ""), 99) \
            >= SEVERITY_ORDER["critical"]:
        return False
    if getattr(record, "risk_tier", "") == TIER_EXTREME:
        return False
    if getattr(record, "rule", "") == RULE_DISCARD:
        return False
    if getattr(record, "rule", "") in SAFETY_RULES:
        return False
    return True


def _command_of_record(record: Any) -> str:
    """从挂起的审批记录里取命令原文。取不到就空串（→ 不进白名单）。"""
    request = getattr(record, "request", None)
    return str(getattr(request, "full_command", "") or "")


def request_has_command(request: Any) -> bool:
    """这条审批是否真的是 shell 命令请求。

    ``build_request`` 会精确设置 ``has_command``；兼容旧测试/手工构造的
    ``ApprovalRequest`` 时，再认工具名与非空 ``full_command``，避免把 Bash
    误判成文件工具。
    """
    if bool(getattr(request, "has_command", False)):
        return True
    if str(getattr(request, "full_command", "") or "").strip():
        return True
    return str(getattr(request, "tool_name", "") or "").strip() in {
        "Bash", "bash", "shell", "Shell", "run_command", "execute_command",
    }


def local_facts_for(record: Any) -> str:
    """B10 第 3 类输入：**目标本地事实**，一行给人也給模型看的话。

    只收四样：存不存在 / 是文件还是目录 / 多大 / 在不在工作目录里。
    **不看内容**（那可能是一整份源码或一份密钥），也**不读 git**
    （一次子进程调用换来一句"被跟踪/没被跟踪"，代价与注入面都不值）。

    全部来自本机文件系统，一次 ``stat`` 而已；拿不到就说"说不清"——
    事实说不清的时候编一条，比没有更坏。
    """
    request = getattr(record, "request", None)
    command = str(getattr(request, "full_command", "") or "")
    cwd = str(getattr(request, "working_directory", "") or "")
    targets = delete_targets(command)
    if not targets:
        return "（没有可检查的路径目标）"
    bits: list[str] = []
    for target in targets[:3]:
        path = Path(target)
        if not path.is_absolute() and cwd:
            path = Path(cwd) / path
        if not path.exists():
            bits.append(f"{target}：不存在")
            continue
        try:
            size = path.stat().st_size
        except OSError:
            bits.append(f"{target}：存在，大小说不清")
            continue
        kind = "目录" if path.is_dir() else "文件"
        inside = ""
        if cwd:
            inside = "，在当前目录内" if _is_under(path, cwd) else "，在当前目录外"
        bits.append(f"{target}：{kind}，约 {size} 字节{inside}")
    return "；".join(bits)


def _is_under(path: Path, root: str) -> bool:
    """路径是否在 root 之内。**转交 commands.path_is_under**（2026-11-26）。

    原来这里自己写了一份 ``Path.resolve()`` 版。两个问题：

    1. ``resolve()`` 对**相对路径按进程当前目录**解，而 N.E.K.O 的进程目录
       与会话工作目录没有关系——于是每条相对路径的删除，卡片都说
       "在当前目录外"；
    2. 更根本的：闸门（``commands._under``）与卡片这里是**两份判据**，
       而同一条命令两个答案，用户只能不信其中一边。

    现在只有 ``commands.path_is_under`` 一份。改 containment 改那里。
    """
    return path_is_under(str(path), root)


def effective_max_severity(configured: str) -> str:
    """把配置里的 L2 阈值夹到合法上限。纯函数，便于单测。

    极高危档不可被自动放行（规格 §3），所以阈值开到 ``critical`` 是没有意义的——
    它要么是用户没理解这个旋钮管什么，要么是想绕过极高危墙。压回 ``warn``
    并让调用方打日志，比默默接受一个"看起来开了其实开不动"的配置好。
    """
    wanted = str(configured or "").strip().lower()
    if wanted not in SEVERITY_ORDER:
        return DEFAULT_MAX_SEVERITY
    if SEVERITY_ORDER[wanted] > SEVERITY_ORDER[AUTO_DECIDE_MAX_SEVERITY_CEILING]:
        return AUTO_DECIDE_MAX_SEVERITY_CEILING
    return wanted


def auto_decide_gate(*, severity: str, ai_judgement: bool,
                     has_key: bool, auto_decide: str,
                     max_severity: str,
                     authorized_scopes: tuple[str, ...] = (),
                     action_class: str = DEFAULT_ACTION_CLASS,
                     readonly: bool = False) -> tuple[bool, str]:
    """L2 门控。返回 ``(是否放行, 原因)``。纯函数，便于单测。

    六条全中才放行，缺任何一条都给出**具体原因**——原因要能写进审计，
    不能只回一个 False 让人猜。授权检查排在 ai_judgement 之后、key 之前：
    配置说"要开"只是意愿，用户在授权入口签了字才算数。

    排除判据按**动作类别**与**极高危档**，不按规则名（规格 §16.3 C3）：
    规则名会随规则库增删而变，靠它排除就意味着每加一条规则都得回来改门控。
    所以这个函数**刻意不收 ``rule`` 参数**——收了就会有人顺着它写规则名判断。
    ``readonly`` 收的是一个**已算好的事实**（``rules.l2_readonly_allowed``
    的结果），不是命令字符串：解析留在 rules 里单测，门控只消费结论。

    ``readonly`` 默认 False（**不批**）：B2 之后删除类会按目标分档，
    `rm -rf build/` 落在可恢复档、阈值之内，没有这道白名单它就会被自动放行。
    默认不批意味着将来哪个调用点忘了算这个事实，L2 静默不生效——
    那是安全的失败方向。
    """
    if auto_decide != AUTO_LOW_RISK_ONLY:
        return False, f"auto_decide={auto_decide!r} 未开启"
    if not ai_judgement:
        # 不能跳级：没开 L1 就没有解释能力，此时的自动决定是黑箱代办。
        return False, "ai_judgement 未开启（L2 必须建立在 L1 之上）"
    if AUTH_SCOPE_ADVICE not in authorized_scopes:
        return False, "未确认 ai_judgement 授权（见 approval_authorize）"
    if AUTH_SCOPE_AUTO not in authorized_scopes:
        return False, "未确认 auto_decide 授权（见 approval_authorize）"
    if not has_key:
        return False, "未配置 api_key（没 key 不判断）"
    # 第一道墙：动作类别。不可恢复的一律排除，阈值开到顶也一样。
    if action_class in IRREVERSIBLE_CLASSES:
        return False, f"{action_class} 类动作永不进入 L2（无论阈值怎么设）"
    # 第二道墙：极高危档。独立于类别，防将来某条规则忘了声明类别。
    if SEVERITY_ORDER.get(severity, 99) >= SEVERITY_ORDER["critical"]:
        return False, f"风险 {severity} 属极高危档，任何配置不得自动放行"
    if SEVERITY_ORDER.get(severity, 99) > SEVERITY_ORDER.get(max_severity, 0):
        return False, f"风险 {severity} 超过阈值 {max_severity}，回落为 L1"
    # 第三道墙：只读白名单（B2）。可恢复 + 阈值之内也未必能自动放行——
    # 代办范围必须收敛到"看了不会出事"的命令。
    if not readonly:
        return False, "不在 L2 只读白名单内，回落为 L1"
    return True, "L2 门控通过"


def auto_review_gate(*, severity: str, rule: str, risk_tier: str,
                     enabled: bool, authorized_scopes: tuple[str, ...] = (),
                     command: str = "", action_class: str = DEFAULT_ACTION_CLASS,
                     uncertainty_reasons: tuple[str, ...] = (),
                     ) -> tuple[bool, str]:
    """B9：值得**去问模型一次**的本地门槛。过了才发起审查。

    与 ``auto_decide_gate`` 是两道不同的墙，别合起来：

    - ``auto_decide_gate`` 是"本地事实自己就够放行"（只读白名单），
      所以它要求 ``readonly``；
    - 这道是"本地说不准，让模型补一只眼"，所以**不要求白名单**——
      否则 B9 永远只会覆盖 `ls` 这类已经放行了的东西，白做。

    但本地仍然留着五道否决权（B0 原则 6：模型可能错误放权，
    不靠模型自觉，靠结构限制）：

    1. 没开 / 没签字 → 不问；
    2. critical 严重度 → 不问（极高危档任何配置不得自动放行）；
    3. 极高危档位 → 不问（工作区外 / 家目录 / 盘根 / 系统目录 / 目标不可解析）；
    4. 词典认得的不可恢复动作（``discard``，如 ``git reset --hard``）→ 不问。
       这一类本地已经知道"找不回来"，让模型一句话就放行不合理。
    5. 删除类不是可恢复档 → 不问。``warn/normal`` 删除仍然可能删掉源码或
       既有数据，不能靠模型一句 low+allow 就替用户放行。
    6. **命令超过 ``REVIEW_MAX_COMMAND_CHARS`` 字 → 不问**（2026-11-28，深审 E 条）。
       prompt 里命令是头尾各 200 字、中间省略；超过 400 字，中间那段模型
       一个字都没见过，而那正是塞 ``git push -f`` / ``chmod`` / ``schtasks``
       的位置。本地只判删除目标与词典项，中间漏过，它判 low+allow 就放行。

    过了这道门也只意味着"可以问"，**最终放行与否由模型那一侧的
    合法组合表决定**（``auto_review.parse_review``），且只有 ``low+allow`` 放行。

    ``command`` 不传就不做长度判断——调用方只有审批网关一处，它一直传。
    """
    if not enabled:
        return False, "自动审查档未开启"
    if AUTH_SCOPE_REVIEW not in authorized_scopes:
        return False, "未确认 auto_review 授权（见 approval_authorize）"
    if uncertainty_reasons or (command and parse_uncertainty(command)):
        return False, "命令解析不确定，不送自动审查"
    if action_class in IRREVERSIBLE_CLASSES:
        return False, "不可恢复动作不进自动审查"
    if SEVERITY_ORDER.get(severity, 99) >= SEVERITY_ORDER["critical"]:
        return False, f"风险 {severity} 属极高危档，任何配置不得自动放行"
    if risk_tier == TIER_EXTREME:
        return False, "目标属极高危档位，任何配置不得自动放行"
    if rule == RULE_DISCARD:
        return False, "词典已认定它不可恢复，不让模型一句话放行"
    if rule == RULE_DELETE or is_delete_command(command):
        if risk_tier != TIER_RECOVERABLE:
            return False, "删除类仅可恢复档可进自动审查，其余必须人工确认"
    if rule in SAFETY_RULES:
        return False, "敏感或系统安全动作不进自动审查"
    # 长度按**原文**算，不能走 command_length 的折叠空白口径：换行是 shell
    # 语义，折叠后长度变短，等于让模型只看到半条命令就放行。
    length = len(str(command or "").strip())
    if length > REVIEW_MAX_COMMAND_CHARS:
        return False, (f"命令 {length} 字超过自动审查上限 "
                       f"{REVIEW_MAX_COMMAND_CHARS} 字，中间段模型看不见")
    return True, "自动审查档门控通过"


def auto_allow_notice(*, tool_name: str, command: str, reason: str,
                      rule: str = "") -> str:
    """自动放行的通知。**固定三行，不加第四行**（P2，真机验收后重写）。

        已自动放行（低风险）
        它要执行：<命令>        ← 删除类写「它要删除：<目标>」
        理由：<一句，来自模型>

    为什么是这个形状：真机原文把模型名、授权版本、三重括号全挤进一行，
    主信息（到底放了什么）被埋在最里面，读起来像机制说明而不是一件事。
    用户在这一刻要回答的是"它干了什么、凭什么"，不是"这是哪一版授权"。

    **不进这里的东西**（全部只进审计，``audit_list`` 看得见）：
    模型名、授权版本、「模型建议 / 让模型先审一次」这类机制说明、
    以及怎么把它关掉。通知只留人做判断需要的那三行——
    多一行都是把最该被看见的那行往下推。

    **全文不许出现内部词**：``L2`` / ``auto_review`` / ``auto_decide`` /
    ``ai_judgement`` 一个都不许（P3）。用户不知道那些是什么。
    """
    text = " ".join(str(command or "").split())
    if not text:
        text = str(tool_name or "").strip() or "某个工具"
    if rule == RULE_DELETE or match_delete(text):
        targets = delete_targets(text)
        what = f"它要删除：{targets[0]}" if targets else f"它要删除：{text}"
    else:
        what = f"它要执行：{text}"
    return (f"已自动放行（低风险）\n"
            f"{what}\n"
            f"理由：{str(reason or '').strip() or '模型未给理由'}")


def auto_allow_setting_line(*, enabled: bool) -> str:
    """设置页常驻那一行：自动放行开着没有、怎么关（P2）。

    **只在这里说一次**：通知里再说一遍"可关闭"就是每件事都提醒一遍，
    而那正是用户被训练成无视提示的路径。放「这是什么」与首启日志各一处，
    notification 里没有。
    """
    return "自动放行：已开启（可关闭）" if enabled else "自动放行：未开启"


def advice_state(*, ai_judgement: bool, has_key: bool, backend_ready: bool,
                 authorized: bool = True) -> str:
    """卡片上"建议"那块显示成什么样。四种状态，都不许假装成功。

    ``authorized`` 单独一档：配置开了但用户没签字时，卡片必须说"未确认授权"，
    不能显示成"没有 key"——那是两件事，混起来用户不知道该去哪补。
    """
    if not ai_judgement:
        return ADVICE_STATE_FALLBACK
    if not authorized:
        return "unauthorized"
    if not has_key:
        return "no_key"
    if not backend_ready:
        return "pending_backend"
    return ADVICE_STATE_READY


ADVICE_TEXT = {
    # 全部是**陈述句**：只说现在是什么状态，不指挥用户去配什么。
    # 规格 §16.1「覆盖 §12.1」三条硬要求：
    #   1. 严禁「填写 API key 即可…」这类索取式文案；
    #   2. 不准暗示零 key 时闸门不工作——安全兜底与模型无关；
    #   3. 不许把配置键名（ai_judgement）或内部入口名（approval_authorize）
    #      泄到用户界面，用户不知道那是什么（这是 698d4a9 的 C5 缺陷）。
    "disabled": "当前只做提醒，未接入模型。安全兜底与模型无关。",
    "unauthorized": "尚未确认授权，暂不给出建议。安全兜底与模型无关。",
    "no_key": "当前只做提醒，未接入模型。安全兜底与模型无关。",
    "pending_backend": "当前只做提醒，模型能力尚未接入。安全兜底与模型无关。",
}

# ── 卡片侧「建议块」的唯一词表 ────────────────────────────────────────────
# **只有本模块拥有这套名字。** model_advice.py 里的 STATE_* 是"调用结果码"
# （ok / timeout / auth_failed…），那是模型客户端自己的事；两套词曾经有重叠
# 又不完全重叠（no_key / disabled / unauthorized 撞名，其余不撞），结果
# _advice_for_card 把调用结果码当成展示状态直接传进 build_card_html，
# 模型一成功就 ADVICE_TEXT["ok"] → KeyError → 整张卡片崩掉（真机实测）。
#
# 修法不是"让卡片多认一个 ok"——那只会把词表改大，下一个人再加第三种。
# 修法是：展示状态只在这里定义，_advice_for_card 是唯一的翻译点，
# 并且它翻译出来的东西必须落在这三个名字里，否则按未知处理。
ADVICE_STATE_READY = "ready"
# 未知状态的兜底文案。取 disabled：它是一句纯粹的"现在没有建议"，
# 不指向任何需要用户去补的动作，也不会暗示闸门不工作。
ADVICE_STATE_FALLBACK = "disabled"
# 合法的展示状态集合。_advice_for_card 与 build_card_html 都拿它自检。
# **必须含 ADVICE_STATE_READY**：ready 态不渲染 ADVICE_TEXT 里的句子，
# 它渲染「建议 + 理由 + 依据」三行，所以它不在 ADVICE_TEXT 的键里——
# 只拿 ADVICE_TEXT 的键当合法集合，就会把 ready 误判成未知状态，
# 模型成功给出建议时反而降级成"没有建议"（写这一段时真犯过，被测试抓住）。
ADVICE_STATES = frozenset(ADVICE_TEXT) | {ADVICE_STATE_READY}


def advice_text(state: str) -> str:
    """取某个展示状态对应的文案；**未知状态不抛异常**。

    建议是锦上添花，卡片是核心功能。建议出任何问题都不能让卡片不出现——
    所以这里永远有值可返回，调用方不需要 try。
    """
    return ADVICE_TEXT.get(state, ADVICE_TEXT[ADVICE_STATE_FALLBACK])


def is_known_advice_state(state: Any) -> bool:
    return state in ADVICE_STATES


# 模型建议与风险档冲突时，写进审计的那句话。
ADVICE_CONFLICT_NOTE = "模型建议与风险档冲突，已按无法判断呈现"


def safe_conclusion(suggestion: str, *, risk: str,
                    action_class: str, rule: str = "") -> tuple[str, str]:
    """把模型的建议收拢到安全区间。返回 ``(结论, 冲突说明)``。

    **critical / 不可恢复的请求永不显示「建议允许」**（规格 §2 硬规则 3）：
    模型硬说 allow 也降级成「无法判断」。理由很直白——这类动作一旦放行
    就没有第二次机会，而模型会错；一个没有依据的"建议允许"会替用户
    把最不该省的那一步省掉。

    注意它**只压 allow**：模型说 deny 时照样显示"建议拒绝"，说 unsure
    时照样显示"无法判断"。这是单向阀门，不是把建议整条关掉。

    放在这个模块而不是 model_advice：判据（风险档、动作类别）在这边，
    而建议客户端不该知道规则库怎么分级。
    """
    conclusion = conclusion_for(suggestion)
    high_risk = (action_class in IRREVERSIBLE_CLASSES
                 or rule == RULE_DISCARD
                 or SEVERITY_ORDER.get(risk, 0) >= SEVERITY_ORDER["critical"])
    if high_risk and conclusion == CONCLUSION_ALLOW:
        return CONCLUSION_UNSURE, ADVICE_CONFLICT_NOTE
    return conclusion, ""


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


class PendingApproval:
    """一条审批记录。

    ``decided_by`` 为 None 表示还没决定（pending）；有值表示已了结。
    了结不等于删除——记录按 ``retention_seconds`` 保留，供事后查。

    ``auto`` 为 True 表示这条是 L2 在用户授权下自动放行的：它**不该弹卡片**
    （自动放行还要人点就失去意义），只要一条 blind 通知 + 一条审计。
    """

    def __init__(self, request: ApprovalRequest) -> None:
        self.request = request
        self.event = threading.Event()
        self.decision: str | None = None       # allow / deny，仅用户或 L2 能填
        self.decided_by: str | None = None
        #: 计划审核选项；普通审批为空。
        self.decision_option: str = ""
        self.permission_mode: str = ""
        self.card_id: str | None = None
        self.card_announced = False
        # 风险、规则命中与**动作类别**：建请求时就由 L0 定好。
        # 类别是独立于规则名的一维，门控与红条都只认它（规格 §16.3 C3）。
        self.severity: str = DEFAULT_RISK_SEVERITY
        self.rule: str = ""
        self.action_class: str = DEFAULT_ACTION_CLASS
        # **目标档位**（B2）：recoverable / normal / extreme / unknown。
        # severity 与 action_class 都由它推出来，但推不回去——normal 与 unknown
        # 都落 warn/recoverable，红字计数却要分开算，所以单独存一份。
        self.risk_tier: str = TIER_UNKNOWN
        # L2 决定时填。
        self.judge_model: str = ""
        self.judge_reason: str = ""
        # B9：自动审查档判出的风险档（low / medium / high）。
        # 空 = 这条路没走过。审计要能看出"凭什么放行的"——
        # 只写"模型说允许"不够，得写它判的是哪一档。
        self.review_risk: str = ""
        # 生效中的授权（"v1:ai_judgement,auto_decide by=user"）——L2 审计要能
        # 追溯到"是谁授权的"，不能只写"AI 决定的"。
        self.authorization: str = ""
        # 同一件事的**人话版**，给卡片与通知用。审计要精确到配置键名，
        # 用户屏幕上不能出现键名（C5 同类缺陷）——两个字段各管一头，
        # 谁也不许替谁说话。
        self.authorization_card: str = ""
        # L2 自动放行标记 + 通知是否已发。
        self.auto = False
        self.auto_announced = False
        # B9/P1：**正在等审查结果**。这期间不建卡片——建了就得带
        # 「允许 / 拒绝」两个按钮，而结果可能是自动放行，那一屏按钮
        # 等于请用户点一个已经决定完的动作（真机实测到的竞态：
        # 建卡 tick 1s vs 审查 1-2s，卡先弹出来）。
        # 审查结束（无论放行还是转人工）都会清掉它。
        self.reviewing = False
        # 已经进内存的审计行。投递失败时要把它改成最终状态（见 note_host_timeout）。
        self.audit_entry: AuditRecord | None = None
        # 这一条拿到的模型建议。**只给「这是什么」卡用**——主卡只显示结论行，
        # 理由与依据按规格 P3 折叠进解释卡，不让它们干扰扫读。
        self.advice: dict[str, str] = {}
        # 「这是什么」说明卡的 id。它是**追加**的一条新消息，不占审批卡
        # （2026-11-22 真机反馈：原来解释卡替换审批卡，按钮全没了）。
        # 记下 id 是为了重复点时更新同一张，而不是越点越多。
        self.explain_card_id: str | None = None
        # 统一命令事实快照；分类、卡片、Hub 与解释复核共用，不重复解析。
        self.analysis: Any | None = None
        #: 检查时唯一目标不存在。只用于展示，不改变风险档位与门控。
        self.target_missing: bool = False

    @property
    def uncertain(self) -> bool:
        return self.analysis is not None and not self.analysis.certain

    @property
    def uncertainty_reasons(self) -> tuple[str, ...]:
        return tuple(getattr(self.analysis, "reasons", ()) or ())

    @property
    def key(self) -> tuple[str, str]:
        return (self.request.session_id, self.request.request_id)

    def is_pending(self) -> bool:
        return self.decided_by is None

    def settled(self) -> bool:
        return self.decided_by is not None

    def needs_card(self) -> bool:
        """该建卡片吗。**审查结果出来之前不算**（P1）。"""
        return self.card_id is None and not self.settled() and not self.auto and not self.reviewing

    def needs_announce(self) -> bool:
        return self.card_id is not None and self.settled() and not self.card_announced

    def as_dict(self) -> dict[str, Any]:
        """pending_list 的一行。"""
        return {
            "request_id": self.request.request_id,
            "session_id": self.request.session_id,
            # agent 一并给出：轮询循环要拿 (agent, session) 去匹配进度状态机的
            # 会话桶（桶键必须带 agent，否则两个 Agent 撞同一个 session id 会互相
            # 污染）。放在这里而不是让调用方硬编 "claude-code"——那是一条看不见的
            # 耦合，中继哪天按来源分流就断了。
            "agent": self.request.agent,
            "tool_use_id": self.request.tool_use_id,
            # P1c：这一条最终**工具没有跑**吗。到期没人点、回填被断开 =
            # 我们没把"允许"送出去，宿主回退到它自己的原生权限流程；
            # 用户点拒绝 = 明确不让跑。两种情况工具都没跑，紧随其后那条
            # tool_result is_error 是**我们自己造成的**，不该记成 Agent 故障
            # （2026-11-24 真机：三条「出事了」全是这么来的）。
            # 允许（用户点 / L2 自动放行）之后工具真的跑了，它的失败是真实失败。
            "tool_did_not_run": (
                self.decided_by in (DECIDED_BY_EXPIRED, DECIDED_BY_HOST_TIMEOUT)
                or self.decision == APPROVE_DENY),
            "tool_name": self.request.tool_name,
            "tool_summary": self.request.tool_summary,
            "plan": self.request.plan,
            "decision_option": self.decision_option,
            "actions": ([action_phrase(fact) for fact in self.analysis.actions
                         if fact.known] if self.analysis is not None else []),
            # **完整命令**的字数，不是摘要的字数（2026-11-28 B 条）。
            # HUD 那个一键放行面只显示前 ``COMMAND_DISPLAY_MAX`` 字，
            # 不告诉用户"你没看全"就是请他在信息不全的情况下点"允许"。
            # 与卡片、播报共用 ``commands.command_length``——同一个数字。
            "command_length": command_length(self.request.full_command),
            "working_directory": self.request.working_directory,
            "created_at": self.request.received_at,
            "created_time": _iso(self.request.received_at),
            "state": "pending" if self.is_pending() else "settled",
            "risk": self.severity,
            "rule": self.rule,
            "action_class": self.action_class,
            "uncertain": self.uncertain,
            "uncertainty_reasons": list(self.uncertainty_reasons),
            "target_missing": self.target_missing,
            "dry_run": _is_git_clean_dry_run(self.request.full_command, self.analysis),
            "opaque_target": _target_is_opaque(self.analysis),
            "decision": self.decision,
            "decided_by": self.decided_by,
            "auto": self.auto,
        }


def _clip(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


_INVALID_COMMAND = INVALID_COMMAND


def _command_text(value: Any, *, platform: str | None = None) -> str:
    """命令字段的保真表示：字符串原样，argv 逐参数安全引用。

    分类与展示**故意分开**：分类先把 argv 无损规范化成 POSIX 引号形式，
    避免 Windows 反斜杠被 ``shlex`` 当转义；用户看到的文本则按运行平台
    渲染，Windows 用 ``list2cmdline``，POSIX 用 ``shlex.join``。

    非法形状返回一个带 ``$`` 的哨兵，让统一的 ``parse_uncertainty``
    把它判为不确定命令，而不是静默退化成 notice 后自动放行。
    """
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        if not value or any(not isinstance(item, str) for item in value):
            return _INVALID_COMMAND
        argv = list(value)
        renderer = subprocess.list2cmdline if (platform or os.name) == "nt" \
            else shlex.join
        return renderer(argv)
    if value is None:
        return ""
    return _INVALID_COMMAND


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


#: 中继写进请求体的来源字段名。**刻意带前缀**——同 ``UPSTREAM_FIELD``：
#: 请求体是 Claude Code / Codex 的，将来它加一个叫 ``agent`` 的字段，
#: 不带前缀的我们就会把它的值当成归因显示给用户。
AGENT_FIELD = "deskmate_agent"

#: 合法的 agent id。**只认形状，不认名单**：认不出显示名时 ``agent_display``
#: 原样印 id（那是事实），所以这里不必维护一张"哪些 Agent 存在"的表——
#: 那张表一定会过期，而过期的后果是把新 Agent 静默归成 claude-code。
#:
#: **首字符必须是字母**：纯数字（``"7"``）也是"形状合法"的，但没有任何
#: Agent 叫那个名字——那种值只会来自串了线的请求或别人的字段，
#: 而它是一个**归因**，印在用户做判断的那张卡上。
_AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9._-]{0,31}$")


def _agent_of(raw: Any) -> str:
    """请求体里的来源字段 → agent id。形状不对就按 claude-code。

    **不猜、不补**：空的、超长的、带空格的都退回默认值。归因是给用户做
    判断用的依据之一，编一个比没有更危险。
    """
    text = str(raw or "").strip()
    return text if _AGENT_ID_RE.match(text) else AGENT_CLAUDE_CODE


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


def _port_in_use(port: int) -> bool:
    """127.0.0.1:port 上有没有别的东西在 listen。

    只连不听：连得上说明已被占用。故意不 accept/不发数据——
    那会干扰对方（可能是另一个插件实例）。
    """
    import socket

    with socket.socket() as probe:
        probe.settimeout(0.3)
        return probe.connect_ex(("127.0.0.1", int(port))) == 0


def hook_response(behavior: str, *, message: str = "",
                  updated_input: dict[str, Any] | None = None,
                  updated_permissions: list[dict[str, Any]] | None = None) -> dict:
    """按官方 schema 组装回填体。

    普通 allow 仍不带 ``updatedInput`` / ``updatedPermissions``，避免某些版本
    把空对象理解成“把参数清空”。ExitPlanMode 的 allow 必须显式带回
    ``updatedInput``，并用 ``setMode`` 对齐 Claude 原生的计划审核选项。
    """
    decision: dict[str, Any] = {"behavior": behavior}
    if behavior == APPROVE_ALLOW:
        if updated_input is not None:
            decision["updatedInput"] = updated_input
        if updated_permissions is not None:
            decision["updatedPermissions"] = updated_permissions
    else:
        decision["updatedInput"] = {}
        decision["updatedPermissions"] = []
    if message:
        decision["message"] = message
        # 刻意不设 interrupt=True：拒绝这一次调用就好，
        # 掐掉整个回合会让 Claude 中途闭嘴，用户还得重新发起。
        decision["interrupt"] = False
    return {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": decision,
        }
    }


def no_decision_response(*, reason: str, timeout_seconds: float,
                         agent: str = AGENT_CLAUDE_CODE) -> dict:
    """到期时的响应体：**不含任何 decision**。

    配 503 一起用。宿主看到"插件没给决定"就按它自己的流程办
    （command hook 的默认失败语义是非阻断，所以它回去弹原生权限框）。
    那是宿主的决定，不是我们的——我们只说"我没有决定"。
    文案只写「宿主已自行处理，本插件未做判断」，不许出现"拒绝"字样。

    **F4（2026-11-21 真机实测）**：只写上面两句时，Claude Code 把到期理解成
    "hook 服务挂了"，反过来建议用户去查端口——用户白担心一场。所以补一句
    人话说明"这是在等你，不是它坏了"。刻意不出现端口号、地址、
    ``onFailure`` 这类内部词：那是给我们排查用的，写进给 CC 看的话里只会添乱。

    ``agent`` 只影响那句话里点谁的名。中继把 503 翻成空对象、**不转交这段
    文案**，所以它只出现在直接打 ``/hook/permission`` 的集成方与我们的日志里；
    仍然按来源写对，是因为那句话一旦被人看见，写错宿主名就是错归因。
    """
    who = agent_display(agent)
    return {
        "ok": False,
        "submitted": False,
        "reason": reason,
        "message": (
            f"同桌猫：{timeout_seconds:g} 秒内无人决定。"
            "宿主已自行处理本次调用，本插件未做判断。"
            "（这不是故障——同桌猫一直在等你做决定，没有代替你作答；"
            f"超时后由 {who} 自己接手这次权限请求。）"
        ),
    }


# 审批按钮的 action id。写死在这里：HTML 里的 data-neko-action 与
# actions 字典的键必须一致，两边各写一遍字符串迟早对不上。
ACTION_APPROVE = "deskmate_approve"
ACTION_DENY = "deskmate_deny"
ACTION_EXPLAIN = "deskmate_explain"
ACTION_PLAN_ACCEPT = "deskmate_plan_accept"
ACTION_PLAN_MANUAL = "deskmate_plan_manual"
ACTION_PLAN_DENY = "deskmate_plan_deny"
# 「这是什么」讲多细（规格 P5.3）。三档，默认 standard。
#   brief     只讲结论与最坏结果
#   standard  加上范围与规则判据
#   detailed  再叠加模型给的理由与依据
VERBOSITY_BRIEF = "brief"
VERBOSITY_STANDARD = "standard"
VERBOSITY_DETAILED = "detailed"
VERBOSITIES = (VERBOSITY_BRIEF, VERBOSITY_STANDARD, VERBOSITY_DETAILED)
DEFAULT_VERBOSITY = VERBOSITY_STANDARD
ACTION_AUTH_CONFIRM = "deskmate_authorize_confirm"
ACTION_AUTH_CANCEL = "deskmate_authorize_cancel"
# 承载这些按钮的入口 id。
ENTRY_DECIDE = "approval_decide"
ENTRY_EXPLAIN = "approval_explain"
ENTRY_AUTHORIZE = "approval_authorize"

# ── 高风险警示的强调档位（2026-11-22 真机反馈）────────────────────────────
# 原实现每条请求都顶一整行红字。用户原话：前几次有用，之后价值像反比函数
# 一样暴跌——**看多了就等于没有**，而真到该被叫住的那一刻也被一起跳过。
#
# 所以红字按命中次数递减：
#   always    每条都整行红字
#   first_n   前 n 次整行红字，第 n+1 次起缩成一个徽标（默认）
#   never     永远只显示徽标
#
# **这只改长什么样，不改行为。** 极高危依然永不自动放行、依然必须人点，
# 徽标态与红字态走的是同一条门控（有测试盯死这件事：视觉降级 ≠ 安全降级）。
WARNING_ALWAYS = "always"
WARNING_FIRST_N = "first_n"
WARNING_NEVER = "never"
WARNING_MODES = (WARNING_ALWAYS, WARNING_FIRST_N, WARNING_NEVER)
DEFAULT_WARNING_MODE = WARNING_FIRST_N
DEFAULT_WARNING_FIRST_N = 3
# 2026-11-24 真机验收 §5.3：原文是「高风险动作：任何配置都不会让它自动放行，
# 必须由你亲自点允许或拒绝」。**那是一句假承诺**——自动放行是 ``auto_decide``
# 配置项，今天关着而已，写成"永远不会"等于替用户保证一件配置能决定的事。
#
# 改成陈述当前状态，**但「高风险」三个字留着**：规格 §2 硬规则 3 要求不可恢复
# 动作必须被标出来，把它一并删掉就是把安全提示改没了。具体的为什么危险跟在
# 事实行的括号里（见 ``commands.fact_line``），两处分工：这里说"要你决定"，
# 那里说"这条为什么危险"。
WARNING_BANNER = "⚠ 高风险：当前请求正在等待你确认。"
WARNING_BADGE = "⚠ 高风险"

# B7：主卡辅助行的上限。预算是「动作（1–2 行）+ 至多两行辅助 + 三个按钮」——
# 真机反馈原话：这些东西对 UI 的侵占过于厉害，去掉才能凸显主体。
# 辅助行按**信息价值**排序，不是按规格 P3 的列举顺序：
#   结论（有确定结论时）> 「你看全了吗」> 范围 > 后果。
# 范围排在后果前面，是因为删除类的后果基本是同一句（"删了找不回来"），
# 而范围（"这个文件在它的当前目录之外"）才是**这条请求独有**的判据——
# 每张卡都重复的那句话，正是 B7 说的"没有判定价值"。
# 被挤掉的一律进「这是什么」，那里没有行数限制。
MAX_CARD_AUX_LINES = 2


def normalize_warning_mode(value: object) -> str:
    """配置里的档位名 → 合法取值。认不出按默认（first_n）处理，不抛。"""
    mode = str(value or "").strip().lower()
    return mode if mode in WARNING_MODES else DEFAULT_WARNING_MODE


@dataclass(frozen=True)
class WarningPolicy:
    """这一次的警示该长什么样。**只决定外观，不决定放不放行。**"""

    mode: str = DEFAULT_WARNING_MODE
    first_n: int = DEFAULT_WARNING_FIRST_N
    # 同一类别第几次命中（含这次）。计数落在数据目录，重启不丢。
    seen: int = 1

    def kind(self) -> str:
        """``banner`` | ``badge``。

        ``first_n`` 为 0 或负数时永远只给徽标——那是用户明写"一次红字都不要"，
        偷偷给一次反而是没听懂配置。（徽标仍在，安全提示不会因为看腻了就消失。）
        """
        if self.mode == WARNING_ALWAYS:
            return "banner"
        if self.mode == WARNING_NEVER:
            return "badge"
        return "banner" if self.seen <= self.first_n else "badge"


# ── 上游进程链（规格 §11：只展示，不参与任何决策）────────────────────────
# 真实链路常常是：DSH 的 agent → 起 pwsh → 起 `claude -p` → 它调 Bash。
# 卡片原来只写「claude-code 请求执行」，用户看不到"是谁拉起的 claude"。
# 中继自己就在这条链上，所以由它往上爬进程树，把 [{name, path}] 随请求
# 报给插件；插件只负责怎么说。
#
# **爬不到就说不知道**：空链一律「上游未知」，绝不拿当前进程名凑一个。
UPSTREAM_UNKNOWN = "上游未知"
# 最多显示几个节点。与中继的爬取深度一致（B5 从 3 提到 5）：
# 老口径 3 层，多套一层 shell 就断在 bash.exe ← bash.exe ← claude.exe，
# 看不到真正的发起者（真机实测）。过滤 shell 之后仍要留得下 3 个有效节点，
# 所以这里也跟着放到 5。
UPSTREAM_MAX = 5
# 纯 shell 层：**展示时跳过**（B5）。它们只是"命令怎么被递到的"，
# 不是"谁发起的"。DSH → pwsh → claude 这条链上，用户要知道的是 DSH，
# 不是中间那层 pwsh。爬取时仍然要爬——不爬过去就找不到更上面那个。
UPSTREAM_SHELLS = frozenset({
    "bash", "sh", "cmd", "pwsh", "powershell", "dash", "zsh",
})
# 中继写进请求体的键名。**必须与 hook_relay.py 的 UPSTREAM_FIELD 一致**，
# 一致性由 tests/test_upstream.py 里的一条测试盯着。
# 带前缀是因为请求体本身是 Claude Code 的：将来它加一个叫 ``upstream``
# 的字段，不带前缀的我们就会把它的内容当成进程链显示给用户——错归因。
UPSTREAM_FIELD = "deskmate_upstream"
# 可执行路径里能认出来的发起者 → 友好名。**按整词匹配、长词优先**：
# 短词（``desk`` / ``dsh``）是给误判留的门，所以先试长的，
# 而且必须整个词命中——``nodesk.exe`` 不许算命中 ``desk``。
# 认不出来的显示 exe 名本身：宁可少说，不错说。
UPSTREAM_FRIENDLY = (
    ("deepseek", "DeepSeek Harness"),
    ("dsh", "DeepSeek Harness"),
    ("mcode", "mcode"),
    ("desk", "desk"),
)
# 长词优先：短词恰好是长词开头时（``dsh`` / ``dsharness``），
# 先匹配长的那个，否则短词会抢走本该归给长词的条目。
_FRIENDLY_BY_LENGTH = tuple(sorted(UPSTREAM_FRIENDLY,
                                   key=lambda item: -len(item[0])))


def _exe_stem(name: str) -> str:
    """``pwsh.exe`` → ``pwsh``。只剥可执行后缀，别的一概不动。"""
    text = str(name or "").strip().lower()
    for suffix in (".exe", ".com", ".bat", ".cmd", ".ps1"):
        if text.endswith(suffix):
            return text[: -len(suffix)]
    return text


def _is_shell_exe(name: str) -> bool:
    """这一层是纯 shell 吗（bash/sh/cmd/pwsh…）。展示时跳过它。"""
    return _exe_stem(name) in UPSTREAM_SHELLS


def _path_words(path: str) -> set[str]:
    """把路径切成**词**：按非字母数字切开。

    用词匹配而不是 ``\\b``：``\\b`` 把下划线当词字符，于是 ``dsh_tools``
    不匹配而 ``dsh.tools`` 匹配——同一个意思两种结果，全看用户用什么分隔符。
    按"非字母数字即分隔"切，两条路径的答案就一致了。
    """
    lowered = str(path or "").lower().replace("\\", "/")
    return {word for word in re.split(r"[^0-9a-z]+", lowered) if word}


def _friendly_exe(path: str, name: str) -> str:
    words = _path_words(path)
    for needle, friendly in _FRIENDLY_BY_LENGTH:
        if needle in words:
            return f"{name}（{friendly}）"
    return name


def describe_upstream(upstream: Any) -> str:
    """进程链 → 一行人话：``node.exe（DeepSeek Harness）``。

    链按"谁拉起了谁"从近到远排，所以用 ``←`` 连接。
    **这不是证据链，只是线索**：Windows 上父进程可能已退出、中间常隔一层
    shell，所以它只用来回答"这是我自己开的吗"，不参与任何门控判断。

    B5：纯 shell 层（bash/sh/cmd/pwsh…）在展示前滤掉，**且不计入条数上限**——
    先截断再过滤的话，三条 shell 就能把真正的发起者挤掉，
    结果是"明明知道却显示上游未知"。
    """
    labels: list[str] = []
    if isinstance(upstream, (list, tuple)):
        for entry in upstream:
            if len(labels) >= UPSTREAM_MAX:
                break
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            if not name or _is_shell_exe(name):
                continue
            labels.append(_friendly_exe(str(entry.get("path") or ""), name))
    return " ← ".join(labels) if labels else UPSTREAM_UNKNOWN


def warning_mode_for_tier(tier: str, configured: str) -> str:
    """极高危档的警示模式：**强制常亮，永不递减**（B2）。

    连点 3 次删 `node_modules` 之后，第 4 次的 `rm -rf ~` 仍要整行红字。
    这里覆盖用户的递减配置——和 ``auto_decide_gate`` 的封顶阈值同一个理由：
    安全件的下限不该被体验旋钮调没（用户配的 "never" 只对非极高危生效）。

    抽成纯函数是为了能单测：原来这段逻辑塞在插件的 ``_warning_policy`` 里，
    "极高危永不递减"这条就没法在不起宿主的条件下验证。
    """
    if str(tier or "") == TIER_EXTREME:
        return WARNING_ALWAYS
    return normalize_warning_mode(configured)


def warning_key(risk_tier: str) -> str:
    """警示计数的归类键：**同一档才算一次重复**（B2 改为按目标档位计）。

    老口径按 action_class 计，坑在：可恢复但极高危的请求会和所有低风险请求
    共用 ``recoverable`` 这个键，点几次低风险之后，那条极高危的红字就被
    递减掉了——用错阈值比没有阈值危险。改成按目标档位计，四档各一个键。

    **极高危档永不进入递减**：那件事不在这个函数里做，而在
    ``_warning_policy``——档位是 extreme 时强制常亮红字。
    放在那里是因为"要不要递减"是外观决策，``WarningPolicy`` 才是外观的唯一入口；
    计数这边只负责回答"同一档第几次见了"。
    """
    tier = str(risk_tier or "").strip() or TIER_UNKNOWN
    return f"tier:{tier}"

CARD_CSS = (
    "section { padding: 12px; font-size: 13px; max-width: 100%;"
    " overflow-wrap: anywhere; word-break: break-word; }"
    "strong { display: block; margin-bottom: 6px; max-width: 100%;"
    " overflow-wrap: anywhere; }"
    "p { margin: 4px 0; max-width: 100%; overflow-wrap: anywhere;"
    " word-break: break-word; }"
    ".loc { color: #888; font-size: 12px; max-width: 100%;"
    " overflow-wrap: anywhere; word-break: break-all; white-space: normal; }"
    ".act { font-size: 14px; margin: 8px 0 6px; max-width: 100%;"
    " overflow-wrap: anywhere; word-break: break-word; }"
    ".verdict { font-size: 15px; margin: 8px 0 2px; max-width: 100%;"
    " overflow-wrap: anywhere; word-break: break-word; }"
    ".verdict strong { display: inline; font-size: 15px; }"
    ".lead { font-size: 14px; font-weight: 600; margin: 10px 0 6px;"
    " max-width: 100%; overflow-wrap: anywhere; word-break: break-word; }"
    ".why { color: #c0392b; margin: 6px 0; max-width: 100%;"
    " overflow-wrap: anywhere; word-break: break-word; }"
    ".also { color: #888; font-size: 12px; margin: 6px 0; max-width: 100%;"
    " overflow-wrap: anywhere; word-break: break-word; }"
    ".ask { font-size: 14px; font-weight: 600; background: #f7f7f8;"
    " border-radius: 6px; padding: 8px 10px; margin: 10px 0 6px;"
    " max-width: 100%; overflow-wrap: anywhere; word-break: break-word; }"
    ".review { border: 1px solid #e5e7eb; border-radius: 7px;"
    " padding: 8px 10px; margin: 10px 0 6px; background: #fafafa;"
    " max-width: 100%; max-height: 320px; overflow: auto;"
    " overflow-wrap: anywhere; word-break: break-word; }"
    ".review p { margin: 4px 0; max-width: 100%; overflow-wrap: anywhere;"
    " word-break: break-word; }"
    ".review .label { color: #666; font-weight: 600; }"
    ".risk { color: #c0392b; font-size: 13px; margin: 6px 0; max-width: 100%;"
    " overflow-wrap: anywhere; word-break: break-word; }"
    ".badge { display: inline-block; color: #c0392b; font-size: 12px;"
    " border: 1px solid #c0392b; border-radius: 3px; padding: 0 6px;"
    " margin: 6px 0 0; max-width: 100%; overflow-wrap: anywhere; }"
    ".src { color: #888; font-size: 12px; margin: 8px 0 2px; max-width: 100%;"
    " overflow-wrap: anywhere; word-break: break-all; white-space: normal; }"
    ".hint { color: #aaa; font-size: 12px; margin-top: 8px; max-width: 100%;"
    " overflow-wrap: anywhere; word-break: break-word; }"
    ".command-preview { max-width: 100%; min-width: 0; margin: 6px 0;"
    " overflow-wrap: anywhere; word-break: break-word; }"
    ".cmd { font-family: Consolas, 'Courier New', monospace; font-size: 12px;"
    " white-space: pre-wrap; word-break: break-all; background: #f5f5f5;"
    " border-left: 3px solid #ccc; padding: 6px 8px; margin: 6px 0;"
    " max-height: 240px; overflow: auto; max-width: 100%; }"
    "pre, code { max-width: 100%; overflow-wrap: anywhere; word-break: break-all; }"
    "button { margin: 8px 8px 0 0; padding: 6px 18px; max-width: 100%; }"
)


def _escape(text: str) -> str:
    """卡片 HTML 转义。工具参数是 Agent 产的，不能当可信 HTML 直接拼。"""
    import html

    return html.escape(str(text), quote=True)


def _minutes(seconds: float) -> str:
    """把秒数说成人话：570s → 「约 10 分钟」，30s → 「约 1 分钟」。"""
    minutes = max(1, round(seconds / 60.0))
    return f"约 {minutes} 分钟"


def _single_absolute_target(command: str, working_directory: str | None = None) -> str:
    """只在删除命令恰好有一个字面目标时返回它；多目标/通配符一律不猜。"""
    if not is_delete_command(command):
        return ""
    # 重定向、赋值和解析不确定性都可能带来删除之外的副作用；此时不能
    # 用“删除目标不存在”把整条命令描述成空操作。
    if has_redirect(command) or "<" in command or ">" in command:
        return ""
    if parse_uncertainty(command):
        return ""
    # 复合命令里，前置动作可能创建/修改目标；存在性检查整体弃权。
    if len(simple_commands(command)) != 1:
        return ""
    try:
        fact_targets = [target for fact in translate_segments(command)
                        for target in (fact.raw_targets or fact.targets)]
        delete_targets_list = list(delete_targets(command))
    except (OSError, ValueError, TypeError):
        return ""
    # ``delete_targets`` 会把简单的 ``X=...; rm "$X"`` 还原成字面路径，
    # 但展示层不能据此声称“目标不存在”：变量在别的命令形状里可能指向别处。
    # 原始目标含替换语法时，存在性检查整体弃权。
    if any(any(char in str(target) for char in "$`%!") for target in fact_targets):
        return ""
    # PowerShell/cmd 的完整目标由 Windows 翻译器保留；通用删除分词会把
    # 括号、空格拆掉。Windows 删除命令认翻译器结果，POSIX rm 仍逐目标保守处理。
    windows_heads = {"remove-item", "del", "erase", "rd", "rmdir", "ri"}
    heads = {basename(body[0]) for body in simple_commands(command) if body}
    if len(fact_targets) == 1 and heads & windows_heads:
        targets = fact_targets
    elif (len(fact_targets) == 1 and len(delete_targets_list) > 1
          and " ".join(delete_targets_list) == fact_targets[0]):
        targets = fact_targets
    else:
        targets = delete_targets_list or fact_targets
    if len(targets) != 1:
        return ""
    target = str(targets[0] or "")
    if not target or any(char in target for char in "*?[]$`%!"):
        return ""
    try:
        path = Path(target)
        if not path.is_absolute():
            if not working_directory:
                return ""
            root = Path(working_directory)
            # 测试桩/异常 payload 可能给一个本机不存在的 cwd；此时不能把
            # “cwd 不存在”冒充成“删除目标不存在”。真实会话 cwd 必须存在。
            if not root.exists():
                return ""
            path = root / path
        return str(path)
    except (OSError, ValueError):
        return ""


def single_target_missing(command: str, working_directory: str | None = None) -> bool:
    """检查时是否只有一个目标且它不存在。只用于展示，不改变门控档位。"""
    target = _single_absolute_target(command, working_directory)
    if not target:
        return False
    try:
        return not Path(target).exists()
    except (OSError, ValueError):
        return False


def file_facts(command: str, working_directory: str | None = None) -> str:
    """从命令里取唯一目标，报它在不在、多大。

    多目标、通配符或变量一律返回空串；相对路径按会话工作目录解算。
    只看第一个目标会把
    “第一个不存在、第二个存在”误报成整条命令无风险，那是假安慰。
    """
    target = _single_absolute_target(command, working_directory)
    if not target:
        return ""
    try:
        if not Path(target).exists():
            return "目标不存在"
        return _human_size(os.stat(target).st_size)
    except (OSError, ValueError):
        return ""


def _human_size(size: int) -> str:
    """字节数说成人话。512 以下按字节，往上按 KiB/MiB，一位小数。"""
    if size < 1024:
        return f"{size} B"
    for unit in ("KiB", "MiB", "GiB"):
        size /= 1024.0
        if size < 1024:
            return f"{size:.1f} {unit}"
    return f"{size:.1f} TiB"


def _format_timeout(seconds: int | None) -> str:
    """570 -> ``9:30``。只用于卡片底部的到期提示。"""
    try:
        value = max(0, int(seconds or 0))
    except (TypeError, ValueError):
        return ""
    if not value:
        return ""
    return f"{value // 60}:{value % 60:02d}"


def compact_path(path: str, *, max_chars: int = 54) -> str:
    """长路径压成单行：保留盘符与最后一两级，中间用省略号。

    审批场景不能只给 tooltip（手机/触屏看不到），所以完整路径一定在
    ``<details>`` 里还能展开。这里只负责**显示形状**，不改原路径。
    """
    text = str(path or "").replace("/", "\\")
    if len(text) <= max_chars:
        return text
    drive = ""
    rest = text
    if re.match(r"^[A-Za-z]:\\", text):
        drive, rest = text[:3], text[3:]
    elif text.startswith("\\\\"):
        drive, rest = "\\\\", text[2:].lstrip("\\")
    parts = [part for part in rest.split("\\") if part]
    if not parts:
        return text
    candidate = f"{drive}…\\" + "\\".join(parts[-2:])
    if len(candidate) <= max_chars:
        return candidate
    tail = parts[-1]
    room = max(4, max_chars - len(drive) - 3)
    if len(tail) > room:
        tail = tail[:room - 1] + "…"
    return f"{drive}…\\{tail}"


def build_card_html(*, subject: str, tool_summary: str, session_id: str,
                    working_directory: str | None,
                    advice_state: str = ADVICE_STATE_FALLBACK,
                    risk: str = DEFAULT_RISK_SEVERITY,
                    action_class: str = DEFAULT_ACTION_CLASS,
                    rule: str = "",
                    command: str = "",
                    tool_name: str = "",
                    plan: str = "",
                    upstream: Any = (), warning: WarningPolicy | None = None,
                    logger: Any = None,
                    agent: str = "",
                    timeout_seconds: int | None = None,
                    uncertainty_reasons: tuple[str, ...] = (),
                    analysis: Any | None = None,
                    target_missing: bool | None = None,
                    command_request: bool = True,
                    tool_action: str = "",
                    interactive: bool = True) -> str:
    """审批卡片的 HTML。纯函数——卡片文案是验收项，必须能单测。

    **只放决策需要的东西**（2026-11-22 真机反馈：原来半屏是免责声明与
    术语解释，结论被埋在中间）：事实摘要、允许/拒绝分别会怎样、三个按钮，
    外加命令超长时的"你看全了吗"。会话 id / 工作目录 / 超时说明 /
    免责声明 / 执行者 / 上游 / 模型的结论**全部搬到「这是什么」**
    （最后一项是 2026-11-24 真机验收 §5.4 撤的）。

    ``subject`` 由调用方用归因语法生成（``describe_actor``），
    这样播报和卡片说的是同一套话。``upstream`` 是中继爬进程树的结果。

    **任何 ``advice_state`` 都不能让这个函数抛异常。** 模型建议是锦上添花，
    卡片是核心功能——建议挂了也必须能正常审批。所以未知状态走
    ``advice_text`` 的兜底文案；传了 ``logger`` 就顺手记一条 warning，
    让"为什么这条没有结论"有据可查（不传也不影响渲染）。
    """
    if not is_known_advice_state(advice_state):
        # 未知状态：兜底 + 记账。绝不向上抛——那会让整张卡片消失。
        if logger is not None:
            logger.warning(
                "审批卡片收到未知的建议状态 {!r}，按「无建议」渲染（请求 {}）",
                advice_state, session_id or "未知",
            )
        advice_state = ADVICE_STATE_FALLBACK

    is_plan_review = tool_name == PLAN_REVIEW_TOOL
    is_command_request = bool(command_request) and not is_plan_review
    # ── 视觉（2026-11-30 改版：只换皮，不换语义）─────────────────────────
    #
    # 照官方 ``static/app/app-nekopower-ask.js`` 里 ``task-ask`` 那张卡抄的
    # （``el`` / ``BUTTON`` / ``DENY`` / ``PLAIN`` / ``ROW`` 在 289–297 行）。
    # 官方那张卡**没有宿主 CSS**——``.task-ask*`` 在 static/css 里一条都找不到，
    # 全靠把样式写在节点上，所以这里也全部内联。
    #
    # 颜色一律 ``var(--neko-popup-*, 兜底色)``：亮/暗两套值由宿主的
    # ``index.css`` / ``dark-mode.css`` 给，**不写死**；兜底色取亮色那套，
    # 变量取不到时至少还是原来那个蓝，不会退化成浏览器默认。
    #
    # **2026-12-01 按 ChatGPT / Claude 两份稿合并收口**：官方视觉 +
    # 安全边界。决定按钮收敛成允许 / 拒绝，解释降成链接；高风险置顶；
    # 长路径中间省略 + 原生展开；多动作只报一句数量与类别。
    # 审批动作 id、审计、超时与自动审查逻辑不变。
    #
    # 容器（官方 box）：纵向排布，行距 5px
    box_style = ("display:flex;flex-direction:column;gap:5px;margin-top:6px;"
                 "font-size:12px;line-height:1.45;max-width:100%;min-width:0;"
                 "overflow-wrap:anywhere;word-break:break-word")
    # 按钮行（官方 ROW）：横排，不够宽就换行
    row_style = "display:flex;flex-wrap:wrap;gap:4px"
    # 按钮基准（官方 BUTTON）。``margin:0`` 是压 CARD_CSS 里 ``button`` 的
    # 外边距的——间距归按钮行的 gap 管，两份叠在一起会稀一倍。
    btn_style = (
        "font:inherit;font-size:11px;line-height:1.5;padding:2px 8px;"
        "border-radius:6px;cursor:pointer;margin:0;max-width:100%;"
        "overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"
        "border:1px solid var(--neko-popup-accent,#2a7bc4);"
        "color:var(--neko-popup-accent,#2a7bc4);"
        "background:var(--neko-popup-bg,rgba(255,255,255,.9))"
    )
    # 主按钮：允许用实心 accent；拒绝用 error 描边。解释不再是按钮。
    btn_primary_style = (btn_style
                         + ";background:var(--neko-popup-accent,#2a7bc4)"
                         + ";color:var(--neko-popup-bg,#fff)")
    # 拒绝（官方 DENY：只换边框与文字色，其余照基准）。
    # CSS 里后来者胜，所以覆盖项跟在基准后面拼，与官方
    # ``Object.assign({}, BUTTON, DENY)`` 是同一个意思。
    btn_deny_style = (btn_style
                      + ";border-color:var(--neko-popup-error,#dc2626)"
                      + ";color:var(--neko-popup-error,#dc2626)")
    # 正文行默认最多三行（官方 ``task-ask-line`` 的 line-clamp）。
    # 全文在「这是什么」里——那条路是截断之后的退路，跟官方一样。
    clamp_style = ("overflow:hidden;display:-webkit-box;"
                   "-webkit-box-orient:vertical;-webkit-line-clamp:3;"
                   "max-width:100%;overflow-wrap:anywhere;word-break:break-word;"
                   "white-space:normal")
    # 不该截断的行：全文展示（官方 cwd 行就这一条）。
    whole_style = "max-width:100%;overflow-wrap:anywhere;word-break:break-word;white-space:normal"
    # 段落清零外边距：行间距由容器的 gap 管。CARD_CSS 的 ``p{margin:4px 0}``
    # 会跟 gap 叠加，间距变成官方规格的两倍。
    flat_style = "margin:0"

    # 高风险警示（规格 §2 硬规则 3 + §17.2）。判据是**动作类别或极高危档**，
    # 不是规则名（C3）——规则名会随规则库变，警示不能跟着漏。
    # ``WarningPolicy`` 只决定它长成红字还是徽标，**不决定放不放行**。
    file_fact = file_facts(command, working_directory) if is_command_request and command else ""
    dry_run = _is_git_clean_dry_run(command, analysis) if is_command_request else False
    opaque_target = _target_is_opaque(analysis) if is_command_request else False
    if opaque_target:
        target_missing = False
        file_fact = ""
    if target_missing is False and file_fact == "目标不存在":
        file_fact = ""
    high_risk = (is_command_request and (action_class in IRREVERSIBLE_CLASSES
                 or rule == RULE_DISCARD
                 or SEVERITY_ORDER.get(risk, 0) >= SEVERITY_ORDER["critical"]))
    if target_missing is None:
        target_missing = rule == RULE_DELETE and "目标不存在" in file_fact
    # 目标不存在只改变展示，不改分类与门控：检查时没有可删除内容，就不该
    # 用红色高风险横幅制造矛盾；多目标/通配符不会走这条分支。
    display_high_risk = high_risk and not target_missing and not dry_run
    warn_kind = (warning or WarningPolicy()).kind() if display_high_risk else "none"
    uncertain = bool(uncertainty_reasons) or (
        is_command_request and analysis is not None and not analysis.certain)
    if dry_run:
        warn_html = (f'<div class="notice" style="{flat_style};'
                     'padding:7px 9px;border-radius:7px;'
                     'background:var(--neko-hud-subtle-bg,rgba(0,0,0,.05));'
                     'border:1px solid var(--neko-popup-border-color,#e5e7eb);'
                     'color:var(--neko-popup-text-sub,#52525b);'
                     f'{whole_style}">'
                     '只预览，不删除。</div>')
    elif target_missing:
        warn_html = (f'<div class="notice" style="{flat_style};'
                     'padding:7px 9px;border-radius:7px;'
                     'background:var(--neko-hud-subtle-bg,rgba(0,0,0,.05));'
                     'border:1px solid var(--neko-popup-border-color,#e5e7eb);'
                     'color:var(--neko-popup-text-sub,#52525b);'
                     f'{whole_style}">'
                     '提交时目标不存在。</div>')
    elif opaque_target or uncertain:
        notice_text = ("目标路径不确定，先确认具体对象。" if opaque_target
                       else "命令解析不确定，先确认命令。")
        warn_html = (f'<div class="notice" style="{flat_style};'
                     'padding:7px 9px;border-radius:7px;'
                     'background:var(--neko-hud-subtle-bg,rgba(0,0,0,.05));'
                     'border:1px solid var(--neko-popup-border-color,#e5e7eb);'
                     'color:var(--neko-popup-text-sub,#52525b);'
                     f'{whole_style}">{notice_text}</div>')
    elif warn_kind == "banner":
        warn_html = (f'<div class="risk" style="{flat_style};'
                     'padding:7px 9px;border-radius:7px;'
                     'background:var(--neko-popup-error-bg,rgba(220,38,38,.08));'
                     'border:1px solid var(--neko-popup-error-border,rgba(220,38,38,.2));'
                     'color:var(--neko-popup-error,#dc2626);'
                     f'{whole_style}">'
                     '<strong>风险提示：建议先别执行</strong></div>')
    elif warn_kind == "badge":
        warn_html = (f'<div style="{flat_style};{whole_style}">'
                     '<span class="badge" style="'
                     'color:var(--neko-popup-error,#dc2626);'
                     'border-color:var(--neko-popup-error,#dc2626)">'
                     '风险提示：请先确认</span></div>')
    else:
        warn_html = ""
    uncertainty_html = ""
    if is_command_request and uncertainty_reasons:
        uncertainty_html = (
            f'<div class="also" style="{flat_style};{whole_style}">'
            f"命令解析不确定：{_escape(uncertainty_text(uncertainty_reasons))}；"
            "动作清单可能不完整。</div>")

    # 它准备执行：短命令完整可见，长命令只给有界预览。
    # 它不替代事实摘要，也不改变分类/门控；只是让用户在点允许前
    # 至少看得见这次要执行的内容。HTML 必须转义，空白压平只在主卡。
    preview_html = ""
    if is_command_request and command:
        preview = _clip(command, COMMAND_DISPLAY_MAX)
        truncated = command_length(command) > COMMAND_DISPLAY_MAX
        preview_note = ("还有未显示部分，全文在「这是什么」" if truncated else "")
        preview_html = (
            f'<div class="command-preview" style="{flat_style};max-width:100%;'
            'min-width:0;padding:6px 8px;border-radius:7px;'
            'background:var(--neko-hud-subtle-bg,rgba(0,0,0,.05));'
            'border:1px solid var(--neko-popup-border-color,#e5e7eb)">'
            '<div style="font-size:10px;opacity:.75;margin-bottom:3px">它准备执行</div>'
            f'<code style="display:block;max-width:100%;white-space:pre-wrap;'
            f'overflow-wrap:anywhere;word-break:break-word;font:11px/1.5 Consolas,Menlo,monospace">'
            f'{_escape(preview)}</code>'
            + (f'<div style="font-size:10px;opacity:.75;margin-top:3px">'
               f'{_escape(preview_note)}</div>' if preview_note else "")
            + '</div>'
        )

    # 主卡正文（B7 重排）：**空字段不占位，无价值不显示**。
    #
    # 真机反馈：卡片上常年挂着几行没有判定价值的内容——「无法判断，需要你决定」
    # 只是承认"我不知道"却占着最显眼的位置；「后果」「范围」在认不出命令时
    # 只能写空话；「执行 / 上游」两行多数场景用户根本不看。
    # 用户原话：这些东西对 UI 的侵占过于厉害，去掉才能凸显主体。
    #
    # 预算：**一句人话 + 目录 + 允许/拒绝 + 至多两行辅助 + 三个按钮**，
    # 超出的一律进「这是什么」。
    lines = (card_lines(command=command or tool_summary,
                        working_directory=working_directory)
             if is_command_request else {"known": False})

    # 2026-11-24 真机验收 §5.4：**模型的结论整行从主卡撤出**，搬进「这是什么」。
    # 理由：正文只留「删哪个文件 + 允许/拒绝分别会怎样」，而结论是别人的判断，
    # 不该排在用户自己的依据前面（§5.1 原话：第一行必须是事实摘要，
    # 不是「建议拒绝」）。信息不丢，搬个地方而已。
    #
    # 原来守在这儿的两道闸门（只有真拿到模型建议才可能是"建议允许"；
    # 命令超长时结论必须为空）**跟着搬到了 explain_request**——那也是渲染边界，
    # 而且是结论现在唯一的去处。闸门留在已经没人看的函数里，比没有更危险：
    # 它会让人以为还守着什么。
    # 2026-11-30 真机反馈后整段重写。用户原话：「你那个只显示前 80 字有用吗？
    # 拉总结不是让你显示所有……要看原始指令也不需要看这里，自己就回去他的
    # Agent 里面看这些指令了，这里只要展示简述」。
    #
    # 老实现把「命令共 N 字，只显示前 80 字」和截断的原文摊在主卡上，
    # 一条认不出的命令能占三四行，把决策要用的那行挤到看不见。
    #
    # **删掉的两样**：
    # 1. 「命令共 N 字，只显示前 80 字」整句。它是安全件，但安全前提是
    #    "主卡把命令截断了"——现在主卡不再摊原文（认不出的只报数量，
    #    认得的给人话短语），没有截断就没有这句的必要。
    #    它说的是我们的显示限制，不是这次操作，用户一眼就划过去。
    # 2. 认不出的命令那几条**截断原文**。原文一条不少地在「这是什么」里
    #    （``full_command`` + ``all_actions``），主卡只说数量。
    #
    # **保住的**：B3 的安全件——「没被描述的动作等于被默认批准」。
    # 认得的动作照旧逐条列人话短语；认不出的报数量并显示它准备执行。
    # 用户因此仍然知道"还有第二条"，也看得见它是什么。
    auxiliary: list[str] = []

    # 认得的动作逐条列 + 认不出的报数量（commands.card_action_split）。
    # 主卡不摊原始命令，只给一句「共 N 个动作：…」；每个动作仍然被说到。
    known_actions, unknown_count = (
        (card_action_split_from_analysis(analysis) if analysis is not None
         else card_action_split(command or tool_summary,
                                working_directory=working_directory))
        if is_command_request else ([], 0)
    )
    if dry_run:
        # 只读预览不需要再把“未知命令”凑成动作行；事实行已经说明会列出什么。
        known_actions, unknown_count = [], 0
    all_known_actions = known_actions[:]
    # 2026-11-24 真机验收 §5.1：第一行必须是**能扫读的事实摘要**，
    # 不是「建议拒绝 / 属于高风险」。用户要决策的是「这个文件删了要不要紧」。
    # 事实行与「这是什么」里的那一句同源（都走 ``commands.fact_line``），
    # 所以两处永远说的是同一件事——写两遍的后果就是下次只改到一处。
    #
    # **认不出命令时不显示**（B7 第 2 条）：那时候事实行只剩一句
    # 「看不出它会影响什么」，而动作行已经写着「未识别的命令：npm run build」。
    # 同一件事说两遍、其中一遍还是空话，正是 B7 从卡片上删掉的那类内容。
    fact_html = ""
    if lines["known"] or dry_run or opaque_target:
        if dry_run:
            summary = "列出 Git clean 会清理的未跟踪和被忽略文件。"
        elif opaque_target:
            summary = "目标路径不确定，需要确认具体对象。"
        else:
            summary = fact_line(command=command,
                                working_directory=working_directory,
                                file_facts=file_fact)
        fact_html = (f'<p class="fact" style="{flat_style};{clamp_style}">'
                     f"{_escape(summary)}</p>")
        # 事实行说的就是**最危险那一段**，所以动作行的第一条与它重复。
        # 主卡改用一句「共 N 个动作：…」交代全局，不再把每条动作各占一行。
        if known_actions:
            known_actions = known_actions[1:]

    total_actions = len(all_known_actions) + unknown_count
    action_html = ""
    if total_actions:
        if not all_known_actions and unknown_count:
            text = (f"⚠️ 要运行 {unknown_count} 条命令，暂未识别出具体动作；"
                    "先看下面要执行的内容，再点「这是什么」")
        elif lines["known"] and total_actions <= 1 and not unknown_count:
            # 单动作且认得：事实行已经说完了，不再复读。
            text = ""
        else:
            parts = [re.sub(r"^⚠️\s*", "", item) for item in all_known_actions]
            if unknown_count:
                parts.append(f"{unknown_count} 条命令暂未识别出具体动作")
            text = f"⚠️ 共 {total_actions} 个动作：" + "、".join(parts)
            if unknown_count:
                text += "；先看下面要执行的内容，再点「这是什么」"
        if text:
            action_html = (
                f'<p class="act" style="{flat_style};font-size:12px;{clamp_style}">'
                f"{_escape(text)}</p>")
    if is_command_request and not action_html and not lines["known"] and not total_actions and not dry_run:
        action_html = (
            f'<p class="act" style="{flat_style};font-size:12px;{clamp_style}">'
            "⚠️ 这条命令暂未识别出具体动作；点「这是什么」查看细节</p>")
    # 允许/拒绝的含义由按钮本身表达；主卡不再重复“允许→执行、拒绝→不执行”
    # 这类零信息量说明。需要完整语义时看「这是什么」的折叠细节。
    outcome_html = ""
    # 目录行（2026-11-30 补回，照官方 `app-nekopower-ask.js` 的
    # `task-ask-cwd`）。官方原话理由：「同一条命令在另一个项目里做的
    # 是另一件事，所以它要挨着被批准的东西说」——目录是决策依据。
    # 这与 B7「把工作目录挪出主卡」是**相反的决定**，这里按用户
    # 2026-11-30 的明示要求（"就用这个 UI 模式"）改回来。
    # 换来的代价是净减一行：删掉的两行噪声比这一行多。
    # **不许截断**（官方的 `cwd` 行同样 overflow-wrap:anywhere）：
    # 80 字以上的 Windows 路径被切一刀，用户就以为删的是别处。
    cwd_html = ""
    if working_directory:
        compact = compact_path(working_directory, max_chars=48)
        cwd_html = (
            f'<div class="cwd" style="{flat_style};font-size:11px;opacity:.85;'
            'max-width:100%;min-width:0;overflow:hidden;word-break:break-all;'
            'white-space:normal">'
            '<span style="display:block;max-width:100%;white-space:nowrap;overflow:hidden;'
            'text-overflow:ellipsis">在目录 '
            f"{_escape(compact)}</span>")
        if compact != working_directory:
            cwd_html += (
                '<details style="display:block;max-width:100%;margin-top:2px;'
                'overflow-wrap:anywhere;word-break:break-all"><summary style="cursor:pointer;'
                'color:var(--neko-popup-accent,#2a7bc4)">看全部</summary>'
                '<code style="display:block;margin-top:4px;padding:6px 8px;'
                'border-radius:6px;white-space:pre-wrap;word-break:break-all;'
                'background:var(--neko-hud-subtle-bg,rgba(0,0,0,.06));'
                'font:11px/1.5 Consolas,Menlo,monospace">'
                f"{_escape(working_directory)}</code></details>")
        cwd_html += "</div>"
    tool_action_html = ""
    if not is_command_request and not is_plan_review and tool_action:
        tool_action_html = (
            f'<p class="fact" style="{flat_style};{clamp_style}">'
            f"{_escape(tool_action)}</p>")
    # 结论行**置于最上**（规格 P2）：快速扫读时眼睛先落在哪里，
    # 结论就该在那里。P3 的四行样例把结论排在最后，与 P2 的"置于最上"冲突；
    # 这里按 P2 排，因为 P2 给了理由（误读），P3 只给了内容清单。
    # 事实摘要排在结论之前（§5.1）：结论是别人的判断，事实是自己的依据。
    # 顺序：高风险横幅 → 事实简述 → 目录 → 允许/拒绝 → 多动作摘要。
    # 高风险永远置顶且不折叠；执行内容只给有界预览，完整原文进「这是什么」。
    body_lines = ([warn_html] if warn_html else []) + \
        ([uncertainty_html] if uncertainty_html else []) + \
        [line for line in (fact_html, tool_action_html, preview_html, cwd_html, outcome_html) if line] + \
        auxiliary + ([action_html] if action_html else [])
    if is_plan_review:
        plan_text = plan.strip() or "本次请求没有提供计划正文。"
        body_lines = [
            '<div class="notice" style="max-width:100%;padding:7px 9px;'
            'border-radius:7px;background:var(--neko-hud-subtle-bg,rgba(0,0,0,.05));'
            'border:1px solid var(--neko-popup-border-color,#e5e7eb);'
            'white-space:normal;overflow-wrap:anywhere">'
            '这不是命令。批准后会退出计划模式；计划里的具体命令仍会单独审批。'
            '</div>',
            f'<pre class="cmd" style="{flat_style};max-height:260px;overflow:auto;'
            'white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;'
            f'font:12px/1.5 Consolas,Menlo,monospace">{_escape(plan_text)}</pre>'
        ]

    # B7 第 3 条：执行者与上游**移出主卡**，进「这是什么」。
    # 它们回答"这是我自己开的吗"，属于定位信息；原来压在卡片最下面两行，
    # 把动作行挤得看不见。（真出现"可疑来源"这类需要警示的情况时，
    # 可以按同样的预算加回来——但那需要一个新的判据，今天没有。）
    if interactive:
        approve_attr = f' data-neko-action="{ACTION_APPROVE}"'
        deny_attr = f' data-neko-action="{ACTION_DENY}"'
        explain_attr = f' data-neko-action="{ACTION_EXPLAIN}"'
        plan_accept_attr = f' data-neko-action="{ACTION_PLAN_ACCEPT}"'
        plan_manual_attr = f' data-neko-action="{ACTION_PLAN_MANUAL}"'
        plan_deny_attr = f' data-neko-action="{ACTION_PLAN_DENY}"'
        disabled_attr = ""
        inert_style = ""
    else:
        approve_attr = deny_attr = explain_attr = ""
        plan_accept_attr = plan_manual_attr = plan_deny_attr = ""
        disabled_attr = " disabled"
        inert_style = ";opacity:.55;cursor:default"
    if is_plan_review:
        title_action = "想按计划开始执行"
        decision_buttons = (
            f'<button{plan_accept_attr}{disabled_attr} '
            f'style="{btn_primary_style}{inert_style}">批准并自动接受编辑</button>'
            f'<button{plan_manual_attr}{disabled_attr} '
            f'style="{btn_style}{inert_style}">批准并手动确认编辑</button>'
            f'<button{plan_deny_attr}{disabled_attr} '
            f'style="{btn_deny_style}{inert_style}">拒绝并继续规划</button>'
        )
    elif not is_command_request:
        title_action = tool_action_title(tool_name)
        decision_buttons = (
            f'<button{approve_attr}{disabled_attr} '
            f'style="{btn_primary_style}{inert_style}">允许</button>'
            f'<button{deny_attr}{disabled_attr} '
            f'style="{btn_deny_style}{inert_style}">拒绝</button>'
        )
    else:
        title_action = "想执行"
        decision_buttons = (
            f'<button{approve_attr}{disabled_attr} '
            f'style="{btn_primary_style}{inert_style}">允许</button>'
            f'<button{deny_attr}{disabled_attr} '
            f'style="{btn_deny_style}{inert_style}">拒绝</button>'
        )
    if is_plan_review:
        footer_text = "计划审核 · 具体命令仍会单独审批"
    elif not is_command_request:
        footer_text = "工具调用 · 仅限这一次"
    else:
        footer_text = "风险提示 · " + ("已启用模型建议" if advice_state == ADVICE_STATE_READY
                                       else "未启用模型建议")
    timeout_text = _format_timeout(timeout_seconds)
    if timeout_text:
        # 到期不等于拒绝（项目红线）：只说"到期"，不说"自动拒绝"。
        footer_text += f" | {timeout_text} 后停止等待"
    return (
        "<section>"
        # 官方那张卡的根节点自己带样式；``<section>`` 这里必须保持光秃秃的
        # （CARD_CSS 靠 ``section`` 选样式，测试也钉着它开头），
        # 所以容器样式放进里面这一层 div。
        f'<div style="{box_style}">'
        # 标题行：谁想执行 + 状态徽章。官方 task-ask 的层级。
        + '<div style="display:flex;align-items:center;gap:6px;'
          'flex-wrap:wrap;margin-bottom:2px">'
        + f"<strong>同桌猫 · {_escape(agent_display(agent) if agent else 'Agent')} {title_action}</strong>"
        + '<span class="status-badge" style="font-size:10px;padding:1px 6px;'
          'border-radius:999px;color:var(--neko-popup-accent,#2a7bc4);'
          'background:var(--neko-popup-accent-bg,rgba(42,123,196,.1))">'
          '待你决定</span></div>'
        + "".join(body_lines)
        # 普通审批是允许 / 拒绝；计划审核对齐 Claude 的三个原生选项。
        + f'<div style="{row_style}">'
        + decision_buttons
        + "</div>"
        + f'<button{explain_attr}{disabled_attr} '
          'style="margin:0;padding:0;border:0;background:transparent;'
          'cursor:pointer;font:inherit;font-size:11px;'
          f'color:var(--neko-popup-accent,#2a7bc4){inert_style}">这是什么</button>'
        + f'<div style="margin-top:3px;font-size:10px;'
          f'color:var(--neko-popup-text-sub,#666)">{_escape(footer_text)}</div>'
        + "</div>"
        + "</section>"
    )


# ── 「这是什么」的三句人话（2026-11-29，用户 + Opus 5.5 会诊定稿） ──────
#
# 原卡答错了问题：用户点「这是什么」想问「该不该放」，卡答的是「这是什么命令」
# ——七块里五块是重复或策略说明。用户原话：「前半段没有用，中间半段看不懂，
# 后半段更没有什么用。这讲起来他看得懂吗？他敢点吗？」
#
# Opus 5.5 定稿的方向，比"重排信息"高一档：**翻译，不是堆信息**。
# 原话：「用户不用懂 rm，只要懂『丢了什么、找不找得回来』」。
# 卡就三句，开关/完整命令/超时规则全部收进最下面的细节，不看也能做决定。
#
# **全部由既有事实拼出来，不新造判据**——本项目禁"两套判据"。
# 动作短语来自 ``commands`` 的 ``_RULES`` 词表，目标/范围/存在性来自
# ``translate`` / ``scope_line`` / ``file_facts``，一样都不新算。

#: 动作短语 → 更口语的说法。**键就是 ``commands._RULES`` 里的 action 原值**，
#: 所以词典加了新动作而这里没跟上时，会落到 ``_PLAIN_ACTION`` 的默认分支
#: （原样输出）——少一句翻译，不会印错一句。
_PLAIN_ACTION = {
    "删除目录及其全部内容": "这个文件夹连同里面所有东西一起删掉",
    "删除目录": "这个文件夹删掉",
    "删除文件": "这个文件删掉",
    "删除所有没被 Git 记录的文件": "所有没被 Git 记下来的文件删掉",
    "丢弃所有未提交的改动": "所有还没提交的改动丢掉",
    "用本地历史覆盖远端历史": "用你本地的记录覆盖掉远端的",
    "从网上下载一段脚本并直接执行": "从网上下载一段脚本，并且直接运行它",
    "修改文件或目录的权限": "这个文件/目录的权限改掉",
    "删掉整张表": "整张表删掉",
    "装一个开机自动运行的任务或服务": "装一个每次开机都自己跑的任务",
    "清空整个磁盘": "整个磁盘清空",
}

#: 动作 → 「你只需要想什么」。**这是三句里最要紧的一句**：
#: 它把「这条命令危不危险」这种专家问题，换成用户自己就能答的问题。
#: 删文件问"还要不要"，推送问"想不想让别人看到"，装东西问"信不信来源"。
_ASK_BY_ACTION = {
    "删除目录及其全部内容": "你还要这个文件夹吗？",
    "删除文件": "你还要这个文件吗？",
    "删除所有没被 Git 记录的文件": "这些没被 Git 记下来的文件，你不要了吗？",
    "丢弃所有未提交的改动": "这些还没提交的改动，你不要了吗？",
    "用本地历史覆盖远端历史": "你确定要用本地记录覆盖远端的吗？",
    "从网上下载一段脚本并直接执行": "你信得过这个来源吗？",
    "修改文件或目录的权限": "你确定要放开它的权限吗？",
    "删掉整张表": "这张表里的数据，你不要了吗？",
    "装一个开机自动运行的任务或服务": "你想让它每次开机都自己跑吗？",
    "清空整个磁盘": "你确定要清空整个磁盘吗？",
}

#: 认不出动作时的那句。**给它一个能做的判断**，而不是又一句"未知"——
#: 先看执行内容，再决定是否允许；不把拒绝写成默认建议。
_UNKNOWN_ASK = "先核对执行内容，再决定是否允许。"


def _verdict_qualifiers(verdict: str) -> list[str]:
    """从 ``fact_line`` 的括号里取限定语。**不重新算一遍**——
    在这儿再调一次 ``_compact_qualifiers`` 就是两套判据，本项目明令禁止。
    取不出来就返回空表：宁可少一项，不填错一项。
    """
    if "（" not in verdict or "）" not in verdict:
        return []
    body = verdict.split("（", 1)[1].rsplit("）", 1)[0]
    return [part.strip() for part in body.split("·") if part.strip()]


def _plain_target_name(target: str) -> str:
    r"""目标路径 → 人能读的名字。

    取末级路径分量：``把「build」这个文件夹整个删掉`` 比全路径好读一倍，
    而"这是哪个项目的 build"由细节里的全路径答。

    **几个特殊值必须翻译**，不然印出来用户看不懂：
    ``~`` → 用户主目录；盘根（``C:`` / ``C:\``）→ 整个 X 盘。
    这两个在删除类里正是最危险的目标，却恰好是名字最短的——
    把「~」当文件夹名显示，比不显示更糟。
    """
    if not target:
        return ""
    text = target.strip()
    if text in ("~", "~/"):
        return "你的用户主目录"
    normalized = text.replace("/", "\\").rstrip("\\")
    if len(normalized) <= 2 and normalized.endswith(":"):
        return f"整个 {normalized[0].upper()} 盘"
    if not normalized:
        return text
    return normalized.rsplit("\\", 1)[-1] or text


def _bottom_line(file_fact: str, qualifiers: list[str]) -> str:
    """第一行那句最要紧的话。**只由既有事实拼，不做新判断**。

    顺序即优先级：目标不存在（这把"最坏"直接消掉，最该先被看到）>
    不可恢复 > 工作目录外。三条都不命中就返回空——没有决定性事实时
    硬凑一句，比不说更糟（用户会把它当成又一句废话划过去）。
    """
    if "目标不存在" in file_fact:
        return "检查时目标不存在，当前没有可删除内容。"
    if "不可恢复" in qualifiers:
        # 只说"找不回来"——"没有回收站"由第二行 does 说，这儿重复一遍
        # 就是让用户读同一件事两次（真机截图：两行都带"不进回收站"）。
        return "删了就找不回来。"
    if "当前目录之外" in qualifiers:
        return "它不在你的项目里。"
    return ""


#: 文件大小——``file_facts`` 的产物（``13 B`` / ``8.1 KiB`` / ``1.4 MiB``）。
_SIZE_QUALIFIER = re.compile(r"^\d+(?:\.\d+)?\s*(?:B|KiB|MiB|GiB|TiB)$")

#: **让人安心**的限定语。只有明确列在这儿（或是个文件大小）的才算安心，
#: 其余一律进「为什么拦你」。这个默认方向是刻意的：反向默认（认不出来就
#: 当安心话）会在以后新增风险判据时把它静默降级成安慰——那是安全方向的错，
#: 而"多一条红字"只是难看。
_REASSURING_QUALIFIERS = ("当前目录内", "不递归", "目标不存在")


def _is_reassuring(qualifier: str) -> bool:
    """这条限定语是抬高风险，还是让人安心。

    「目标不存在」算安心：``_bottom_line`` 已经把它升级成第一行那句
    「真跑起来也删不掉东西」，在「为什么拦你」里再出现一次只是重复，
    还跟第一行抢注意力。
    """
    return (qualifier in _REASSURING_QUALIFIERS
            or bool(_SIZE_QUALIFIER.match(qualifier)))


def _target_is_opaque(analysis: Any | None) -> bool:
    """删除目标含变量/命令替换时，不把它当可 stat 的字面路径。"""
    if analysis is None:
        return False
    return any(
        any(char in str(target) for char in "$`%!")
        for fact in analysis.actions
        for target in (fact.raw_targets or fact.targets)
    )


def plain_lines(*, command: str, action: str, target: str,
                qualifiers: list[str], file_fact: str) -> dict[str, str]:
    """三句人话。**纯函数**，全部输入都来自既有事实。

    * ``does`` —— 它要干什么（带目标名；目录取末级名，全路径进细节）
    * ``worst`` —— 最坏会怎样
    * ``ask``   —— 你只需要想什么

    任一句拼不出来就返回空——没有事实时硬凑一句，比不说更糟
    （用户会把它当成又一句废话划过去）。
    """
    known = bool(action) and "看不出" not in action
    name = _plain_target_name(target)
    target_missing = "目标不存在" in file_fact
    if not known:
        does = "这条命令的具体动作还没有识别出来。"
    elif target_missing:
        does = (f"命令想删除「{name}」，但它现在不存在。" if name
                else "命令想删除的目标现在不存在。")
    else:
        phrase = _PLAIN_ACTION.get(action, action)
        does = (f"把「{name}」{phrase}" if name else phrase) + "。"
        # 「不进回收站」揉进第一句：它回答的是"丢了找得回来吗"，
        # 而那是用户听完第一句后立刻会问的下一句。
        if "不可恢复" in qualifiers:
            does = does[:-1] + "，而且不进回收站。"

    # ── 第二句：最坏会怎样 ──
    # 顺序即优先级：目标不存在（这把"最坏"直接消掉）> 不可恢复 > 工作目录外。
    if not known:
        worst = ""
    elif target_missing:
        worst = "当前没有可删除内容，不会影响现有文件。"
    elif "不可恢复" in qualifiers:
        worst = "删了就找不回来，没有第二次机会。"
    elif "当前目录之外" in qualifiers:
        worst = "它不在你的项目里。"
    else:
        worst = ""

    # ── 第三句：你只需要想什么 ──
    if target_missing:
        ask = "要继续这条空操作吗？"
    else:
        ask = _ASK_BY_ACTION.get(action, _UNKNOWN_ASK) if known else _UNKNOWN_ASK
    return {"does": does, "worst": worst, "ask": ask}


def explain_request(*, tool_name: str, tool_summary: str,
                    working_directory: str | None, rule: str,
                    severity: str, command: str = "",
                    model_reason: str = "", basis: str = "",
                    model_note: str = "", session_id: str = "",
                    full_command: str = "",
                    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
                    verbosity: str = DEFAULT_VERBOSITY,
                    subject: str = "", upstream: Any = (),
                    conclusion: str = "",
                    advice_state: str = ADVICE_STATE_FALLBACK,
                    agent: str = AGENT_CLAUDE_CODE,
                    uncertainty_reasons: tuple[str, ...] = (),
                    analysis: Any | None = None,
                    target_missing: bool | None = None) -> dict[str, str]:
    """「这是什么」按钮的落点：解释，只说事实，不猜意图。

    主卡的正文只有四行（规格 P3），所以**会话 id、工作目录、超时说明、
    模型的理由与依据全放这里**——「这是什么」就是看细节的地方。

    ``basis`` 那行按规格 P3 整行来自动生成（工具 / 目录 / 风险档 / 模型名），
    不许手写：手写的内容迟早和实际字段不一致。

    **全文人话，不出现内部词**（2026-11-22 真机反馈：解释卡上出现过
    ``L0`` / ``critical`` / ``L2`` / ``onFailure``——那是 C5 同类缺陷，
    用户不知道那是什么）。风险档只用来分支措辞，**不把档位名印出来**。

    ``agent`` 决定卡片上那句「谁请求执行」。2026-11-29 E 批：接 Codex 的
    hooks 之后同一张卡会替 Codex 出现，那时还写着 Claude Code 就是错归因
    ——用户按"这是 Claude Code 的那一步"去判断要不要放行。
    """
    # ``command`` 与 ``full_command`` 在真实调用方（``__init__.approval_explain``）
    # 里是同一个值。但**只传一个是完全合理的**——而 tail 与三句人话都吃
    # ``command``，漏传就静默退化成"人话全失、只剩一句看不出"。
    # 2026-11-29 真机上就是这么栽的（两条测试 + 一次手工探针）。
    # 所以这儿合一：有一个就用它。``full_command`` 的定位是"给显示的那份"，
    # 拿它当事实来源不比拿 command 差。
    command = command or full_command
    full_command = full_command or command
    who = agent_display(agent)
    file_fact = file_facts(command, working_directory) if command else ""
    if target_missing is None:
        target_missing = rule == "delete" and "目标不存在" in file_fact
    elif target_missing is False and file_fact == "目标不存在":
        file_fact = ""
    opaque_target = _target_is_opaque(analysis)
    if opaque_target:
        target_missing = False
        file_fact = ""

    if rule == "delete":
        # 2026-11-24 真机验收 §5.1/§5.2：原文「这是一次删除文件的操作，属于高风险。」
        # 被批"一刀切"——用户要决策的是「这个文件删了要不要紧」，
        # 不是「这条被标了什么档」。改成事实摘要（与主卡第一行同源，
        # 见 ``commands.fact_line``），具体理由跟在括号里。
        #
        # **命令为空或认不出时退回原来的措辞**：那时候事实行只剩
        # 「未识别的命令」，比"属于高风险"信息更少。调用方不传 command
        # 是正常路径（``tool_summary`` 就够建卡了）。
        summary = fact_line(command=command, working_directory=working_directory,
                            file_facts=file_fact) if command else ""
        verdict = (summary if summary and "未识别" not in summary
                   else "这是一次删除文件的操作，属于高风险。")
        extra = "当前请求正在等待你确认。"
    elif rule:
        verdict = "本地规则命中了这次操作，按高风险处理。"
        extra = "是否放行由你决定，插件只转发、不代判。"
    else:
        verdict = "本地规则没有命中，按低风险处理。"
        extra = ("即使风险低，只要没开自动决定，插件仍然只转发、不代判；"
                 f"你一直不决定的话，到期后由 {who} 自己接手。")

    # 主卡上原来那段"允许后…/拒绝则…/约 N 分钟后…"整块搬到这里
    # （规格 Q2：卡片上不重复免责说明）。**到期不等于拒绝**——
    # 这句话必须说清楚，否则用户会以为不点就是不同意。
    #
    # 2026-11-24 真机验收 §5.5：「由 Claude Code 自己接手」被批含糊，
    # 且对 ``-p`` 无头会话没有说明。两句都已实测（拒绝：deny.txt 保留、
    # 同会话随后仍能执行别的命令；到期：目标文件未被执行），可以写死。
    # 无头会话那条也实测过：没有确认框，等价于不执行。
    timeout_line = (
        f"允许后 {who} 继续执行；拒绝则中止这次调用"
        f"（不会掐掉整个回合）。{_minutes(timeout_seconds)}后仍无人决定，"
        f"这条视为未决定，会交还给 {who} 原本的确认流程——插件不代你判断，"
        "也不把「一直没点」记成拒绝。无头会话（-p）不会弹确认框，"
        "那种情况下等于不执行。")

    short_session = (session_id or "")[:8]
    where = working_directory or "工作目录未知"
    location = (f"会话 {short_session} 的工作目录：{where}"
                if short_session else f"工作目录：{where}")

    explanation = {
        "title": "这是什么",
        # ``tool_summary`` 本身已经是「Bash: rm -rf build/」这种形状，
        # 再把 tool_name 拼一遍就是「请求执行 Bash：Bash: rm -rf build/」——
        # 工具名出现两次，看着像插件复读。所以摘要已经有前缀就不重复。
        "what": (f"{who} 请求执行 "
                 f"{tool_summary or tool_name or '某个工具'}"),
        "verdict": verdict,
        "extra": extra,
        "timeout": timeout_line,
        "location": location,
        "note": ("以上是插件能讲准的事实。看不出来的地方不会替你猜——"
                 "要不要放行由你定。"),
        "target_missing": "yes" if target_missing else "",
    }
    # ── 三句人话（2026-11-29） ──
    # 只加键不改既有键：这个输出结构有 6 个测试文件盯着，删键会连带改一堆
    # 与本次目的无关的断言。认知成本在渲染层解决。
    # 限定语从 verdict 的括号里取（``fact_line`` 已经算好并印在那儿），
    # **不重新算一遍**——再调一次 ``_compact_qualifiers`` 就是两套判据。
    qualifiers = _verdict_qualifiers(verdict)
    if analysis is not None:
        primary = next((fact for fact in analysis.actions if fact.known),
                       analysis.actions[0] if analysis.actions else None)
    else:
        primary = translate(command) if command else None
    lines = plain_lines(
        command=command, action=(primary.action if primary else ""),
        target=(primary.targets[0] if primary and primary.targets else ""),
        qualifiers=qualifiers,
        file_fact=file_fact,
    )
    explanation.update(lines)
    _known_actions, unknown_count = (
        card_action_split_from_analysis(analysis) if analysis is not None
        else card_action_split(command, working_directory=working_directory)
    )
    explanation["unknown_commands"] = "yes" if unknown_count else ""
    explanation["uncertain"] = (
        "yes" if uncertainty_reasons or (analysis is not None and not analysis.certain)
        else ""
    )
    everything = (all_action_phrases_from_analysis(analysis)
                  if analysis is not None
                  else all_action_phrases(command, working_directory))
    multi_action = len(everything) > 1
    preview_flags = _git_clean_dry_run_flags(command) if multi_action else None
    has_preview_segment = bool(preview_flags and any(preview_flags))
    if multi_action:
        if preview_flags and len(preview_flags) == len(everything):
            everything = [
                "预览 Git clean 会清理的未跟踪和被忽略文件"
                if preview and "Git" in text and ("删除" in text or "清理" in text)
                else text
                for text, preview in zip(everything, preview_flags)
            ]
        else:
            has_preview_segment = False
        explanation["does"] = "这条命令包含多个动作：" + "；".join(
            text.lstrip("⚠️ ") for text in everything)
    # 目标不存在时不再展示“工作目录外 / 递归 / 不可恢复”这组反证：
    # 它们描述的是“如果目标存在会怎样”，与当前事实并列只会制造矛盾。
    reassuring = [] if target_missing else [
        q for q in qualifiers
        if _is_reassuring(q) and q.strip() not in {"0 B", "0 字节"}
    ]
    lifted = [] if target_missing else [
        q for q in qualifiers
        if q not in reassuring and q.strip() not in {"0 B", "0 字节"}
    ]
    explanation["why"] = "；".join(lifted)
    explanation["also"] = "；".join(reassuring)
    if uncertainty_reasons:
        explanation["uncertainty_note"] = (
            f"命令解析不确定：{uncertainty_text(uncertainty_reasons)}；"
            "以下动作清单可能不完整，模型建议只作参考。"
        )
    # **最要紧的事实放第一行**（Opus 5.5 第 1 条）。这次就是
    # 「这个目录现在不存在，真跑也删不掉东西」——它比"要删什么"更该先被看到。
    explanation["bottom_line"] = _bottom_line(file_fact, qualifiers)
    if _is_git_clean_dry_run(command, analysis):
        explanation["dry_run"] = "yes"
        explanation["bottom_line"] = "只预览，不删除。"
        explanation["does"] = "列出 Git clean 会清理的未跟踪和被忽略文件。"
        explanation["ask"] = "要继续查看这份预览吗？"
        explanation["why"] = ""
        explanation["also"] = ""
    elif opaque_target:
        explanation["bottom_line"] = "目标路径不确定，需要确认具体对象。"
        explanation["why"] = "删除目标含变量或命令替换，插件无法确认它实际指向哪里。"
        explanation["ask"] = "你知道这个目标最终指向哪里吗？"
        explanation["also"] = ""
    if multi_action:
        explanation["bottom_line"] = (
            "这条命令包含多个动作，不能只当作预览。" if has_preview_segment
            else "这条命令包含多个动作，需要逐项确认。")
        explanation["ask"] = (
            "请逐项确认预览和后面的真实操作。" if has_preview_segment
            else "请逐项确认每个动作。")
    # 完整命令原文（A 批 A1）：主卡只显示前 80 字，全文在这里。
    # 等宽块 + 保留换行：多行脚本要照着原样读才判断得准。
    if full_command.strip():
        explanation["full_command"] = full_command
    # B7：主卡不再显示执行者与上游，它们搬到这里。
    # 「这是我自己开的吗」是个合理的问题，只是不该占每次审批最显眼的位置。
    if subject:
        explanation["actor"] = (f"执行：{subject}"
                                + (f" 会话 {short_session}" if short_session else ""))
    rendered_upstream = describe_upstream(upstream)
    if rendered_upstream != UPSTREAM_UNKNOWN:
        explanation["upstream"] = f"上游：{rendered_upstream}"
    # B3：一条命令里有多个动作时，主卡只列最危险的 ``MAX_CARD_ACTIONS`` 条，
    # **剩下的在这里一条不少地列全**。主卡装不下不等于可以不知道——
    # 那是"没被描述的动作被默认批准"的另一种形式。
    if command.strip():
        if len(everything) > MAX_CARD_ACTIONS:
            explanation["all_actions"] = "；".join(
                text.lstrip("⚠️ ") for text in everything)
    # 讲多细由配置决定（规格 P5.3）。brief 只留结论与后果；standard 加范围
    # 与规则判据；detailed 再叠加模型给的理由与依据。
    # **full_command 不在这三个档次里被裁掉**：它是主卡看不全的那部分，
    # 删了它，「尾部未显示」那句提示就变成了死路。
    if verbosity == VERBOSITY_BRIEF:
        for key in ("location", "extra", "timeout"):
            explanation.pop(key, None)
    elif verbosity != VERBOSITY_DETAILED:
        model_reason, basis = "", ""
    if model_note:
        # 没接入模型时的那句陈述。放在解释卡而不是主卡：主卡正文是四行，
        # 而这句话属于"细节"，正是「这是什么」该放的地方。
        explanation["model_note"] = model_note
    # 2026-11-24 真机验收 §5.4：模型的结论（「建议允许/拒绝」）**从主卡撤出**，
    # 搬到这里。理由：正文只留「删哪个文件 + 允许/拒绝分别会怎样」，
    # 而结论是别人的判断，不该排在用户自己的依据前面。
    # **信息不丢**——搬个地方而已，用户点「这是什么」时照样看得到。
    #
    # 三道闸门**原样跟着搬过来**（原来守在 build_card_html 里）：
    #   1. 只有真的拿到模型建议，结论才可能是"建议允许/建议拒绝"。
    #      建议层降级时（没 key、没签字、调用失败、状态未知）一律不出现；
    #   2. 命令超过展示上限时结论必须是空的——用户只看得见前 80 字，
    #      给他"建议允许"是替他省掉最不该省的那一步；
    #   3. 第三态（「无法判断」）不显示：它没告诉用户任何新东西。
    # **闸门必须在渲染边界**：这个函数是纯函数，别的调用方漏了检查，
    # 一个没有依据的"建议允许"照样会印到卡上。
    if (not target_missing
            and advice_state == ADVICE_STATE_READY
            and conclusion in CONCLUSIONS
            and conclusion != CONCLUSION_UNSURE
            and not (command and command_length(command) > COMMAND_DISPLAY_MAX)):
        explanation["conclusion"] = f"模型建议：{conclusion}"
    if model_reason and not target_missing:
        explanation["model_reason"] = f"模型给的理由：{model_reason}"
    if basis and not target_missing:
        explanation["basis"] = f"依据：{basis}"
    return explanation


def _clean_plan_text(text: str) -> str:
    """把计划里的一行 Markdown 变成可直接阅读的短句；不执行、不猜测。"""
    value = re.sub(r"^#{1,6}\s*", "", str(text or "").strip())
    value = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", value)
    value = value.replace("**", "").replace("__", "").replace("`", "")
    return " ".join(value.split()).strip()


def _plan_parts(plan: str) -> tuple[str, str, list[str]]:
    """从计划正文提取标题、首段摘要与主要步骤。

    只做展示层解析：不把代码块当命令，不推断风险，不调用模型。完整正文始终
    保留在细节里，摘要只是帮助用户先建立结构。
    """
    lines = str(plan or "").splitlines()
    title = ""
    summary = ""
    steps: list[str] = []
    in_code = False
    for raw in lines:
        line = raw.strip()
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not line:
            continue
        if line.startswith("#"):
            if not title:
                title = _clean_plan_text(line)
            continue
        bullet = re.match(r"^(?:[-*+]|\d+[.)])\s+(.+)$", line)
        if bullet:
            step = _clean_plan_text(bullet.group(1))
            if step:
                steps.append(step)
            continue
        if not summary and not line.startswith((">", "|")):
            summary = _clean_plan_text(line)
    if not title:
        title = next((_clean_plan_text(line) for line in lines if line.strip()), "未命名计划")
    return title, summary, steps


def plan_review_explanation(*, plan: str, agent: str,
                            working_directory: str | None,
                            session_id: str = "",
                            timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> dict[str, str]:
    """计划审核的专用说明：讲计划与选项，绝不把计划当命令翻译。"""
    who = agent_display(agent)
    title, summary, steps = _plan_parts(plan)
    if not str(plan or "").strip():
        summary = "这次请求没有附带可核对计划。建议先拒绝并继续规划，确认要做什么。"
    elif not summary:
        summary = "计划正文已提供，下面列出主要步骤；完整内容在「细节」里。"
    shown_steps = steps[:8]
    step_lines = [f"{index}. {text}" for index, text in enumerate(shown_steps, 1)]
    if len(steps) > len(shown_steps):
        step_lines.append(f"还有 {len(steps) - len(shown_steps)} 项，见完整计划。")
    short_session = (session_id or "")[:8]
    where = working_directory or "工作目录未知"
    location = (f"会话 {short_session} 的工作目录：{where}"
                if short_session else f"工作目录：{where}")
    return {
        "title": "这是什么",
        "plan_review": "yes",
        "what": f"{who} 想结束计划模式，按这份计划开始执行。",
        "verdict": "这是计划确认，不是一条命令。",
        "plan_title": title,
        "plan_summary": summary,
        "plan_steps": "\n".join(step_lines),
        "plan_step_count": str(len(steps)),
        "plan_text": str(plan or ""),
        "does": "批准后只会退出计划模式；计划里的具体命令在真正执行时仍会各自审批。",
        "ask": "先确认计划范围，再选择批准方式；不接受就拒绝并继续规划。",
        "timeout": (f"允许后 {who} 退出计划模式并开始执行；拒绝则留在计划模式继续修改。"
                    f"{_minutes(timeout_seconds)}后仍无人决定，这条视为未决定，"
                    f"交还给 {who} 原本的确认流程，插件不代你判断。"),
        "location": location,
        "note": "批准计划不等于批量批准计划中的所有命令。",
    }


def build_plan_explain_html(explanation: dict[str, str]) -> str:
    """计划审核说明卡；不出现“它想运行 / 完整命令 / 未识别指令”。"""
    parts = [
        '<p class="verdict"><strong>这是计划确认，不是命令执行</strong></p>',
        f"<p>{_escape(explanation.get('what') or '')}</p>",
    ]
    title = str(explanation.get("plan_title") or "").strip()
    summary = str(explanation.get("plan_summary") or "").strip()
    if title:
        parts.append(f'<p><strong>计划：</strong>{_escape(title)}</p>')
    if summary:
        parts.append(f"<p>{_escape(summary)}</p>")
    steps = str(explanation.get("plan_steps") or "").strip()
    if steps:
        items = "".join(f"<li>{_escape(line)}</li>" for line in steps.splitlines() if line)
        parts.append(f'<div class="review"><strong>主要步骤</strong><ol>{items}</ol></div>')
    parts.append(
        '<div class="review"><strong>三个选项分别意味着什么</strong>'
        '<p><strong>批准并自动接受编辑：</strong>退出计划模式，文件编辑不再逐次确认；'
        ' shell 命令仍按各自权限处理。</p>'
        '<p><strong>批准并手动确认编辑：</strong>退出计划模式，但文件编辑仍逐次确认。</p>'
        '<p><strong>拒绝并继续规划：</strong>不退出计划模式，Claude Code 继续修改计划。</p>'
        '</div>'
    )
    does = str(explanation.get("does") or "").strip()
    if does:
        parts.append(f"<p>{_escape(does)}</p>")
    plan_text = str(explanation.get("plan_text") or "").strip()
    if plan_text:
        parts.append(
            '<details><summary>完整计划</summary>'
            f'<pre class="cmd">{_escape(plan_text)}</pre></details>'
        )
    location = str(explanation.get("location") or "").strip()
    if location:
        parts.append(f'<p class="src">{_escape(location)}</p>')
    note = str(explanation.get("note") or "").strip()
    if note:
        parts.append(f"<p>{_escape(note)}</p>")
    return "<section>" + "".join(parts) + "</section>"


def build_explain_html(explanation: dict[str, str]) -> str:
    """把「这是什么」结果渲染为纯说明卡；不创建任何审批按钮。"""
    if explanation.get("plan_review") == "yes":
        return build_plan_explain_html(explanation)
    if explanation.get("tool_review") == "yes":
        return build_tool_explain_html(explanation)
    parts: list[str] = []
    target_missing = explanation.get("target_missing") == "yes"
    dry_run = explanation.get("dry_run") == "yes"
    rule_conclusion = str(explanation.get("rule_conclusion") or "")
    context_used = explanation.get("context_used") == "yes"
    model_ready = explanation.get("review_state", "ok") == "ok"
    model_recommendation = (
        str(explanation.get("review_model_recommendation") or "")
        if model_ready else ""
    )

    def review_value(key: str) -> str:
        value = str(explanation.get(key) or "").strip()
        if not value:
            return ""
        placeholders = (
            "无法核对", "模型未给出对齐结论", "已提供用户当前任务",
            "仅基于命令与本地事实", "是否还要保留，只有你能判断",
        )
        generic = {
            "谨慎确认", "建议拒绝", "建议允许", "请注意安全", "请注意安全风险",
            "谨慎操作", "建议确认后再执行", "请确认后再执行", "需确认",
            "无法判断", "证据不足", "更安全的做法", "建议采取更安全的做法",
        }
        normalised = value.strip("。.!！;；,， ").lower()
        return "" if normalised in generic or any(marker in value for marker in placeholders) else value

    if dry_run:
        if model_recommendation == "allow":
            alignment = review_value("prompt_alignment").lower()
            wants_preview = any(marker in alignment
                                for marker in ("只读", "预览", "dry-run", "dry run"))
            display_conclusion = ("可继续（模型：用户要的就是只读预览）" if wants_preview
                                  else "可继续（模型：只预览，不删除）")
        else:
            display_conclusion = "可继续（本地事实：只预览，不删除）"
    elif target_missing:
        display_conclusion = "提交时目标不存在"
    elif "目标路径不确定" in str(explanation.get("bottom_line") or ""):
        display_conclusion = "先确认：目标路径不确定"
    elif model_recommendation == "deny" and rule_conclusion == "建议拒绝":
        display_conclusion = "建议先别执行：规则与模型意见一致"
    elif model_recommendation == "allow" and rule_conclusion == "建议拒绝":
        display_conclusion = "需要你确认：规则与模型意见不同"
    elif model_recommendation == "deny" and rule_conclusion in {"可继续", "谨慎确认"}:
        display_conclusion = "需要你确认：规则与模型意见不同"
    elif rule_conclusion:
        rule_display = {
            "建议拒绝": "建议先别执行",
            "谨慎确认": "请先确认",
            "需你确认": "需要你确认",
        }.get(rule_conclusion, rule_conclusion)
        display_conclusion = f"风险提示：{rule_display}"
    else:
        display_conclusion = ""
    if display_conclusion:
        parts.append(f'<p class="verdict"><strong>{_escape(display_conclusion)}</strong></p>')

    full_command = str(explanation.get("full_command") or "")
    if full_command:
        truncated = command_length(full_command) > COMMAND_DISPLAY_MAX
        preview = _clip(full_command, COMMAND_DISPLAY_MAX) if truncated else full_command.strip()
        parts.append(
            '<div class="command-preview" style="max-width:100%;min-width:0;'
            'padding:6px 8px;border-radius:7px;'
            'background:var(--neko-hud-subtle-bg,rgba(0,0,0,.05));'
            'border:1px solid var(--neko-popup-border-color,#e5e7eb)">'
            '<div style="font-size:10px;opacity:.75;margin-bottom:3px">它想运行：</div>'
            f'<code style="display:block;max-width:100%;white-space:pre-wrap;'
            f'overflow-wrap:anywhere;word-break:break-word;font:11px/1.5 Consolas,Menlo,monospace">'
            f'{_escape(preview)}</code>'
            + ('<div style="font-size:10px;opacity:.75;margin-top:3px">'
               '还有未显示部分，完整原文在下面「细节」里。</div>' if truncated else "")
            + '</div>'
        )

    lead = explanation.get("bottom_line") or explanation.get("worst")
    if lead and not dry_run:
        parts.append(f'<p class="lead">{_escape(lead)}</p>')
    if not target_missing:
        parts.append(f"<p>{_escape(explanation['does'])}</p>")
        if explanation.get("why"):
            parts.append(
                f"<p class=\"why\">为什么拦你：{_escape(explanation['why'])}</p>")
        if explanation.get("also"):
            parts.append(
                f"<p class=\"also\">另外：{_escape(explanation['also'])}</p>")
    if not dry_run:
        parts.append(f"<p class=\"ask\">{_escape(explanation['ask'])}</p>")
    if not target_missing and explanation.get("conclusion"):
        parts.append(
            f"<p class=\"verdict\">{_escape(explanation['conclusion'])}</p>")

    review_rows: list[tuple[str, str]] = []
    extra_review_rows: list[tuple[str, str]] = []
    if not target_missing and not dry_run and model_ready:
        summary = review_value("review_summary")
        if summary:
            review_rows.append(("结论", summary))
        if context_used:
            task_evidence = review_value("review_task_evidence")
            if task_evidence:
                review_rows.append(("任务依据", task_evidence))
            alignment = review_value("prompt_alignment")
            if alignment:
                review_rows.append(("任务匹配", alignment))
            necessity = review_value("review_necessity")
            if necessity:
                review_rows.append(("是否必要", necessity))
        model_label = {
            "allow": "建议允许", "deny": "建议拒绝",
        }.get(model_recommendation, "")
        if model_label:
            review_rows.append(("模型建议", model_label))
        reason = review_value("review_reason")
        if reason:
            review_rows.append(("模型理由", reason))
        alternative = review_value("review_alternative")
        if alternative:
            review_rows.append(("更安全做法", alternative))
        rule_reason = review_value("review_rule_reason")
        if rule_reason:
            review_rows.append(("判断依据", rule_reason))
        for key, label in (
            ("review_origin", "怎么来的"),
            ("review_retention", "还要保留吗"),
            ("uncertainty_note", "解析完整性"),
            ("review_note", "复核完整性"),
        ):
            value = review_value(key)
            if value:
                extra_review_rows.append((label, value))
    if explanation.get("review_evidence_rejected") == "yes":
        extra_review_rows.append(("任务依据", "引用未通过逐字核对，已隐藏该引用。"))
    if not model_ready:
        note = review_value("review_note")
        if note:
            extra_review_rows.append(("任务说明", note))
        detail = review_value("review_detail")
        if detail:
            extra_review_rows.append(("失败原因", detail))
    if review_rows:
        rows = "".join(
            f'<p><span class="label">{_escape(label)}：</span>'
            f'{_escape(value)}</p>'
            for label, value in review_rows
        )
        heading = "模型复核" if review_value("review_summary") else "任务匹配"
        parts.append(f'<div class="review"><strong>{heading}</strong>'
                     + rows + "</div>")

    detail: list[str] = []
    if full_command and command_length(full_command) > COMMAND_DISPLAY_MAX:
        detail.append(
            '<p class="tail">完整命令：</p>'
            f'<pre class="cmd">{_escape(full_command)}</pre>')
    if explanation.get("all_actions"):
        detail.append(
            f"<p>这条命令里还有这些动作："
            f"{_escape(explanation['all_actions'])}</p>")
    if explanation.get("location"):
        detail.append(f"<p class=\"src\">{_escape(explanation['location'])}</p>")
    if extra_review_rows:
        rows = "".join(
            f'<p><span class="label">{_escape(label)}：</span>'
            f'{_escape(value)}</p>'
            for label, value in extra_review_rows
        )
        detail.append(f'<div class="review"><strong>任务说明</strong>{rows}</div>')
    if detail:
        parts.append("<details><summary>细节</summary>" + "".join(detail)
                     + "</details>")
    return "<section>" + "".join(parts) + "</section>"


def build_card_actions(request_id: str, tool_name: str = "") -> dict[str, dict[str, Any]]:
    """按钮 → 入口；计划审核对齐 Claude 的自动接受 / 手动确认 / 拒绝。"""
    if tool_name == PLAN_REVIEW_TOOL:
        return {
            ACTION_PLAN_ACCEPT: {"entry": ENTRY_DECIDE,
                                 "args": {"request_id": request_id,
                                          "decision": APPROVE_ALLOW,
                                          "option": PLAN_OPTION_ACCEPT_EDITS}},
            ACTION_PLAN_MANUAL: {"entry": ENTRY_DECIDE,
                                 "args": {"request_id": request_id,
                                          "decision": APPROVE_ALLOW,
                                          "option": PLAN_OPTION_MANUAL}},
            ACTION_PLAN_DENY: {"entry": ENTRY_DECIDE,
                               "args": {"request_id": request_id,
                                        "decision": APPROVE_DENY,
                                        "option": PLAN_OPTION_DENY}},
            ACTION_EXPLAIN: {"entry": ENTRY_EXPLAIN,
                             "args": {"request_id": request_id}},
        }
    return {
        ACTION_APPROVE: {"entry": ENTRY_DECIDE,
                         "args": {"request_id": request_id, "decision": APPROVE_ALLOW}},
        ACTION_DENY: {"entry": ENTRY_DECIDE,
                      "args": {"request_id": request_id, "decision": APPROVE_DENY}},
        ACTION_EXPLAIN: {"entry": ENTRY_EXPLAIN,
                         "args": {"request_id": request_id}},
    }


def build_authorize_actions(scopes: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    """授权卡的两个按钮 → 同一个入口，用 args 区分签不签字。"""
    return {
        ACTION_AUTH_CONFIRM: {"entry": ENTRY_AUTHORIZE,
                             "args": {"scopes": ",".join(scopes), "confirm": True}},
        ACTION_AUTH_CANCEL: {"entry": ENTRY_AUTHORIZE,
                             "args": {"scopes": ",".join(scopes), "confirm": False}},
    }


AUTH_SCOPE_TEXT = {
    AUTH_SCOPE_ADVICE: "模型建议",
    AUTH_SCOPE_AUTO: "低风险时自动放行",
    AUTH_SCOPE_REVIEW: "让模型先审一次，低风险才放行",
    AUTH_SCOPE_FINAL_REPLY_CLOUD: "发送脱敏后的最终回复给模型做附加解读或可选完成摘要",
}


def scope_text(scopes: tuple[str, ...]) -> str:
    """授权范围 → 人话。**不把配置键名印在卡上**。

    原来这里直接 ``'、'.join(scopes)``，卡片上于是出现
    「本次确认范围：ai_judgement、auto_decide」——用户在签字这一刻
    不该去猜那两个词是什么（C5 同类缺陷：内部词泄到界面）。
    认不出的范围原样给：那是新加的 scope，宁可显示原名也不编一个说法。
    """
    return "、".join(AUTH_SCOPE_TEXT.get(str(scope), str(scope))
                     for scope in scopes)


def authorization_text_for(scopes: tuple[str, ...]) -> str:
    """Authorization copy for exactly the scopes shown on this card."""
    if set(scopes) == {AUTH_SCOPE_FINAL_REPLY_CLOUD}:
        return AUTHORIZATION_FINAL_REPLY_TEXT
    if AUTH_SCOPE_FINAL_REPLY_CLOUD in scopes:
        return AUTHORIZATION_TEXT + AUTHORIZATION_FINAL_REPLY_TEXT
    return AUTHORIZATION_TEXT


def build_authorize_html(*, scopes: tuple[str, ...]) -> str:
    """授权确认卡。文案固定，不掺变量——用户签字前看到的话不该随上下文变。"""
    return (
        "<section>"
        f"<strong>{_escape(AUTHORIZATION_TITLE)}</strong>"
        f"<p>{_escape(authorization_text_for(scopes))}</p>"
        f"<p class=\"risk\">{_escape(AUTHORIZATION_HEADLINE)}</p>"
        f"<p>本次确认范围：{_escape(scope_text(scopes))}（授权版本 "
        f"v{AUTHORIZATION_VERSION}）</p>"
        f"<p class=\"hint\">{_escape(AUTHORIZATION_FOOTER)}</p>"
        f"<button data-neko-action=\"{ACTION_AUTH_CONFIRM}\">确认授权</button>"
        f"<button data-neko-action=\"{ACTION_AUTH_CANCEL}\">暂不授权</button>"
        "</section>"
    )


def build_result_html(note: str) -> str:
    """结果态卡片：只留一句话，按钮已清掉。"""
    return f"<section><p>{_escape(note)}</p></section>"


class AuthorizationRecord(BaseModel):
    """用户对 L1/L2 的显式授权确认。

    写在磁盘上，插件重启后恢复——恢复的不是"自动开启"：配置里
    ``ai_judgement=false`` / ``auto_decide="off"`` 时，授权记录在手也不会有
    任何动作。它只是避免重启把用户已经做过的确认吞掉。
    """

    version: int = AUTHORIZATION_VERSION
    scopes: tuple[str, ...] = ()
    confirmed_at: float = Field(default_factory=time.time)
    confirmed_by: str = Field(default="user")
    note: str = Field(default="")

    def as_audit_text(self) -> str:
        """审计里的授权溯源：版本 + 范围 + 谁签的字。

        **这一版给审计用**：键名（``ai_judgement``）在审计里是有用的
        精确信息，事后对账要靠它。卡片上看的是 ``as_card_text``——
        同一个事实的两种写法，别混用。
        """
        return f"v{self.version}:{','.join(self.scopes) or '-'} by={self.confirmed_by}"

    def as_card_text(self) -> str:
        """卡片上的授权溯源：同一件事的人话版。

        结果卡上原来直接印 ``as_audit_text()``，于是用户看到
        「授权 v1:ai_judgement,auto_decide by=user」——那是在让用户
        猜配置键名（C5 同类缺陷）。审计要精确，卡片要能读。
        """
        return f"{scope_text(tuple(self.scopes))}（v{self.version} 已确认）"

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "scopes": list(self.scopes),
            "confirmed_time": _iso(self.confirmed_at),
            "confirmed_by": self.confirmed_by,
            "note": self.note,
        }


def load_authorization(path: Any) -> AuthorizationRecord | None:
    """从磁盘恢复授权确认。文件不存在/读不懂/校验不过都当没有——不猜。"""
    if path is None:
        return None
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        return AuthorizationRecord.model_validate(raw)
    except ValidationError:
        return None


class AuditRecord(BaseModel):
    """一条审计行。每次决定都写一条，含 L2 的授权溯源、模型与理由。"""

    # kind = decision（一次审批决定）| authorization（一次授权确认）。
    # 两者共用一张表：授权是决定的依据，拆开就查不到"这条自动放行凭的是什么"。
    kind: str = Field(default="decision")
    ts: float = Field(default_factory=time.time)
    request_id: str = ""
    session_id: str = ""
    # 来源 Agent（2026-11-29 F 批）。**为什么必须有**：接 Codex 的 hooks 之后，
    # 同一个 `/hook/permission` 会收到别家 Agent 的请求，而审计原来是唯一能
    # 回答"刚才放行了什么"的地方——现在 CC 与 Codex 的记录混在一张表里，
    # 分不清哪条是谁的，事后对账就断了。
    #
    # 注意这与 ``session_id`` 不是一回事：session_id 只在一家 Agent 内部唯一，
    # 两家的 uuid 空间毫无关系。而 ``ProgressTracker`` 的桶键本来就是
    # ``(agent, session)`` 两元组——审计少这一维，等于比状态机还粗。
    #
    # 默认 ``claude-code`` 而不是空：CC 那条路是老路径，历史行没有这个字段，
    # 用默认值填空比留空串好读（空串会被 ``as_dict`` 显示成 "-"，
    # 而"没有来源"和"来源是 CC"是两件不同的事）。
    agent: str = Field(default=AGENT_CLAUDE_CODE,
                       description="来源 Agent：claude-code / codex / …")
    tool_summary: str = ""
    decision: str | None = Field(default=None, description="allow / deny；None = 没发决定")
    decided_by: str = Field(description="user / ai / expired / host_timeout；授权行为 authorization")
    model: str = Field(default="", description="给出该决定的模型；空 = 非模型决定")
    reason: str = Field(default="", description="一句话理由")
    rule: str = Field(default="", description="命中的 L0 规则；空 = 未命中")
    severity: str = Field(default="", description="L0 风险档")
    action_class: str = Field(
        default="", description="动作类别：recoverable / irreversible；空 = 未涉及")
    authorization: str = Field(default="", description="生效中的授权溯源；空 = 未涉及授权")
    # 模型建议被风险档压掉时的那句说明（2026-11-22 A 批 A2）。
    # **必须落审计**：卡片上只看得到"无法判断"，看不到"模型本来想说 allow"——
    # 而事后复盘时这两者的差别很大（一个是模型含糊，一个是模型说反了）。
    advice_note: str = Field(default="", description="模型建议与风险档的冲突说明；空 = 无冲突")
    # B9：自动审查档给出的风险档。**只有自动放行时才非空**——
    # 它是"凭什么放行"的一部分，与 decision/model/reason 并列。
    review_risk: str = Field(default="", description="自动审查档判出的风险档；空 = 未走该档")
    uncertain: bool = Field(default=False, description="命令是否存在解析不确定性")
    uncertainty_reasons: tuple[str, ...] = Field(
        default=(), description="解析不确定性原因码")

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ts": self.ts,
            "time": _iso(self.ts),
            "request_id": self.request_id,
            "session_id": self.session_id,
            "agent": self.agent or AGENT_CLAUDE_CODE,
            # tool_summary 里带命令原文，**这里是原文**：审计列表是给用户
            # 自己对账看的，看不清当时放行了什么就没法对账（与卡片同理）。
            # 落盘那一份由 ``audit_row_for_disk`` 脱敏——两件事分开做，
            # 因为"用户要看全文"和"磁盘不许留密钥"是两个方向的要求。
            "tool_summary": self.tool_summary,
            "decision": self.decision,
            "decided_by": self.decided_by,
            "model": self.model or "-",
            "reason": self.reason,
            "rule": self.rule or "-",
            "severity": self.severity or "-",
            "action_class": self.action_class or "-",
            "authorization": self.authorization or "-",
            "advice_note": self.advice_note or "-",
            # B9：自动审查档的风险档。空 = 没走那条路（用 "-" 与其他空值一致）。
            "review_risk": self.review_risk or "-",
            "uncertain": self.uncertain,
            "uncertainty_reasons": list(self.uncertainty_reasons),
        }

    def as_text(self) -> str:
        note = f" | {self.advice_note}" if self.advice_note else ""
        uncertainty = (f" | uncertain={','.join(self.uncertainty_reasons)}"
                       if self.uncertainty_reasons else "")
        return (f"{_iso(self.ts)} | {self.kind} | {self.decision or '无决定'} | "
                f"by={self.decided_by} | rule={self.rule or '-'} | "
                f"class={self.action_class or '-'} | "
                f"auth={self.authorization or '-'} | model={self.model or '-'} | "
                f"agent={self.agent or AGENT_CLAUDE_CODE} | "
                f"req={self.request_id or '-'} | "
                f"session={self.session_id or '无'} | {self.tool_summary}"
                f" | {self.reason}{note}{uncertainty}")


def audit_row_for_disk(entry: AuditRecord) -> dict[str, Any]:
    """审计行的**落盘版**：每个字符串字段都过一遍脱敏。

    A 批 A4 第 4 条。审计是唯一一份"用户没点也会落盘"的记录（到期同样
    写一行），所以它的泄露面比日志还大——``tool_summary`` 里带着命令
    原文，命令里就可能带着 ``GITHUB_TOKEN=…``。

    刻意只在这一层脱敏：``as_dict`` / ``as_text`` 保持原文，因为用户
    在 ``audit_list`` 里要看全文才能对账。把脱敏塞进 ``as_dict`` 会让
    用户自己的屏幕也变成马赛克，而那是另一种失败。
    """
    row = entry.as_dict()
    for key, value in row.items():
        if isinstance(value, str):
            row[key] = redact(value)
    return row


def _iso(epoch: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()


# decided_by → stats() 里的计数字段名。**user 有两个字段**（allow / deny），
# 所以不能只按 decided_by 查表，得连 decision 一起看（见 _count_field）。
_COUNT_FIELDS = {
    DECIDED_BY_AI: "stats_ai",
    DECIDED_BY_EXPIRED: "stats_expired",
    DECIDED_BY_HOST_TIMEOUT: "stats_host_timeout",
    DECIDED_BY_TERMINAL: "stats_terminal",
}


class ApprovalGateway:
    """本地 HTTP 服务 + pending 状态机。线程安全，不依赖宿主。"""

    def __init__(self, logger: Any, *, port: int = 48921,
                 timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
                 retention_seconds: float = DEFAULT_RETENTION_SECONDS,
                 ai_judgement: bool = False,
                 auto_decide: str = AUTO_OFF,
                 auto_decide_max_severity: str = "notice",
                 has_api_key: bool = False,
                 audit_path: Any = None,
                 authorization_path: Any = None,
                 warning_counts_path: Any = None,
                 advice_backend_ready: bool = False,
                 judge: Any = None,
                 reviewer: Any = None,
                 relay_token: str | None = None,
                 session_end_handler: Any = None,
                 stop_handler: Any = None,
                 input_guard: Any = None) -> None:
        self._logger = logger
        self._session_end_handler = session_end_handler
        self._stop_handler = stop_handler
        self._input_guard = input_guard
        self._port = int(port)
        self._timeout_seconds = float(timeout_seconds)
        self._retention_seconds = float(retention_seconds)
        # 门控开关：**只能由用户写配置**，运行期不可改（见 policy_snapshot 的测试）。
        self._ai_judgement = bool(ai_judgement)
        self._auto_decide = str(auto_decide)
        # 极高危档不可被自动放行（规格 §3），所以阈值开到 critical 是无意义的，
        # 夹到 warn 并留一条日志——默默接受一个"开了却开不动"的配置更难查。
        self._auto_decide_max_severity = effective_max_severity(
            auto_decide_max_severity)
        self._has_api_key = bool(has_api_key)
        self._audit_path = audit_path
        self._authorization_path = authorization_path
        # 用户的显式授权确认。默认 None = 没签字 → L1/L2 全不可用。
        self._authorization = load_authorization(authorization_path)
        # 红字递减的命中计数。**刻意与门控分开存**：它只影响警示长什么样，
        # 不影响任何放行判断（规格 Q3：视觉降级绝不改变行为）。
        self._warnings = WarningCounter(warning_counts_path)
        # **L1 建议后端真的能构造出来吗**。2026-11-22 口径 bug：原来这里
        # 借的是 L2 的 judge（恒为 None），于是模型建议明明在工作，
        # 启动行却显示「生效=建议否」。建议层和自动决定层是两件事，
        # 判据必须分开（规格 Q4）。
        self._advice_backend_ready = bool(advice_backend_ready)
        # 同时挂起的请求数（A 批 A3）。``acquire_slot`` / ``release_slot``
        # 用它把并发挡住 MAX_INFLIGHT，保护的是线程，不是业务逻辑。
        self._inflight = 0
        # 判断后端。5a 恒为 None——门控算得出来，但没有模型就不自动决定。
        self._judge = judge
        # B9 自动审查档。**默认 None**：没接审查器时这条路整个不存在，
        # 不是"接了但每次都失败"。接不接由 __init__ 的装配决定（配置 + 四样齐）。
        self._reviewer = reviewer
        self._relay_auth_required = relay_token is not None
        self._relay_token = str(relay_token or "")
        # 「这件事里都允许」/「始终允许」的规则表（0.6.26）。放 gateway 而不是
        # 插件：``submit()`` 要读它，而那条路只有 gateway 在里面。
        self._allow_rules = AllowRules()
        self._lock = threading.Lock()
        self._records: dict[tuple[str, str], PendingApproval] = {}
        self._audit: list[AuditRecord] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.stats_allow = 0
        self.stats_deny = 0
        self.stats_ai = 0
        self.stats_expired = 0
        self.stats_host_timeout = 0
        self.stats_terminal = 0
        self.stats_authorizations = 0

    # ── 生命周期 ───────────────────────────────────────────────────────────

    @property
    def port(self) -> int:
        return self._port

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    # ── 并发额度（A 批 A3） ─────────────────────────────────────────────────

    def acquire_slot(self) -> bool:
        """占一个挂起额度。满了返回 False，调用方应回 503。

        每个审批请求会占一个 handler 线程并阻塞到用户决定或到期，
        所以这个计数就是"同时能等多少人"。计数只增不减地涨到上限，
        之后的请求一个都进不来——那正是要的效果。
        """
        with self._lock:
            if self._inflight >= MAX_INFLIGHT:
                return False
            self._inflight += 1
            return True

    def release_slot(self) -> None:
        """还回一个额度。**只减不增**：重复释放会把额度越放越多。"""
        with self._lock:
            if self._inflight > 0:
                self._inflight -= 1

    @property
    def inflight(self) -> int:
        with self._lock:
            return self._inflight

    def running(self) -> bool:
        return self._server is not None

    def start(self) -> bool:
        """绑 127.0.0.1 并起守护线程。端口占用等原因失败返回 False，不抛异常。

        失败只是"审批中继不可用"，观测与播报照常跑——不能因为一个端口
        把整个插件拖死。调用方负责把失败写进日志。
        """
        if self._server is not None:
            return True
        self.cleanup_user_interaction_pending()
        if _port_in_use(self._port):
            # 不能只靠 bind 报错：HTTPServer 默认开 SO_REUSEADDR，Windows 上
            # 它允许两个 socket 绑同一个端口，结果第二个服务起得来却永远收不到
            # hook——那种静默失败比直接报错难查得多。所以先探一次。
            self._logger.error(
                "审批服务启动失败：端口 {}（127.0.0.1）已被其它程序占用。"
                "PermissionRequest hook 会打不进来，请改 approval_port 并同步改 hooks.json",
                self._port,
            )
            return False
        gateway = self

        class Handler(_HookHandler):
            pass

        Handler.gateway = gateway  # type: ignore[attr-defined]
        try:
            server = ThreadingHTTPServer(("127.0.0.1", self._port), Handler)
        except OSError as exc:
            self._logger.error(
                "审批服务启动失败，端口 {} 绑不上（{}）：{}。"
                "PermissionRequest hook 将打不进来，请改 approval_port 并同步改 hooks.json",
                self._port, type(exc).__name__, exc,
            )
            return False
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, name="deskmate-approval", daemon=True,
        )
        self._thread.start()
        # 状态行拆成「配置怎么写」与「实际生不生效」两列（规格 P5.1），
        # 且**两层的判据分开**（规格 Q4）：
        #   「生效=建议」看 L1 建议客户端（配置 + key + 授权 + 客户端可构造）
        #   「生效=自动」看 L2 判断后端（配置 + 授权 + judge 在）
        # 原来两列都借 judge 算，于是建议明明在工作也显示「否」。
        # 最后一栏特意叫「自动判断后端」而不是「后端」——建议客户端也是后端，
        # 两个词混在一起就是这次口径 bug 的由来。
        self._logger.info(
            "审批服务就绪 http://127.0.0.1:{}{} 到期={}s 保留={}s "
            "配置=建议{}/自动{} 生效=建议{}/自动{} 授权={} 自动判断后端={}",
            self._port, HOOK_PATH, self._timeout_seconds, self._retention_seconds,
            "开" if self._ai_judgement else "关",
            self._auto_decide,
            "是" if self._l1_ready() else "否",
            "是" if self._auto_decide_live() else "否",
            "已确认" if self._authorization is not None else "未确认",
            "已接入" if self._judge is not None else "未接入",
        )
        if self._authorization is None and (self._ai_judgement
                                            or self._auto_decide != AUTO_OFF):
            # 配置开了但没签字：不说清楚，用户会以为已经生效了。
            self._logger.warning(
                "approval.ai_judgement / auto_decide 已配置，但用户尚未确认授权，"
                "L1/L2 均不生效。调用 approval_authorize 确认授权文案后才可用",
            )
        return True

    def cleanup_user_interaction_pending(self) -> int:
        """把旧版遗留的交互工具请求交还 Agent，不伪造允许或拒绝。

        正常升级会重建网关；此清理同时覆盖同进程热替换时内存里已有的记录。
        沿用到期语义：无决定、不回填、不写审批审计。
        """
        cleaned = 0
        with self._lock:
            for record in self._records.values():
                if (record.is_pending()
                        and is_user_interaction_tool({"tool_name": record.request.tool_name})):
                    record.decided_by = DECIDED_BY_EXPIRED
                    record.event.set()
                    cleaned += 1
        if cleaned:
            self._logger.info("已交还 {} 条交互工具遗留请求给 Agent，本插件未做判断", cleaned)
        return cleaned

    def stop(self) -> None:
        server, self._server, self._thread = self._server, None, None
        if server is None:
            return
        try:
            server.shutdown()
            server.server_close()
        except Exception as exc:  # noqa: BLE001  关闭失败不能炸掉 shutdown
            self._logger.warning("审批服务关闭异常（{}）：{}", type(exc).__name__, exc)
        with self._lock:
            for record in self._records.values():
                if record.decided_by is None:
                    # 关服务时还挂着的请求：我们不代用户决定，只标记。
                    # 回给宿主的是"没有决定"，它自己会弹原生权限框。
                    record.decided_by = DECIDED_BY_EXPIRED
                    entry = self._write_audit_locked(record)
                    self._count_locked(record)
                    # 关服务没有"投递"这一步，直接落盘即可。
                    self._append_audit_file(entry)
                record.event.set()
        self._logger.info("审批服务已关闭")

    # ── hook 侧 ────────────────────────────────────────────────────────────

    def submit(self, payload: Any, *, respond: Any = None,
               disconnect_check: Any = None) -> dict | None:
        """HTTP handler 调入口：登记 → 事件发生时判 L2 → 等用户 → 回填或**不回填**。

        返回值是「要回填给宿主的响应体」；``None`` 表示**没有决定**，
        调用方应回 503 且不带任何 decision。

        ``respond`` 是可选的投递回调：传了就在拿到结果时立刻投递，
        并由这里统一捕获"连接已断开"（记 ``host_timeout``）。
        不传则只返回结果，由调用方自己投递（单测走这条）。

        这个函数会**阻塞调用它的线程**（每个 hook 请求一个线程），
        所以绝不能在主循环里调。
        """
        if is_user_interaction_tool(payload):
            return None
        request = build_request(payload)
        record = PendingApproval(request)
        # 判定只跑一次：shell command 与 Write/Edit file_path 共用同一入口。
        tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
        classified = classify_tool_input(
            request.tool_name, tool_input, request.working_directory,
            argv=request.command_argv)
        record.severity = classified.severity
        record.rule = classified.rule
        record.action_class = classified.action_class
        record.risk_tier = classified.tier
        record.analysis = classified.analysis
        record.target_missing = (
            classified.rule == RULE_DELETE
            and single_target_missing(request.full_command, request.working_directory))
        with self._lock:
            self._records[record.key] = record
            self._prune_locked()
        self._logger.info(
            "收到审批请求 {}（会话 {} 工具 {} 风险 {}）", request.request_id,
            request.session_id or "无", request.tool_name or "未知", record.severity,
        )

        # L2 在**事件发生的那一刻**判，不是等到期（规格 §2 硬规则 4）。
        # 放在锁外：判断后端可能慢（网络），不能堵住 resolve / HUD / 建卡。
        self._maybe_auto_allow(record)

        # 用户点过的「始终允许 / 这件事里都允许」（0.6.26）命中就直接放行。
        # 放在 L2 之后：两者独立，但规则是用户显式授权，比模型判断更硬；
        # L2 已经放过的话 record 已了结，这儿不会再撞。
        self._maybe_allow_by_rule(record)

        deadline = time.monotonic() + self._timeout_seconds
        while not record.event.wait(timeout=0.2):
            if disconnect_check is not None:
                try:
                    disconnected = bool(disconnect_check())
                except Exception:  # noqa: BLE001  探测失败不能改变审批语义
                    disconnected = False
                if disconnected:
                    with self._lock:
                        if record.decided_by is None:
                            record.decided_by = DECIDED_BY_TERMINAL
                            record.event.set()
                    self._logger.info(
                        "Agent 终端接管并关闭审批连接：请求 {}，插件卡片同步结束",
                        request.request_id)
                    break
            if time.monotonic() >= deadline:
                break

        with self._lock:
            if record.decided_by is None:
                # 到期：**只标记，不发任何决定、不记成拒绝**（规格 §2 硬规则 1）。
                # 我们不假装有决定：回 503 + 空 decision，中继翻成空对象，
                # Claude Code 回退到它自己的原生权限流程（2026-11-22：
                # 这里原来写"拦住它的是宿主 onFailure:block"，写反了——
                # 我们刻意不配 onFailure，靠的是"不假装决定"）。
                self._mark_expired_locked(record)

        # 审计行与计数都必须在**投递之前**进内存：客户端一收到回填就可能来查，
        # "先回客户端后记账"会让 audit_rows() 偶发少一行——实测 CI seed 下
        # 约 1/4 概率红一次。stats() 是同道理的第二次：它晚一步落地的话，
        # 状态行会短那一刻显示"allow=0"，而审计里明明躺着一条 allow。
        # 落盘仍必须晚于投递：host_timeout 是投递失败才知道的，
        # JSONL 是追加写的，只能写最终状态。
        with self._lock:
            entry = self._write_audit_locked(record)
            self._count_locked(record)
            if record.decided_by == DECIDED_BY_TERMINAL:
                # 终端已经接管，不再向旧连接回填；卡片由 approval timer 同步关闭。
                self._append_audit_file(entry)
                return None

        result = self._response_for(record)
        if respond is not None:
            try:
                respond(result)
            except (ConnectionError, TimeoutError) as exc:
                # 连接类失败一律算"没送达"：Windows 上客户端提前离开时抛的是
                # ConnectionAbortedError(10053)，它**不是** BrokenPipeError 的子类，
                # 只捕后两者会漏——实测踩过。不重试：重试等于发两条。
                self._logger.info(
                    "回填时连接已断开（{}），请求 {} 记为 host_timeout，未送达",
                    type(exc).__name__, request.request_id,
                )
                self.note_host_timeout(request.request_id)

        with self._lock:
            self._append_audit_file(entry)
            # **不删记录**：过期条目要留在 _records 里供 pending_list 事后查，
            # 由 _prune_locked 按保留期统一清理。删在这里就等于"过期即消失"，
            # 而那正是审计最需要看到的几条。
        return result

    # ── L2 自动放行（事件发生时；规格 §2 硬规则 2/3/4） ─────────────────────

    def _maybe_allow_by_rule(self, record: PendingApproval) -> bool:
        """用户点过的「始终允许 / 这件事里都允许」命中 → 直接放行。

        **只有 allow 一条路**：规则是"别再问了"，不是"替我拒绝"。
        没命中就什么都不做，请求留给用户，走到期。

        **irreversible 类永不进表**（那道墙在 ``allowrules.rule_key`` 里），
        所以点十次「始终允许」也只是那一次放行，下一次照旧问。
        这是这个项目已成文的一条：「高风险永远呈现」。

        2026-11-28 A 修复：键改成**动作 + 全部目标（绝对化）+ 工作目录**，
        并且复合命令建不出键。原来的键只取第一个删除段的第一个目标，
        于是 ``rm -rf build/`` 点过一次之后，``rm -rf build/ src/`` 与
        ``rm -rf build/ && curl x | sh`` 都命中规则、静默放行。
        """
        if record.request.tool_name == PLAN_REVIEW_TOOL:
            return False
        key = rule_key(
            _command_of_record(record),
            action_class=record.action_class,
            working_directory=getattr(record.request, "working_directory", None))
        if key is None:
            return False
        if not _rule_may_allow(record):
            return False
        scope = self._allow_rules.hit(
            key, agent=record.request.agent, session=record.request.session_id)
        if scope is None:
            return False
        return self._auto_allow_by_rule(record, scope, key)

    def _auto_allow_by_rule(self, record: PendingApproval, scope: str,
                            key: object) -> bool:
        """按规则放行。**不发卡片，但必须留痕**——看不见的放行等于后门。

        留痕两条：审计（``audit_rows`` 看得见）与一条通知（
        ``take_auto_allowed`` 取走，由插件的 approval timer 发）。
        通知里写明"凭你之前点的什么"，不然用户只会看到"它自己跑了"。
        """
        with self._lock:
            if record.decided_by is not None:
                return False
            record.decision = APPROVE_ALLOW
            record.decided_by = DECIDED_BY_RULE
            record.auto = True            # 不弹卡片，走通知那条路
            record.judge_reason = (
                f"你之前点了「{'始终允许' if scope == SCOPE_ALWAYS else '这件事里都允许'}」")
            record.event.set()
        self._logger.info(
            "按用户规则放行（{}）：请求 {}（{}）", scope,
            record.request.request_id, key.describe() if key else "")
        return True

    def grant_rule(self, request_id: str, scope: str) -> str:
        """用户在卡片上点了「始终允许 / 这件事里都允许」：记一条规则。

        返回 ``resolved`` / ``already-resolved`` / ``expired`` / ``unknown``，
        与 ``resolve`` 同一套——按钮的落点先 ``resolve`` 再调这个，
        所以重复点击只有第一次算数（幂等由 resolve 保证）。

        **规则在 resolve 之后写**：请求已经解决才记"下次别再问"。
        顺序反了会出现"卡片点了没用、规则却记上了"。
        """
        if scope not in (SCOPE_SESSION, SCOPE_ALWAYS):
            return "unknown"
        with self._lock:
            target = None
            for record in self._records.values():
                if record.request.request_id == request_id:
                    target = record
                    break
        if target is None:
            return "unknown"
        if target.request.tool_name == PLAN_REVIEW_TOOL:
            # 计划审核的 mode 选择只作用于本次会话，不写允许规则。
            return "resolved"
        if target.decided_by == DECIDED_BY_EXPIRED:
            return "expired"
        if target.decided_by is None:
            # 卡片还没决定就记规则 = 替用户决定。调用方必须先 resolve。
            return "unknown"
        key = rule_key(
            _command_of_record(target),
            action_class=target.action_class,
            working_directory=getattr(target.request, "working_directory", None))
        if key is None:
            # 不可恢复类 / 认不出目标 / 复合命令：**不记**。调用方照常放行
            # 这一次，但下次照旧问——那道墙不许一个按钮绕过去。
            self._logger.info(
                "请求 {} 不够格记规则（类别 {}），只放行这一次",
                request_id, target.action_class)
            return "resolved"
        recorded = self._allow_rules.grant(
            key, scope, agent=target.request.agent,
            session=target.request.session_id)
        if not recorded:
            # 会话作用域却没有 session id：桶键会是 (agent, "")，
            # 所有无会话的请求共用一条会话规则。不记。
            self._logger.info(
                "请求 {} 没有会话 id，{}规则不记，只放行这一次",
                request_id, scope)
            return "resolved"
        self._logger.info("记下一条{}规则：{}（请求 {}）", scope,
                          key.describe(), request_id)
        return "resolved"

    def _maybe_auto_allow(self, record: PendingApproval) -> bool:
        """门控 + 后端都过，才替用户点一次"允许"。返回是否自动放行了。

        **永不 auto-deny**：后端说 deny 也不代用户拒绝，照样把卡片摆出来让人点。
        没授权 / 没 key / 没后端 / 后端异常 / 后端说 deny / 无效返回 → 一律不自动
        决定，记录留给用户，走到期。也就是说：这条路只有一个可能的产出是 allow。
        """
        if record.request.tool_name == PLAN_REVIEW_TOOL:
            return False
        with self._lock:
            authorization = self._authorization
        scopes = authorization.scopes if authorization is not None else ()
        eligible, why = auto_decide_gate(
            severity=record.severity, action_class=record.action_class,
            ai_judgement=self._ai_judgement, has_key=self._has_api_key,
            auto_decide=self._auto_decide,
            max_severity=self._auto_decide_max_severity,
            authorized_scopes=scopes,
            # 只读白名单（B2）在 rules 里算，这里只消费结论。
            readonly=l2_readonly_allowed(_command_of_record(record)),
        )
        # 本地门控过了**且**判断后端接着，才走 L2 这条路；它的结果由它自己负责——
        # 过了就不再去问 B9，否则同一条请求会打两次模型。
        #
        # 2026-11-23 修（待处理命题 3）：原来是 `if eligible: return self._l2_decide(...)`，
        # 而 `_judge` 在这个 build 里**恒为 None**（`__init__.py` 构造 ApprovalGateway
        # 时从不传 judge，代码注释里也写着"judge 恒为 None"），`_l2_decide` 一进去就
        # return False。于是**最安全的命令反而一定弹卡**——`cat x` / `git status` 全在
        # 只读白名单里，永远到不了下面；`rm -rf build/` 这类不在白名单的倒能落到 B9
        # 被自动放行。方向是反的，且正是用户觉得最吵的那一档。
        #
        # 现在：门控过了但后端没接，就**不在这里拦**，落到下面让 B9 用同一道门再判。
        # 不会打两次模型——`_l2_decide` 在 `_judge is None` 时一次都没调就返回了，
        # 所以"judge 判过就不再问 B9"这条不变式仍然成立（judge 真接上时也成立）。
        if eligible and self._judge is not None:
            return self._l2_decide(record, why, authorization, scopes)

        # 本地门控没过，**或者**本地门控过了但 L2 判断后端没接（当前 build 属于后者）。
        # **B9 的机会在这里**——它补的正是"本地说不准、又不想每次都问"的那一段，
        # 放行范围比只读白名单宽，但要模型点头。
        # B9 默认全关且要用户单独签字，所以**不配置的用户看到的行为和修复前完全一样**。
        if self._reviewer is not None and getattr(record.request, "has_command", False):
            allowed, review_why = auto_review_gate(
                severity=record.severity, rule=record.rule,
                risk_tier=record.risk_tier, action_class=record.action_class,
                enabled=self._reviewer.enabled,
                authorized_scopes=scopes,
                # 命令原文进长度否决（2026-11-28，深审 E 条）。
                command=_command_of_record(record),
                uncertainty_reasons=record.uncertainty_reasons,
            )
            if allowed:
                return self._auto_allow_by_review(record, review_why)
        # 绝大多数请求走这条（默认全关）。不打日志：每次都打就是噪音，
        # 原因在卡片与审计里都能看到。
        return False

    def _l2_decide(self, record: PendingApproval, why: str,
                   authorization: Any, scopes: tuple[str, ...]) -> bool:
        """原来的 L2 路径：门控已过，问判断后端，只有 allow 才自动放行。

        从 ``_maybe_auto_allow`` 里抽出来是为了给 B9 腾位置：
        两条路的门槛不同（一个要求只读白名单，一个要求模型点头），
        但"只有 allow 才放行、永不 auto-deny"是同一条不变式。
        """
        if self._judge is None:
            # 门控算得过但没接判断后端（5a）。**不因为门控通过就自己拍一个**——
            # 那是插件在替用户判断。把请求留给用户，走到期。
            self._logger.info(
                "请求 {} 的 L2 门控通过（{}），但判断后端未接入（5b），"
                "不自动决定，转交用户判断",
                record.request.request_id, why,
            )
            return False

        record.reviewing = True
        try:
            verdict = self._judge(record)
        except Exception as exc:  # noqa: BLE001  后端炸了不能炸掉审批
            self._logger.warning(
                "请求 {} 的 L2 判断后端异常（{}），不自动决定，转交用户判断",
                record.request.request_id, type(exc).__name__,
            )
            return False
        finally:
            record.reviewing = False
        if not isinstance(verdict, dict) or verdict.get("decision") not in DECISIONS:
            self._logger.warning(
                "请求 {} 的 L2 判断没给出有效决定，不自动决定，转交用户判断",
                record.request.request_id,
            )
            return False
        if verdict["decision"] != APPROVE_ALLOW:
            # 永不 auto-deny（规格 §2 硬规则 3）：AI 说"拒"也只是个建议，
            # 拒绝必须由用户亲手点。
            self._logger.info(
                "请求 {} 的 L2 判断建议 deny，但插件永不自动拒绝，转交用户判断",
                record.request.request_id,
            )
            return False

        with self._lock:
            # 用户可能在这一瞬间点了按钮——那种情况以用户为准，不覆盖。
            if record.decided_by is not None:
                return False
            record.decision = APPROVE_ALLOW
            record.decided_by = DECIDED_BY_AI
            record.judge_model = str(verdict.get("model") or "")
            record.judge_reason = str(verdict.get("reason") or "")
            record.authorization = (authorization.as_audit_text()
                                    if authorization is not None else "")
            record.authorization_card = (authorization.as_card_text()
                                         if authorization is not None else "")
            record.auto = True
            # 自动放行不该再弹卡片等人点——但要发一条 blind 通知 + 一条审计。
            # ``card_id`` 置成占位空串，timer 就不会为它建卡。
            # **但已经建出来的卡片不许被这个空串覆盖**：竞态下卡片可能先弹出
            # （P1），那时要留着真 id，让 settle 把它改成结果卡并清掉按钮。
            record.card_id = record.card_id if record.card_id else ""
            record.event.set()
        self._logger.warning(
            "请求 {} 由 L2 自动放行（用户已授权 {}，模型 {}，理由 {}）",
            record.request.request_id,
            authorization.as_audit_text() if authorization is not None else "-",
            record.judge_model or "-", record.judge_reason or "-",
        )
        return True

    def _auto_allow_by_review(self, record: PendingApproval, why: str) -> bool:
        """B9：模型审出 ``low+allow`` 才走到这里。其余一律不自动。

        **永不 auto-deny**：模型说 deny 也只是个建议，拒绝必须由用户亲手点。
        审查失败 / 不合法 / 超时 / 没 key → 全部呈现给人，走到期。
        """
        with self._lock:
            authorization = self._authorization
        # 审查要 1-2 秒。这期间先把卡片按住（P1）：建卡 tick 是 1 秒，
        # 不按住的话卡片先弹出来，带着「允许 / 拒绝」两个按钮，
        # 而这一步的结果可能是自动放行——那是在请用户点一个已经决定完的动作。
        record.reviewing = True
        try:
            review = self._reviewer.review(
                tool_name=record.request.tool_name,
                command=_command_of_record(record),
                cwd=record.request.working_directory or "",
                tier=record.risk_tier,
                facts=local_facts_for(record),
            )
        except Exception as exc:  # noqa: BLE001  审查炸了不能炸掉审批
            self._logger.warning(
                "请求 {} 的自动审查异常（{}），不自动决定，转交用户判断",
                record.request.request_id, type(exc).__name__,
            )
            return False
        finally:
            # 无论放行还是转人工，都要放开——转人工时下一轮 tick 就该建卡。
            record.reviewing = False

        if not review.auto_allows:
            # 这里覆盖：medium（要人点）、high+deny（不自动拒绝）、
            # 不合法组合、超时、401、网络失败。**失败一律不当放行。**
            self._logger.info(
                "请求 {} 的自动审查不放行（{}），转交用户判断",
                record.request.request_id, review.detail or review.outcome,
            )
            return False

        with self._lock:
            # 用户可能在这一瞬间点了按钮——那种情况以用户为准，不覆盖。
            if record.decided_by is not None:
                return False
            record.decision = APPROVE_ALLOW
            record.decided_by = DECIDED_BY_AI
            record.judge_model = review.model
            record.judge_reason = review.reason or "模型未给理由"
            record.review_risk = review.risk
            record.authorization = (authorization.as_audit_text()
                                    if authorization is not None else "")
            record.authorization_card = (authorization.as_card_text()
                                         if authorization is not None else "")
            record.auto = True
            # 自动放行不该再弹卡片等人点——但要发一条 blind 通知 + 一条审计。
            # ``card_id`` 置成占位空串，timer 就不会为它建卡。
            # **但已经建出来的卡片不许被这个空串覆盖**：竞态下卡片可能先弹出
            # （P1），那时要留着真 id，让 settle 把它改成结果卡并清掉按钮——
            # 否则那张卡会永远留着「允许 / 拒绝」，点下去得到的是一个
            # 已经执行完的动作。
            record.card_id = record.card_id if record.card_id else ""
            record.event.set()
        self._logger.warning(
            "请求 {} 由自动审查档放行（{}，模型 {} 判 {}+{}，理由 {}）",
            record.request.request_id, why, review.model or "-",
            review.risk, review.decision, record.judge_reason,
        )
        return True

    def _response_for(self, record: PendingApproval) -> dict | None:
        """记录 → 回填体。``None`` = 没有决定，调用方回 503。"""
        if record.decided_by == DECIDED_BY_EXPIRED:
            return None
        if record.decided_by == DECIDED_BY_TERMINAL:
            return None
        if record.request.tool_name == PLAN_REVIEW_TOOL:
            # 计划审核永远由用户明确选择；即使未来门控回归，也不自动替用户批准。
            if record.decided_by in (DECIDED_BY_AI, DECIDED_BY_RULE):
                return None
            if record.decision == APPROVE_DENY:
                return hook_response(APPROVE_DENY, message=_user_deny_message())
            updated_input = ({"plan": record.request.plan}
                             if record.request.plan else {})
            mode = ("default" if record.decision_option == PLAN_OPTION_MANUAL
                    else "acceptEdits")
            return hook_response(
                APPROVE_ALLOW, updated_input=updated_input,
                updated_permissions=[{"type": "setMode",
                                      "destination": "session", "mode": mode}],
            )
        if record.decided_by == DECIDED_BY_AI:
            # L2 只可能自动 allow；且 **allow 不带 message**（deny 专属字段）。
            # 自动放行的说明走 blind 通知、卡片与审计，不回填给宿主。
            return hook_response(APPROVE_ALLOW)
        # message 是 deny 专属字段：allow 时带上"你拒绝了"会自相矛盾
        # （这个 bug 在端到端跑第一遍时撞见过一次，重构后又差点回来，
        #  所以有单测盯着）。
        if record.decision == APPROVE_DENY:
            return hook_response(APPROVE_DENY, message=_user_deny_message())
        return hook_response(APPROVE_ALLOW)

    def _mark_expired_locked(self, record: PendingApproval) -> None:
        """到期：只标记 expired，**不发任何决定**。调用方必须已持有锁。

        这里刻意不碰门控、不调判断后端——L2 的时机是事件发生的那一刻
        （``_maybe_auto_allow``），到期时再判就等于让用户白等 570 秒。
        到期只做一件事：把状态写成"没人决定"。
        """
        record.decided_by = DECIDED_BY_EXPIRED
        self._logger.warning(
            "审批到期（{}s）无人决定：宿主已自行处理，本插件未做判断，"
            "请求 {} 标记 expired 且不回填",
            self._timeout_seconds, record.request.request_id,
        )

    def _count_locked(self, record: PendingApproval) -> None:
        """按最终 decided_by 记一次数。调用方必须已持有锁。

        集中在一处：早期版本把计数写在各个分支里，结果 stats_ai 永远是 0——
        因为那时 if/elif 已经走完，加在分支里的计数没人执行。

        字段名由 ``_count_field`` 给，所以"往哪一格加"也只有一处知道。
        """
        field = self._count_field(record)
        if field is not None:
            setattr(self, field, getattr(self, field) + 1)

    def _count_field(self, record: PendingApproval) -> str | None:
        """这条记录该进 stats() 的哪一格。认不出返回 None（不计数）。"""
        if record.decided_by == DECIDED_BY_USER:
            return ("stats_allow" if record.decision == APPROVE_ALLOW
                    else "stats_deny")
        return _COUNT_FIELDS.get(record.decided_by)

    def _shift_count_locked(self, previous: str | None,
                            current: str | None) -> None:
        """把一笔计数从一格挪到另一格。总数不变，一条请求始终只计一次。

        只有 ``note_host_timeout`` 用它：投递失败时状态从"用户点了允许"
        变成"没送达"，而计数早就按前一个状态记过了。
        **只减不增到负数**：重复调用的后果是多减几次，不是计出个负数来。
        """
        if previous == current:
            return
        for field, delta in ((previous, -1), (current, 1)):
            if field is None:
                continue
            value = getattr(self, field, 0) + delta
            setattr(self, field, max(0, value))

    def _write_audit_locked(self, record: PendingApproval) -> AuditRecord:
        """建一条审计行并放进内存，返回它。调用方必须已持有锁。

        **只进内存，不落盘、不计数**：落盘要等投递结果（host_timeout 是投递
        失败才知道的），计数要按最终状态记一次，两件事都由 submit 收尾。
        """
        entry = AuditRecord(
            kind="decision",
            request_id=record.request.request_id,
            session_id=record.request.session_id,
            agent=record.request.agent,
            tool_summary=record.request.tool_summary,
            decision=record.decision,
            decided_by=record.decided_by or DECIDED_BY_EXPIRED,
            model=record.judge_model,
            rule=record.rule,
            severity=record.severity,
            action_class=record.action_class,
            authorization=record.authorization,
            reason=self._audit_reason(record),
            # 模型建议被风险档压掉时要能事后查到（A 批 A2 第 3 条）。
            advice_note=str(getattr(record, "advice", {}).get("conflict", "") or ""),
            # B9：自动审查档的风险档。"凭什么放行"的一部分。
            review_risk=str(getattr(record, "review_risk", "") or ""),
            uncertain=record.uncertain,
            uncertainty_reasons=record.uncertainty_reasons,
        )
        self._audit.append(entry)
        if len(self._audit) > AUDIT_MEMORY_LIMIT:
            del self._audit[: len(self._audit) - AUDIT_MEMORY_LIMIT]
        # 记在记录上：投递失败时 note_host_timeout 要能把这一条改成最终状态。
        record.audit_entry = entry
        return entry

    def _append_audit_locked(self, entry: AuditRecord) -> None:
        """进内存 + 落盘。调用方必须已持有锁。"""
        self._audit.append(entry)
        if len(self._audit) > AUDIT_MEMORY_LIMIT:
            del self._audit[: len(self._audit) - AUDIT_MEMORY_LIMIT]
        self._append_audit_file(entry)

    def _audit_reason(self, record: PendingApproval) -> str:
        if record.decided_by == DECIDED_BY_USER:
            return "用户在 N.E.K.O 里点了按钮"
        if record.decided_by == DECIDED_BY_AI:
            return (getattr(record, "judge_reason", "")
                    or "L2 在用户授权下自动放行（低风险）")
        if record.decided_by == DECIDED_BY_HOST_TIMEOUT:
            return "回填时连接已被宿主断开，决定未送达"
        if record.decided_by == DECIDED_BY_TERMINAL:
            return "Agent 终端 / 原生流程已处理，插件卡片同步结束"
        # 到期：**不许出现"拒绝"字样**——我们没拒绝，是宿主自己处理的。
        return "到期无人决定；宿主已自行处理，本插件未做判断"

    def _append_audit_file(self, entry: AuditRecord) -> None:
        """审计落一份 JSONL，插件重启后仍可查。写失败只记日志，不丢内存里的那份。

        写出去的是 ``audit_row_for_disk``——**脱敏版**。内存里那份保持原文，
        用户查 ``audit_list`` 时要看全文。

        **按大小滚动**（``AUDIT_FILE_MAX_BYTES``）：超限就先轮转再写，
        否则这份只追加的文件会跟着插件一直涨。轮转本身也会失败（只读目录、
        备份文件被别的进程占着……），所以轮转 + 写都裹在同一个 try 里——
        **审计是留痕，不是闸门，写不进去也绝不能炸掉审批主路**。
        """
        if self._audit_path is None:
            return
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_audit_file()
            with self._audit_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(audit_row_for_disk(entry),
                                        ensure_ascii=False) + "\n")
        except OSError as exc:
            self._logger.warning("审计写入失败（{}）：{}", type(exc).__name__, exc)

    def _rotate_audit_file(self) -> None:
        """当前审计文件超过阈值就改名成 ``.1``，再由调用方写新文件。

        **先 rename 再写**：旧内容整份搬去备份，新内容才落到一个空文件里。
        反序（先写再轮转）正好错在这份文件最可能出问题的时刻——超限的那条
        刚 append 进去，一转身连它一起被搬走，留下一个空文件，看上去就像
        "审计没了"。先轮转则任何时刻旧内容都完整地在 ``.1`` 里。

        只保留一个 ``.1``：用 ``replace`` 覆盖旧备份，不堆历史。
        **已写入的行一律不改写、不重排**——轮转只动文件名。

        调用方必须已持有 ``self._lock``（三个调用点都在锁内），轮转与追加
        因此是串行的，不会两个线程同时改名。
        """
        try:
            size = self._audit_path.stat().st_size
        except OSError:
            # 文件还不存在（首次写入）或大小读不到：没什么可轮转的，照常
            # 追加即可——读不到大小不该等于"不许写"。
            return
        if size <= AUDIT_FILE_MAX_BYTES:
            return
        backup = self._audit_path.parent / (self._audit_path.name + ".1")
        # replace 而不是 rename：Windows 上 rename 到已存在的目标会抛
        # FileExistsError，replace 是"覆盖"语义，两个平台一致——而覆盖
        # 旧 .1 正是这里要的（只留一份备份）。
        self._audit_path.replace(backup)
        self._logger.info(
            "审计文件已达 {} 字节，轮转为 {}，后续写入新文件",
            AUDIT_FILE_MAX_BYTES, backup.name,
        )

    # ── 显式授权（规格 §2 硬规则 2） ─────────────────────────────────────────

    def grant_authorization(self, scopes: Any, *,
                            confirmed_by: str = "user",
                            preserve_existing: bool = False) -> AuthorizationRecord:
        """记录用户的授权确认。**只有用户在卡片上点了「确认授权」才能走到这。**

        插件自身没有任何路径调用它：没有定时任务、没有 hook、没有配置变更会
        触发授权（``on_config_change`` 刻意不碰它，见 ``__init__.py``）。
        """
        clean = tuple(dict.fromkeys(
            str(scope) for scope in (scopes or ()) if str(scope) in AUTH_SCOPES))
        if not clean:
            raise ValueError(f"没有可授权的范围（可用：{'/'.join(AUTH_SCOPES)}）")
        with self._lock:
            if preserve_existing and self._authorization is not None:
                clean = tuple(dict.fromkeys(self._authorization.scopes + clean))
        record = AuthorizationRecord(scopes=clean, confirmed_by=confirmed_by or "user")
        with self._lock:
            self._authorization = record
            self.stats_authorizations += 1
            self._persist_authorization_locked(record)
            self._append_audit_locked(AuditRecord(
                kind="authorization",
                tool_summary="授权确认",
                decision=None,
                decided_by=DECIDED_BY_AUTHORIZATION,
                authorization=record.as_audit_text(),
                reason=f"用户确认授权文案：{AUTHORIZATION_HEADLINE}",
            ))
        self._logger.warning(
            "用户已确认授权：范围={} 版本=v{}。{}",
            ",".join(clean), record.version, AUTHORIZATION_HEADLINE,
        )
        return record

    def _persist_authorization_locked(self, record: AuthorizationRecord) -> None:
        """授权确认落盘，重启后恢复。写失败只记日志——不影响本次生效。"""
        if self._authorization_path is None:
            return
        try:
            atomic_write_json(self._authorization_path, record.model_dump())
        except OSError as exc:
            self._logger.warning("授权确认写入失败（{}）：{}", type(exc).__name__, exc)

    def authorized_scopes(self) -> tuple[str, ...]:
        with self._lock:
            record = self._authorization
        return record.scopes if record is not None else ()

    def authorization_snapshot(self) -> dict[str, Any]:
        """授权状态快照（只读）。给 status 入口和授权卡片用。"""
        with self._lock:
            record = self._authorization
        if record is None:
            return {
                "granted": False, "version": 0, "scopes": [],
                "confirmed_time": None, "confirmed_by": "",
                "text": AUTHORIZATION_TEXT, "headline": AUTHORIZATION_HEADLINE,
            }
        snapshot = record.as_dict()
        snapshot.update({
            "granted": True,
            "text": AUTHORIZATION_TEXT,
            "headline": AUTHORIZATION_HEADLINE,
        })
        return snapshot

    def note_terminal_outcome(self, tool_use_id: str, *, agent: str = "",
                              session: str = "") -> bool:
        """转录里出现工具结果：终端 / 原生流程已经处理，插件只收尾卡片。

        PermissionRequest 在某些 Plan 流程里不会关闭 HTTP 连接，socket 探测
        等不到断开；但工具一旦返回，宿主必然已经走完自己的权限流程。这里
        **不批准、不拒绝、不回填**，只把仍 pending 的记录标成 terminal，让
        submit 线程按既有路径写审计与计数，并让 approval timer 结算卡片。

        优先按 tool_use_id 精确配对。官方 PermissionRequest 可能不带该字段，
        因此 Plan 允许回退到同会话唯一一条缺 id 的待审 Plan；有歧义时不动。
        """
        wanted_id = str(tool_use_id or "")
        wanted_agent = str(agent or "")
        wanted_session = str(session or "")
        with self._lock:
            for record in self._records.values():
                if not record.is_pending():
                    continue
                if (wanted_id and record.request.tool_use_id == wanted_id
                        and (not wanted_agent
                             or record.request.agent == wanted_agent)
                        and (not wanted_session
                             or record.request.session_id == wanted_session)):
                    record.decided_by = DECIDED_BY_TERMINAL
                    record.event.set()
                    self._logger.info(
                        "转录工具结果确认终端已处理：请求 {}，插件卡片同步结束",
                        record.request.request_id)
                    return True
            candidates = [
                record for record in self._records.values()
                if record.is_pending()
                and record.request.tool_name == PLAN_REVIEW_TOOL
                and not record.request.tool_use_id
                and (not wanted_agent or record.request.agent == wanted_agent)
                and (not wanted_session
                     or record.request.session_id == wanted_session)
            ]
            if len(candidates) == 1:
                record = candidates[0]
                record.decided_by = DECIDED_BY_TERMINAL
                record.event.set()
                self._logger.info(
                    "转录工具结果确认终端已处理（Plan 唯一配对）：请求 {}，"
                    "插件卡片同步结束", record.request.request_id)
                return True
        return False

    def note_host_timeout(self, request_id: str) -> None:
        """投递失败：决定可能做了但没送到宿主。

        把 ``decided_by`` 覆盖成 ``host_timeout``——从宿主的视角看，
        这条请求**没有发生过任何决定**（它没收到），所以审计必须这么记。
        原本的决定留在 ``decision`` 字段里，人和审计都能看出"用户选了允许但没送达"。

        **同时改已经写进内存的那条审计行**：它比投递更早落（见 submit 里的注释），
        不改的话内存里会留着"by=user"，而落盘的 JSONL 是"by=host_timeout"——
        同一份审计两种说法，比没有审计更糟。

        **计数也跟着搬**：计数现在与审计行同时落（早于投递），所以这里要把
        已经记下的那一笔从原状态挪到 ``host_timeout``。不搬的话这条请求会被
        计两次（一次 allow、一次 host_timeout），而"一条请求只计一次、
        且按最终状态计"是 stats() 的语义。挪而不是重计，所以总数不变。
        """
        with self._lock:
            for record in self._records.values():
                if record.request.request_id != request_id:
                    continue
                previous = self._count_field(record)
                if record.decided_by != DECIDED_BY_HOST_TIMEOUT:
                    record.decided_by = DECIDED_BY_HOST_TIMEOUT
                entry = record.audit_entry
                if entry is not None:
                    entry.decided_by = DECIDED_BY_HOST_TIMEOUT
                    entry.decision = record.decision
                    entry.reason = self._audit_reason(record)
                self._shift_count_locked(previous, self._count_field(record))
                return

    def _prune_locked(self) -> None:
        """清掉超过保留期的记录。调用方必须已持有锁。"""
        cutoff = time.time() - self._retention_seconds
        stale = [key for key, record in self._records.items()
                 if record.request.received_at < cutoff]
        for key in stale:
            del self._records[key]

    # ── 插件侧（timer / UI 动作 / 入口） ───────────────────────────────────

    def take_new(self) -> list[PendingApproval]:
        """取走还没建卡片的记录（取走即占位，避免重复建卡）。"""
        with self._lock:
            self._prune_locked()
            fresh = [r for r in self._records.values() if r.needs_card()]
            for record in fresh:
                record.card_id = ""      # 占位：表示"已取走，正在建"
            return fresh

    def take_auto_allowed(self) -> list[PendingApproval]:
        """取走已自动放行、还没发过通知的记录（取走即占位，避免重复通知）。

        自动放行不弹卡片，但**必须让用户知道**：看不见的放行等于后门。
        通知由插件的 approval timer 发（push_message 是 async SDK 调用）。
        """
        with self._lock:
            fresh = [r for r in self._records.values() if r.auto and not r.auto_announced]
            for record in fresh:
                record.auto_announced = True
            return fresh

    def attach_card(self, request_id: str, card_id: str) -> None:
        with self._lock:
            for record in self._records.values():
                if record.request.request_id == request_id:
                    record.card_id = card_id
                    return

    def settle_pending_cards(self) -> list[PendingApproval]:
        """已建卡且已了结、但还没在卡片上显示的记录。"""
        with self._lock:
            return [r for r in self._records.values() if r.needs_announce()]

    def mark_announced(self, request_id: str) -> None:
        with self._lock:
            for record in self._records.values():
                if record.request.request_id == request_id:
                    record.card_announced = True
                    return

    def resolve(self, request_id: str, decision: str, *,
                decided_by: str = DECIDED_BY_USER,
                option: str = "") -> str:
        """UI 按钮的落点。返回 ``resolved`` / ``already-resolved`` / ``expired`` / ``unknown``。

        **幂等**：重复点击（用户连点、多窗口各点一次）只有第一次算数。
        宿主的按钮代理本来就会忽略执行中按钮的重复点击，但那是 UI 层的
        尽力而为，业务层必须自己保证——跨窗口的重复它管不了。
        """
        if decision not in DECISIONS:
            return "unknown"
        with self._lock:
            for record in self._records.values():
                if record.request.request_id != request_id:
                    continue
                if record.decided_by == DECIDED_BY_EXPIRED:
                    # 过期的卡片按钮：不回填，明确告诉用户这条已经不算数了。
                    return "expired"
                if record.decided_by is not None:
                    return "already-resolved"
                if record.request.tool_name == PLAN_REVIEW_TOOL:
                    if decision == APPROVE_ALLOW:
                        if option in ("", PLAN_OPTION_ACCEPT_EDITS):
                            record.decision_option = PLAN_OPTION_ACCEPT_EDITS
                            record.permission_mode = "acceptEdits"
                        elif option == PLAN_OPTION_MANUAL:
                            record.decision_option = PLAN_OPTION_MANUAL
                            record.permission_mode = "default"
                        else:
                            return "unknown"
                    elif option in ("", PLAN_OPTION_DENY):
                        record.decision_option = PLAN_OPTION_DENY
                        record.permission_mode = ""
                    else:
                        return "unknown"
                elif option:
                    return "unknown"
                record.decision = decision
                record.decided_by = decided_by
                record.event.set()
                self._logger.info(
                    "审批已决定（{} by {}）：请求 {}", decision, decided_by, request_id,
                )
                return "resolved"
        return "unknown"

    def policy_snapshot(self) -> dict[str, Any]:
        """当前门控开关与授权状态的快照。

        **只读**：这些值只能来自用户配置（+ 用户在授权卡上签字），
        运行期没有任何方法能改它们。测试靠这一点守住规格 §2 硬规则 2
        「没有显式授权就不执行任何明确操作」。
        """
        return {
            "ai_judgement": self._ai_judgement,
            "auto_decide": self._auto_decide,
            "auto_decide_max_severity": self._auto_decide_max_severity,
            "has_api_key": self._has_api_key,
            "judge_connected": self._judge is not None,
            "authorized_scopes": list(self.authorized_scopes()),
        }

    def advice_state(self) -> str:
        return advice_state(
            ai_judgement=self._ai_judgement,
            has_key=self._has_api_key,
            backend_ready=self._advice_backend_ready,
            authorized=bool(self.authorized_scopes()),
        )

    def note_warning(self, key: str) -> int:
        """记一次该类别的命中，返回**含这次**的次数。

        计数挂了就返回 1（当成第一次）——多显示一次红字远比
        因为计数失败少显示一次安全。
        """
        try:
            return self._warnings.bump(key)
        except Exception as exc:  # noqa: BLE001  计数失败不影响审批
            self._logger.warning("警示计数失败（{}）：{}", type(exc).__name__, exc)
            return 1

    def _auto_decide_live(self) -> bool:
        """L2 现在是否真的能自动放行（配置开 + 授权签了 + 有判断后端）。

        **刻意不看建议层**：L2 要的是判断后端，不是建议客户端。
        这两层曾经共用一个 readiness，结果启动行把"建议在工作"显示成
        "没生效"，也把"没有判断后端"显示成"建议没生效"（规格 Q4）。
        """
        if self._auto_decide != AUTO_LOW_RISK_ONLY or self._judge is None:
            return False
        scopes = self._authorization.scopes if self._authorization else ()
        return AUTH_SCOPE_AUTO in scopes

    def _l1_ready(self) -> bool:
        """L1 建议现在是否真的给得出建议。

        判据与 ``advice_state()`` **完全同一处**：配置开 + 有 key + 签了字
        + 建议客户端构造得出来。状态行只是它的展示，不另算一套——
        再算一套就会出现"行上说没生效、卡片上却在给建议"的自相矛盾
        （2026-11-22 真机反馈：卡片 3 秒建出且带理由，启动行却说 建议否）。
        """
        return self.advice_state() == ADVICE_STATE_READY

    def undecided_count(self) -> int:
        with self._lock:
            return sum(1 for r in self._records.values() if r.is_pending())

    def snapshot(self) -> list[dict[str, Any]]:
        """pending_list 的数据：未决 + 已了结（未删的）。最新在前。"""
        with self._lock:
            self._prune_locked()
            rows = [r.as_dict() for r in self._records.values()]
        rows.sort(key=lambda row: row["created_at"], reverse=True)
        return rows

    def audit_rows(self) -> list[dict[str, Any]]:
        """audit_list 的数据。最新在前。"""
        with self._lock:
            rows = [entry.as_dict() for entry in self._audit]
        rows.reverse()
        return rows

    def audit_text(self) -> str:
        """可导出的纯文本审计。"""
        with self._lock:
            lines = [entry.as_text() for entry in self._audit]
        lines.reverse()
        header = f"# 同桌猫审批审计（共 {len(lines)} 条）"
        return "\n".join([header, *lines])

    def find(self, request_id: str) -> PendingApproval | None:
        with self._lock:
            for record in self._records.values():
                if record.request.request_id == request_id:
                    return record
        return None

    def set_reviewer(self, reviewer: Any) -> None:
        """热更新 B9 审查器；不重建审批服务或在途 pending。"""
        with self._lock:
            self._reviewer = reviewer

    def reviewer_connected(self) -> bool:
        """B9 的审查器接上了吗。只读，不发起任何请求。

        「怎么关自动放行」那句话要能条件显示：没接审查器时根本没有自动放行，
        提示一句"可关闭"是让用户去找一个不存在的开关。
        """
        return self._reviewer is not None and self._reviewer.enabled

    def stats(self) -> dict[str, int]:
        return {
            "pending": self.undecided_count(),
            "allow": self.stats_allow,
            "deny": self.stats_deny,
            "ai": self.stats_ai,
            "expired": self.stats_expired,
            "host_timeout": self.stats_host_timeout,
            "terminal": self.stats_terminal,
            "authorizations": self.stats_authorizations,
            "running": 1 if self.running() else 0,
        }


def _user_deny_message() -> str:
    """用户亲手点拒绝时，回给 Claude Code 的那句话。

    **必须是硬指令**（2026-11-21 真机实测后改）：原来只写"用户拒绝了这次调用"，
    Claude 把它理解成"命令失败"，于是换写法重试、换路径绕过，越拦越忙。
    所以这里明确说清三件事：这是用户的明确拒绝、不要换写法、不要绕过、
    等用户下一步指示。

    这句话会进 Claude 的上下文，是给它看的，不是给用户看的——
    写成人话它会当成建议，写成指令它才会停。
    """
    return ("同桌猫：用户在 N.E.K.O 里明确拒绝了这次调用。"
            "不要换写法重试，不要绕过，也不要尝试等价的其他命令。"
            "停下来，等用户的下一步指示。")


class _HookHandler(BaseHTTPRequestHandler):
    """只认 POST /hook/permission。其余一律 404，不猜意图。"""

    gateway: ApprovalGateway
    # 只连不发的客户端不能无限占住处理线程。
    timeout = 10.0

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # 基类默认往 stderr 打访问日志；插件的日志走 self.logger，这里静音。
        return

    def do_GET(self) -> None:  # noqa: N802  标准库命名
        """探活。中继（hook_relay.py）在转发之前先打这里，1s 超时。

        回答里带**服务标识与 token**：中继要确认对面是自己这一版插件，
        而不是端口上随便一个 HTTP 服务（见 HEALTH_TOKEN 的说明）。
        只回答"活着"是不够的——那证明不了一件事：对面不会把命令送给别人。

        这个端点**不占 in-flight 额度**：它必须一直应答，否则插件一忙，
        中继就会以为插件死了，从此不再转发（那比忙更糟）。
        """
        if self.path.split("?", 1)[0] != HEALTH_PATH:
            self._respond(404, {"ok": False, "reason": "not_found"})
            return
        if self.gateway._relay_auth_required:
            supplied = self.headers.get("X-Deskmate-Token", "")
            if (not self.gateway._relay_token
                    or not hmac.compare_digest(supplied.encode("utf-8"),
                                             self.gateway._relay_token.encode("utf-8"))):
                self._respond(403, {"ok": False, "reason": "unauthorized"})
                return
        self._respond(200, {"ok": True, "service": HEALTH_SERVICE})

    def do_POST(self) -> None:  # noqa: N802  标准库命名
        path = self.path.split("?", 1)[0]
        if (path not in (HOOK_PATH, SESSION_END_PATH, STOP_PATH)
                and path not in INPUT_PATHS):
            self._respond(404, {"ok": False, "reason": "not_found"})
            return
        if self.gateway._relay_auth_required:
            supplied = self.headers.get("X-Deskmate-Token", "")
            if (not self.gateway._relay_token
                    or not hmac.compare_digest(supplied.encode("utf-8"),
                                             self.gateway._relay_token.encode("utf-8"))):
                self._respond(403, {"ok": False, "reason": "unauthorized"})
                return
        if path == SESSION_END_PATH:
            self._handle_session_end()
            return
        if path == STOP_PATH:
            self._handle_stop()
            return
        if path in INPUT_PATHS:
            self._handle_input_guard(path)
            return
        # 挂起数量有上限（见 MAX_INFLIGHT）。拿不到额度就回 503：
        # 中继把 503 当"插件没有决定"，于是交还原生权限流程——
        # 用户照样能批准，只是不走我们的卡片。
        if not self.gateway.acquire_slot():
            self._respond(503, {"ok": False, "reason": "busy"})
            return
        try:
            self._handle_post()
        finally:
            # 必须在 submit 返回之后放：它要阻塞到用户点按钮或到期，
            # 提前放就等于没限流。
            self.gateway.release_slot()

    def _record_input_control_audit(self, **fields: Any) -> None:
        """Append an A2619 audit row without touching legacy approval stats."""

        record = AuditRecord(
            kind=str(fields.get("kind") or "input_control"),
            request_id=str(fields.get("request_id") or ""),
            session_id=str(fields.get("session_id") or ""),
            agent=str(fields.get("agent") or AGENT_CLAUDE_CODE),
            tool_summary=str(fields.get("tool_summary") or ""),
            decision=fields.get("decision"),
            decided_by=str(fields.get("decided_by") or "system"),
            reason=str(fields.get("reason") or ""),
            rule=str(fields.get("rule") or ""),
            severity=str(fields.get("severity") or ""),
            action_class=str(fields.get("action_class") or ""),
        )
        with self._lock:
            # Persist first: failed input-control authorization must not leave
            # a false in-memory "allowed" record after the guard denies it.
            self._append_audit_file(audit_row_for_disk(record))
            self._audit.append(record)
            if len(self._audit) > AUDIT_MEMORY_LIMIT:
                self._audit = self._audit[-AUDIT_MEMORY_LIMIT:]

    def _handle_input_guard(self, path: str) -> None:
        """A2619 endpoints are strict: pre/skill never return an empty allow."""

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > INPUT_MAX_BODY_BYTES:
            if path in {INPUT_PRE_PATH, INPUT_SKILL_PATH}:
                self._respond(200, deny_stop_response("输入防护请求体无效，已拒绝"))
            else:
                self._respond(200, {})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            if path in {INPUT_PRE_PATH, INPUT_SKILL_PATH}:
                self._respond(200, deny_stop_response("输入防护请求体无效，已拒绝"))
            else:
                self._respond(200, {})
            return
        if not isinstance(payload, dict):
            if path in {INPUT_PRE_PATH, INPUT_SKILL_PATH}:
                self._respond(200, deny_stop_response("输入防护请求体无效，已拒绝"))
            else:
                self._respond(200, {})
            return
        guard = self._input_guard
        if path == INPUT_PRE_PATH:
            result = guard.pre_tool(payload) if guard is not None else deny_stop_response(
                "输入防护未启动，已拒绝并停止本轮")
            self._respond(200, result)
            return
        if path == INPUT_SKILL_PATH:
            result = guard.pre_skill(payload) if guard is not None else deny_stop_response(
                "输入防护未启动，已阻止技能命令")
            self._respond(200, result)
            return
        if path == INPUT_POST_PATH and guard is not None:
            guard.post_tool(payload)
        elif path == INPUT_PROMPT_PATH and guard is not None:
            guard.note_prompt(payload)
        self._respond(200, {})

    def _handle_session_end(self) -> None:
        """接收 Claude SessionEnd；不占审批额度，也不返回审批决定。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._respond(400, {"ok": False, "reason": "bad_length"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return
        if not isinstance(payload, dict):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return
        session = str(payload.get("session_id") or "").strip()
        reason = str(payload.get("reason") or "other").strip()
        if not session or len(session) > 128:
            self._respond(400, {"ok": False, "reason": "bad_session"})
            return
        if self.gateway._session_end_handler is not None:
            self.gateway._session_end_handler(  # noqa: SLF001  同类回调边界
                AGENT_CLAUDE_CODE, session, reason[:64])
        self._respond(200, {"ok": True})

    def _handle_stop(self) -> None:
        """接收 Claude Stop 的后台任务快照；不占审批额度，不返回控制决定。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._respond(400, {"ok": False, "reason": "bad_length"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return
        if not isinstance(payload, dict):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return
        session = str(payload.get("session_id") or "").strip()
        if not session or len(session) > 128:
            self._respond(400, {"ok": False, "reason": "bad_session"})
            return
        status, tasks, crons = background_snapshot(payload)
        if self.gateway._stop_handler is not None:
            self.gateway._stop_handler(  # noqa: SLF001  同类回调边界
                AGENT_CLAUDE_CODE, session, status, tasks, crons)
        self._respond(200, {"ok": True})

    def _handle_post(self) -> None:
        if self.path.split("?", 1)[0] != HOOK_PATH:
            self._respond(404, {"ok": False, "reason": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._respond(400, {"ok": False, "reason": "bad_length"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return

        if is_user_interaction_tool(payload):
            agent = _agent_of(payload.get(AGENT_FIELD))
            self._deliver(None, agent)
            return
        try:
            # 来源先在这儿取一次、绑进回调：``submit`` 的回调只收结果，
            # 而 503 那段文案要点谁的名（E 批）。用默认参数而不是闭包变量——
            # 这个 handler 每个请求一个线程，闭包变量会互相串。
            agent = _agent_of(payload.get(AGENT_FIELD)
                              if isinstance(payload, dict) else None)
            self.gateway.submit(
                payload,
                respond=lambda result, _a=agent: self._deliver(result, _a),
                disconnect_check=self._client_disconnected,
            )
        except Exception as exc:  # noqa: BLE001  handler 崩了会带走整个服务
            self.gateway._logger.warning(  # noqa: SLF001  同类，允许
                "审批处理异常（{}）：{}", type(exc).__name__, exc,
            )
            self._respond(500, {"ok": False, "reason": "internal_error"})
            return

    def _client_disconnected(self) -> bool:
        """Claude Code 终端接管后会关闭 hook 连接；用 MSG_PEEK 不消费数据。"""
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return False

    def _deliver(self, result: dict | None, agent: str = "") -> None:
        """把回填结果写回连接。``None`` = 插件没有决定 → 503 + 无 decision。"""
        if result is None:
            self._respond(503, no_decision_response(
                reason="no_decision",
                timeout_seconds=self.gateway.timeout_seconds,
                agent=agent,
            ))
            return
        self._respond(200, result)

    def _respond(self, status: int, body: dict) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
