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

import threading
import time
import uuid
from http.server import ThreadingHTTPServer
from typing import Any

from pydantic import BaseModel, Field

from .adapters.codex import AGENT_CODEX
from .agent_intent import tool_input_digest
from .allowrules import SCOPE_ALWAYS, SCOPE_SESSION, AllowRules, rule_key
from .approval_cards import (  # noqa: F401
    _ASK_BY_ACTION,
    _FRIENDLY_BY_LENGTH,
    _PLAIN_ACTION,
    _REASSURING_QUALIFIERS,
    _SIZE_QUALIFIER,
    _TOOL_ACTION_TITLES,
    _UNKNOWN_ASK,
    ACTION_APPROVE,
    ACTION_AUTH_CANCEL,
    ACTION_AUTH_CONFIRM,
    ACTION_DENY,
    ACTION_EXPLAIN,
    ACTION_PLAN_ACCEPT,
    ACTION_PLAN_DENY,
    ACTION_PLAN_MANUAL,
    ADVICE_STATE_FALLBACK,
    ADVICE_STATE_READY,
    ADVICE_STATES,
    ADVICE_TEXT,
    AGENT_DISPLAY_NAMES,
    APPROVE_ALLOW,
    APPROVE_DENY,
    AUTH_SCOPE_ADVICE,
    AUTH_SCOPE_AUTO,
    AUTH_SCOPE_FINAL_REPLY_CLOUD,
    AUTH_SCOPE_REVIEW,
    AUTH_SCOPE_TEXT,
    AUTH_SCOPES,
    AUTHORIZATION_FINAL_REPLY_TEXT,
    AUTHORIZATION_FOOTER,
    AUTHORIZATION_HEADLINE,
    AUTHORIZATION_REVIEW_TEXT,
    AUTHORIZATION_TEXT,
    AUTHORIZATION_TITLE,
    AUTHORIZATION_VERSION,
    CARD_CSS,
    DECISIONS,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_VERBOSITY,
    DEFAULT_WARNING_FIRST_N,
    DEFAULT_WARNING_MODE,
    ENTRY_AUTHORIZE,
    ENTRY_DECIDE,
    ENTRY_EXPLAIN,
    MAX_CARD_AUX_LINES,
    PASSTHROUGH_TOOLS,
    PLAN_OPTION_ACCEPT_EDITS,
    PLAN_OPTION_DENY,
    PLAN_OPTION_MANUAL,
    PLAN_OPTIONS,
    PLAN_REVIEW_TOOL,
    UNCERTAINTY_LABELS,
    UPSTREAM_FIELD,
    UPSTREAM_FRIENDLY,
    UPSTREAM_MAX,
    UPSTREAM_SHELLS,
    UPSTREAM_UNKNOWN,
    VERBOSITIES,
    VERBOSITY_BRIEF,
    VERBOSITY_DETAILED,
    VERBOSITY_STANDARD,
    WARNING_ALWAYS,
    WARNING_BADGE,
    WARNING_BANNER,
    WARNING_FIRST_N,
    WARNING_MODES,
    WARNING_NEVER,
    WarningPolicy,
    _bottom_line,
    _bounded_tool_preview,
    _clean_plan_text,
    _clip,
    _escape,
    _exe_stem,
    _format_timeout,
    _friendly_exe,
    _human_size,
    _is_reassuring,
    _is_shell_exe,
    _minutes,
    _path_words,
    _plain_target_name,
    _plan_parts,
    _single_absolute_target,
    _target_is_opaque,
    _tool_path,
    _verdict_qualifiers,
    advice_text,
    agent_display,
    authorization_text_for,
    build_authorize_actions,
    build_authorize_html,
    build_card_actions,
    build_card_html,
    build_explain_html,
    build_plan_explain_html,
    build_result_html,
    build_tool_explain_html,
    compact_path,
    describe_upstream,
    explain_request,
    file_facts,
    is_known_advice_state,
    normalize_warning_mode,
    plain_lines,
    plan_review_explanation,
    scope_text,
    single_target_missing,
    tool_action_explanation,
    tool_action_summary,
    tool_action_title,
    uncertainty_text,
)
from .approval_http import (  # noqa: F401
    _AGENT_ID_RE,
    AGENT_FIELD,
    HEALTH_PATH,
    HEALTH_SERVICE,
    HEALTH_TOKEN,
    HOOK_PATH,
    INPUT_MAX_BODY_BYTES,
    INPUT_PATHS,
    INPUT_POST_PATH,
    INPUT_PRE_PATH,
    INPUT_PROMPT_PATH,
    INPUT_SKILL_PATH,
    MAX_BODY_BYTES,
    MAX_INFLIGHT,
    SESSION_END_PATH,
    STOP_PATH,
    _agent_of,
    _HookHandler,
    _port_in_use,
    hook_response,
    is_user_interaction_tool,
    no_decision_response,
)
from .approval_policy import (  # noqa: F401
    _INVALID_COMMAND,
    ADVICE_CONFLICT_NOTE,
    AUTO_DECIDE_MAX_SEVERITY_CEILING,
    AUTO_DECIDE_VALUES,
    AUTO_LOW_RISK_ONLY,
    AUTO_OFF,
    Classification,
    _argv_of,
    _class_for_tier,
    _classify,
    _command_of,
    _command_of_record,
    _command_text,
    _file_path_of,
    _is_under,
    _rule_may_allow,
    _with_safety,
    advice_state,
    assess_risk,
    assess_tier,
    auto_allow_notice,
    auto_allow_setting_line,
    auto_decide_gate,
    auto_review_gate,
    classify_command,
    classify_tool_input,
    effective_max_severity,
    local_facts_for,
    request_has_command,
    safe_conclusion,
)
from .approval_policy import DEFAULT_MAX_SEVERITY as _DEFAULT_MAX_SEVERITY
from .approval_store import (  # noqa: F401
    _COUNT_FIELDS,
    AUDIT_FILE_MAX_BYTES,
    DECIDED_BY_AI,
    DECIDED_BY_AUTHORIZATION,
    DECIDED_BY_EXPIRED,
    DECIDED_BY_HOST_TIMEOUT,
    DECIDED_BY_RULE,
    DECIDED_BY_TERMINAL,
    DECIDED_BY_USER,
    AuditRecord,
    AuthorizationRecord,
    _iso,
    append_audit_row,
    audit_row_for_disk,
    load_authorization,
    persist_authorization,
    rotate_audit_file,
)
from .commands import (
    ACTION_CLASS_IRREVERSIBLE as ACTION_CLASS_IRREVERSIBLE,
)
from .commands import (  # noqa: F401
    ACTION_CLASS_RECOVERABLE as ACTION_CLASS_RECOVERABLE,
)
from .commands import (
    COMMAND_DISPLAY_MAX as COMMAND_DISPLAY_MAX,
)
from .commands import (
    CONCLUSIONS as CONCLUSIONS,
)
from .commands import (
    DEFAULT_ACTION_CLASS,
    DEFAULT_RISK_SEVERITY,
    RULE_DELETE,
    SEVERITY_CRITICAL,
    TIER_EXTREME,
    TIER_UNKNOWN,
    action_phrase,
    command_length,
)
from .commands import (
    IRREVERSIBLE_CLASSES as IRREVERSIBLE_CLASSES,
)
from .commands import (
    MAX_CARD_ACTIONS as MAX_CARD_ACTIONS,
)
from .commands import (
    RULE_DISCARD as RULE_DISCARD,
)
from .commands import (
    SEVERITY_ORDER as SEVERITY_ORDER,
)
from .commands import TIER_RECOVERABLE as TIER_RECOVERABLE
from .commands import (
    all_action_phrases as all_action_phrases,
)
from .commands import (
    all_action_phrases_from_analysis as all_action_phrases_from_analysis,
)
from .commands import (
    basename as basename,
)
from .commands import (
    card_action_split as card_action_split,
)
from .commands import (
    card_action_split_from_analysis as card_action_split_from_analysis,
)
from .commands import (
    card_lines as card_lines,
)
from .commands import (
    fact_line as fact_line,
)
from .commands import (
    has_redirect as has_redirect,
)
from .commands import (
    simple_commands as simple_commands,
)
from .commands import (
    translate as translate,
)
from .commands import (
    translate_segments as translate_segments,
)
from .dry_run import git_clean_dry_run_flags as git_clean_dry_run_flags
from .dry_run import (
    is_git_clean_dry_run as _is_git_clean_dry_run,
)
from .events import AGENT_CLAUDE_CODE
from .redact import redact as redact

