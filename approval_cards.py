"""审批卡片纯函数层：HTML 构建、解释文案与动作字典。

叶子模块；唯一权威展示实现。不得 import approval、waiting_view、broadcast、
HTTP / store / SDK 模块。审批状态机从本模块导入并兼容 re-export。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .adapters.codex import AGENT_CODEX
from .command_cards import (
    MAX_CARD_ACTIONS,
    all_action_phrases,
    all_action_phrases_from_analysis,
    card_action_split,
    card_action_split_from_analysis,
    card_lines,
    command_length,
)
from .commands import (
    COMMAND_DISPLAY_MAX,
    CONCLUSION_UNSURE,
    CONCLUSIONS,
    DEFAULT_ACTION_CLASS,
    DEFAULT_RISK_SEVERITY,
    IRREVERSIBLE_CLASSES,
    RULE_DELETE,
    RULE_DISCARD,
    SEVERITY_ORDER,
    basename,
    delete_targets,
    fact_line,
    has_redirect,
    is_delete_command,
    parse_uncertainty,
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

# 默认到期时间。必须**明显小于** hooks.json 里的 hook timeout（600s），
# 否则我们还没到期宿主就先断了。留 30 秒余量。
DEFAULT_TIMEOUT_SECONDS = 570.0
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


def _clip(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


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