# redact 只有一份，在 redact.py（A 批 A4：三条出口共用一套形状）。
# 审批自己不再长第二套——两套脱敏规则等于没有规则。
from .rules import l2_readonly_allowed
from .security_alert import (
    MAX_ALERT_BODY_BYTES as MAX_ALERT_BODY_BYTES,
)
from .security_alert import (
    SECURITY_ALERT_PATH as SECURITY_ALERT_PATH,
)
from .warncount import WarningCounter

# A2607 compatibility re-exports; explicit uses satisfy CI Ruff --ignore-noqa.
_COMPAT_REEXPORTS = (
    _ASK_BY_ACTION,
    _FRIENDLY_BY_LENGTH,
    _PLAIN_ACTION,
    _REASSURING_QUALIFIERS,
    _SIZE_QUALIFIER,
    _TOOL_ACTION_TITLES,
    _UNKNOWN_ASK,
    ACTION_APPROVE,
    ACTION_AUTH_CANCEL,
    ACTION_AUTH_CONFIRM,
    ACTION_DENY,
    ACTION_EXPLAIN,
    ACTION_PLAN_ACCEPT,
    ACTION_PLAN_DENY,
    ACTION_PLAN_MANUAL,
    ADVICE_STATE_FALLBACK,
    ADVICE_STATE_READY,
    ADVICE_STATES,
    ADVICE_TEXT,
    AGENT_DISPLAY_NAMES,
    APPROVE_ALLOW,
    APPROVE_DENY,
    AUTH_SCOPE_ADVICE,
    AUTH_SCOPE_AUTO,
    AUTH_SCOPE_FINAL_REPLY_CLOUD,
    AUTH_SCOPE_REVIEW,
    AUTH_SCOPE_TEXT,
    AUTH_SCOPES,
    AUTHORIZATION_FINAL_REPLY_TEXT,
    AUTHORIZATION_FOOTER,
    AUTHORIZATION_HEADLINE,
    AUTHORIZATION_REVIEW_TEXT,
    AUTHORIZATION_TEXT,
    AUTHORIZATION_TITLE,
    AUTHORIZATION_VERSION,
    CARD_CSS,
    DECISIONS,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_VERBOSITY,
    DEFAULT_WARNING_FIRST_N,
    DEFAULT_WARNING_MODE,
    ENTRY_AUTHORIZE,
    ENTRY_DECIDE,
    ENTRY_EXPLAIN,
    MAX_CARD_AUX_LINES,
    PASSTHROUGH_TOOLS,
    PLAN_OPTION_ACCEPT_EDITS,
    PLAN_OPTION_DENY,
    PLAN_OPTION_MANUAL,
    PLAN_OPTIONS,
    PLAN_REVIEW_TOOL,
    UNCERTAINTY_LABELS,
    UPSTREAM_FIELD,
    UPSTREAM_FRIENDLY,
    UPSTREAM_MAX,
    UPSTREAM_SHELLS,
    UPSTREAM_UNKNOWN,
    VERBOSITIES,
    VERBOSITY_BRIEF,
    VERBOSITY_DETAILED,
    VERBOSITY_STANDARD,
    WARNING_ALWAYS,
    WARNING_BADGE,
    WARNING_BANNER,
    WARNING_FIRST_N,
    WARNING_MODES,
    WARNING_NEVER,
    WarningPolicy,
    _bottom_line,
    _bounded_tool_preview,
    _clean_plan_text,
    _clip,
    _escape,
    _exe_stem,
    _format_timeout,
    _friendly_exe,
    _human_size,
    _is_reassuring,
    _is_shell_exe,
    _minutes,
    _path_words,
    _plain_target_name,
    _plan_parts,
    _single_absolute_target,
    _target_is_opaque,
    _tool_path,
    _verdict_qualifiers,
    advice_text,
    agent_display,
    authorization_text_for,
    build_authorize_actions,
    build_authorize_html,
    build_card_actions,
    build_card_html,
    build_explain_html,
    build_plan_explain_html,
    build_result_html,
    build_tool_explain_html,
    compact_path,
    describe_upstream,
    explain_request,
    file_facts,
    is_known_advice_state,
    normalize_warning_mode,
    plain_lines,
    plan_review_explanation,
    scope_text,
    single_target_missing,
    tool_action_explanation,
    tool_action_summary,
    tool_action_title,
    uncertainty_text,
    _AGENT_ID_RE,
    AGENT_FIELD,
    HEALTH_PATH,
    HEALTH_SERVICE,
    HEALTH_TOKEN,
    HOOK_PATH,
    INPUT_MAX_BODY_BYTES,
    INPUT_PATHS,
    INPUT_POST_PATH,
    INPUT_PRE_PATH,
    INPUT_PROMPT_PATH,
    INPUT_SKILL_PATH,
    MAX_BODY_BYTES,
    MAX_INFLIGHT,
    SESSION_END_PATH,
    STOP_PATH,
    _agent_of,
    _HookHandler,
    _port_in_use,
    hook_response,
    is_user_interaction_tool,
    no_decision_response,
    _INVALID_COMMAND,
    ADVICE_CONFLICT_NOTE,
    AUTO_DECIDE_MAX_SEVERITY_CEILING,
    AUTO_DECIDE_VALUES,
    AUTO_LOW_RISK_ONLY,
    AUTO_OFF,
    Classification,
    _argv_of,
    _class_for_tier,
    _classify,
    _command_of,
    _command_of_record,
    _command_text,
    _file_path_of,
    _is_under,
    _rule_may_allow,
    _with_safety,
    advice_state,
    assess_risk,
    assess_tier,
    auto_allow_notice,
    auto_allow_setting_line,
    auto_decide_gate,
    auto_review_gate,
    classify_command,
    classify_tool_input,
    effective_max_severity,
    local_facts_for,
    request_has_command,
    safe_conclusion,
    _DEFAULT_MAX_SEVERITY,
    _COUNT_FIELDS,
    AUDIT_FILE_MAX_BYTES,
    DECIDED_BY_AI,
    DECIDED_BY_AUTHORIZATION,
    DECIDED_BY_EXPIRED,
    DECIDED_BY_HOST_TIMEOUT,
    DECIDED_BY_RULE,
    DECIDED_BY_TERMINAL,
    DECIDED_BY_USER,
    AuditRecord,
    AuthorizationRecord,
    _iso,
    append_audit_row,
    audit_row_for_disk,
    load_authorization,
    persist_authorization,
    rotate_audit_file,
)
_git_clean_dry_run_flags = git_clean_dry_run_flags

# 兼容既有源码级契约；权威字面量仍只在 approval_policy 定义。
DEFAULT_MAX_SEVERITY = _DEFAULT_MAX_SEVERITY

# ── 显式授权（规格 §2 硬规则 2） ────────────────────────────────────────────
# ai_judgement / auto_decide 只能由用户写配置打开；但**光写配置还不够**——
# 首次开启前必须先让用户确认授权文案。确认记录写进审计（时间、范围、授权版本）。
# 插件没有任何方法能在运行期自行打开授权。


# 到期后的记录保留多久，供 pending_list 事后查。
DEFAULT_RETENTION_SECONDS = 3600.0
# 审计记录的内存条数上限。超了就丢最旧的——内存不能无限涨。
AUDIT_MEMORY_LIMIT = 500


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
                 input_guard: Any = None,
                 security_alerts: Any = None) -> None:
        self._logger = logger
        self._session_end_handler = session_end_handler
        self._stop_handler = stop_handler
        self._input_guard = input_guard
        self._security_alerts = security_alerts
        self._alert_request_times: list[float] = []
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
        if self._security_alerts is not None and (
                record.severity == SEVERITY_CRITICAL
                or record.risk_tier == TIER_EXTREME):
            try:
                self._security_alerts.record_dangerous_operation(
                    agent=request.agent,
                    session_id=request.session_id,
                    request_id=request.request_id,
                    tool_name=request.tool_name,
                    input_digest=tool_input_digest(tool_input),
                    rule=record.rule,
                    risk_tier=record.risk_tier,
                    severity=record.severity,
                )
            except Exception as exc:
                # The approval card remains authoritative; alert persistence
                # failure must not turn into an implicit allow or deny.
                self._logger.warning(
                    "高危操作告警写入失败（%s）", type(exc).__name__)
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

    def _append_audit_file(self, entry: AuditRecord) -> bool:
        """审计落一份 JSONL，插件重启后仍可查。写失败只记日志，不丢内存里的那份。

        写出去的是 ``audit_row_for_disk``——**脱敏版**。内存里那份保持原文，
        用户查 ``audit_list`` 时要看全文。

        **按大小滚动**（``AUDIT_FILE_MAX_BYTES``）：超限就先轮转再写，
        否则这份只追加的文件会跟着插件一直涨。轮转本身也会失败（只读目录、
        备份文件被别的进程占着……），所以轮转 + 写都裹在同一个 try 里——
        **审计是留痕，不是闸门，写不进去也绝不能炸掉审批主路**。
        """
        if self._audit_path is None:
            return True
        try:
            self._audit_path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_audit_file()
            append_audit_row(self._audit_path, entry)
            return True
        except OSError as exc:
            self._logger.warning("审计写入失败（{}）：{}", type(exc).__name__, exc)
            return False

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
        rotate_audit_file(self._audit_path, self._logger)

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
            persist_authorization(self._authorization_path, record)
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

    def pending_card_for(self, *, agent: str, session: str,
                         tool_use_id: str, command: str) -> str | None:
        """Return the sole matching live approval card, never a guess.

        The caller uses this only to decide whether exact details already have
        a card carrier. Missing/ambiguous/expired/settled/auto records all
        return None so the broadcaster can keep the full blind text.
        """
        if not (agent and session and tool_use_id and command):
            return None
        with self._lock:
            self._prune_locked()
            now = time.time()
            matches: list[str] = []
            for record in self._records.values():
                request = record.request
                if (not record.card_id or not record.is_pending() or record.auto
                        or now - request.received_at >= self._timeout_seconds):
                    continue
                if (request.agent == agent and request.session_id == session
                        and request.tool_use_id == tool_use_id
                        and request.full_command == command):
                    matches.append(record.card_id)
            return matches[0] if len(matches) == 1 else None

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


    def record_security_alert(self, payload: Any) -> tuple[int, dict[str, Any]]:
        """Accept one relay alert without entering the approval state machine."""

        if self._security_alerts is None:
            return 503, {"ok": False, "reason": "security_alerts_unavailable"}
        now = time.monotonic()
        with self._lock:
            self._alert_request_times = [
                stamp for stamp in self._alert_request_times
                if now - stamp < 60.0
            ]
            if len(self._alert_request_times) >= 60:
                return 429, {"ok": False, "reason": "rate_limited"}
            self._alert_request_times.append(now)
        try:
            row, duplicate, coalesced = self._security_alerts.ingest_relay(payload)
        except (ValueError, TypeError):
            return 400, {"ok": False, "reason": "invalid_alert"}
        except Exception as exc:
            self._logger.warning("安全告警写入失败（%s）", type(exc).__name__)
            return 503, {"ok": False, "reason": "security_alert_write_failed"}
        return 200, {
            "ok": True,
            "alert_id": str(row.get("alert_id") or ""),
            "duplicate": bool(duplicate or coalesced),
        }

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
            # Unlike legacy approval auditing, A2619 authorization is gated
            # on durable audit success.  Never keep a false in-memory allow
            # after the guard has denied because persistence failed.
            if self._audit_path is None or not self._append_audit_file(record):
                raise RuntimeError("输入防护审计写入失败")
            self._audit.append(record)
            if len(self._audit) > AUDIT_MEMORY_LIMIT:
                self._audit = self._audit[-AUDIT_MEMORY_LIMIT:]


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
