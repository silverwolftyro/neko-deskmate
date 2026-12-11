"""同桌猫（agent_deskmate）—— N.E.K.O 被动监听插件。

基本版（M0-lite）路线：骨架能加载 → Claude Code 转录 tail + 网关元数据观测 →
L0 规则层 → SDK 播报 → 审批中继 → 零 key 行为。
当前进度：**M0-lite-4 播报**（观测轮询跑在 3 秒 timer 上，scan_now 是只读诊断入口）。

三条红线（详见 AGENTS.md）：
  1. 播报只能走 push_message(source=..., visibility=[...], ai_behavior=...)，
     source 必须显式，纯播报必须 ai_behavior="blind"（默认 respond 会让角色开口）；
  2. 审批交互只能走 create_card + data-neko-action；
  3. 零 key 只跑 L0 规则层，解释/建议类必须提示"需配 key"。

宿主约束（AGENTS.md，违反会返工）：
  - 只 import plugin.sdk.plugin，不碰 utils.* / plugin.core / plugin.sdk.shared；
  - 不用 print，日志走 self.logger（{} 占位符风格）；
  - 不硬编码路径：被观测目录/数据库来自配置，代码只做 expanduser；
  - startup 快进快出（默认 10s 预算，返回时它创建的任务会被取消）；
  - 永不 await push_message——它入队后就会抛 TypeError，重试等于发两条。
"""

from __future__ import annotations

import asyncio
import hashlib
import html as _html
import json
import os
import queue
import subprocess
import time
from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

from plugin.sdk.plugin import (
    CardSubmissionError,
    Err,
    NekoPluginBase,
    Ok,
    SdkError,
    lifecycle,
    llm_tool,
    neko_plugin,
    plugin_entry,
    timer_interval,
    tr,
    ui,
)
from pydantic import BaseModel, Field

from . import hookhealth
from .adapters import (
    ClaudeCodeAdapter,
    CodexAdapter,
    GatewayAdapter,
    OpenCodeAdapter,
    PollBatch,
)
from .adapters.claude_code import (
    CwdCache,
    iter_transcript_files,
    read_new_transcript_events,
)
from .adapters.codex import DEFAULT_SESSIONS_DIR
from .adapters.discovery import discover_agents, observed_data_path
from .adapters.gateway import GatewayReadError, current_watermark, read_new_gateway_events
from .adapters.opencode import OpenCodeReadError
from .adapters.sessions import (
    gateway_app_types,
    glance_gateway_sessions,
    glance_transcript_sessions,
)
from .agent_intent import read_agent_intent
from .agentquery import TOOL_DESCRIPTION, TOOL_NAME, TOOL_PARAMETERS, TOOL_TIMEOUT, empty_answer, summarize
from .approval import (
    ADVICE_STATE_FALLBACK,
    ADVICE_STATE_READY,
    APPROVE_ALLOW,
    AUTH_SCOPE_FINAL_REPLY_CLOUD,
    AUTH_SCOPES,
    AUTHORIZATION_HEADLINE,
    AUTO_LOW_RISK_ONLY,
    AUTO_OFF,
    CARD_CSS,
    DECIDED_BY_AI,
    DECIDED_BY_TERMINAL,
    DECIDED_BY_USER,
    DEFAULT_WARNING_FIRST_N,
    PLAN_REVIEW_TOOL,
    RULE_DISCARD,
    VERBOSITIES,
    VERBOSITY_STANDARD,
    ApprovalGateway,
    WarningPolicy,
    advice_text,
    auto_allow_notice,
    auto_allow_setting_line,
    build_authorize_actions,
    build_authorize_html,
    build_card_actions,
    build_card_html,
    build_explain_html,
    build_result_html,
    explain_request,
    is_known_advice_state,
    local_facts_for,
    plan_review_explanation,
    request_has_command,
    safe_conclusion,
    tool_action_explanation,
    tool_action_summary,
    warning_key,
    warning_mode_for_tier,
)
from .auto_review import REVIEW_BATCH_MAX, REVIEW_MAX_COMMAND_CHARS, AutoReviewer
from .background import normalize_background_silence
from .broadcast import (
    NOTICE_MERGE_SECONDS,
    NOTICE_PRIORITY,
    Broadcaster,
    NoticeMerger,
    _light_key,
    broadcast_notice,
    describe_actor,
    push_text,
    render_text,
    speak,
)
from .codex_hooksetup import (
    CC_RELAY_SCRIPT_NAME,
    CODEX_RELAY_SCRIPT_NAME,
    build_config,
    codex_hooks_path,
    codex_relay_script,
    grant_trust,
    installed_codex_relay_path,
    trust_state,
    uninstall_config,
    write_config,
)
from .codex_hooksetup import (
    status as codex_hook_status_of,
)
from .command_facts import heredoc_script_summary
from .commands import (
    COMMAND_DISPLAY_MAX,
    CONCLUSION_UNSURE,
    analyze_command,
    command_length,
    destroys_irreversible_state,
    opacity_is_the_only_reason,
    parse_uncertainty,
)
from .event_order import EventOrderBuffer
from .events import (
    AGENT_CLAUDE_CODE,
    EVENT_TOOL_RESULT,
    EVENT_TURN_END,
    UnifiedEvent,
    attribute,
    delegated_server,
)
from .final_reply import (
    FINAL_REPLY_RETRY_SECONDS,
    MODE_INFO,
    FinalReplyManager,
    final_reply_mode,
)
from .gated import (
    GATED_DEGRADED_WINDOW_SECONDS,
    MODE_DEGRADED,
    GatedFailureLog,
)
from .hookhealth import (
    OUTDATED,
    SCRIPT_MISSING,
    SERVICE_DOWN,
    classify_hook,
    classify_input_guard_hook,
    classify_session_end_hook,
    refine_with_relay,
)
from .hooksetup import (
    INPUT_GUARD_POLICY_NAME,
    INPUT_GUARD_SCRIPT_NAME,
    PRE_SKILL_EVENT_NAME,
    PRE_TOOL_EVENT_NAME,
    SECURITY_ALERT_SCRIPT_NAME,
    SESSION_END_EVENT_NAME,
    STOP_EVENT_NAME,
    atomic_write_json,
    claude_code_version,
    ensure_relay_token,
    input_guard_version_supported,
    install_hook,
    installed_hook,
    relay_matches,
    settings_path,
    source_relay_path,
    sync_input_guard,
    sync_relay,
    uninstall_hook,
)
from .hooksetup import (
    selfcheck as relay_selfcheck,
)
from .http_transport import validate_http_url
from .input_control_guard import (
    DEFAULT_INPUT_GUARD_ACTIVE_LEASE_SECONDS,
    DEFAULT_INPUT_GUARD_TIMEOUT_SECONDS,
    InputControlGuard,
)
from .input_control_store import InputControlStore
from .model_advice import (
    STATE_AUTH_FAILED,
    STATE_BAD_RESPONSE,
    STATE_DISABLED,
    STATE_ERROR,
    STATE_INVALID,
    STATE_NO_KEY,
    STATE_OK,
    STATE_TIMEOUT,
    STATE_UNAUTHORIZED,
    ModelAdvisor,
)
from .panel_state import build_panel_state
from .progress import ROLE_BOUNDARY, ROLE_OUTCOME, ROLE_WAITING, Light, signal_from_event
from .rules import (
    Coalescer,
    RuleHit,
    evaluate_delegation,
    evaluate_delete_segments,
    evaluate_failure,
    evaluate_transcript_error,
    merge_multi_delete,
)
from .security_alert import (
    SECURITY_ALERT_SPOOL_FILENAME,
    SecurityAlertManager,
    SecurityAlertStore,
)
from .tracker import (
    BACKGROUND_CLEAR,
    DEFAULT_CONFIG,
    Notice,
    ProgressTracker,
    TrackerConfig,
)
from .viewcard import (
    ENTRY_VIEW_CLOSE,
    ENTRY_VIEW_DECIDE,
    ENTRY_VIEW_PROBE,
    VIEW_CSS,
    build_closed_html,
    build_probe_result_html,
    build_view_actions,
    build_view_html,
    new_probe_id,
)
from .waiting_view import (
    HUB_CONFIRM_BACKGROUND_END_ENTRY,
    HUB_DISMISS_ENTRY,
    HUB_RESTORE_ACTION,
    HUB_RESTORE_CARD_ENTRY,
    HUB_SNOOZE_SECONDS,
    HUB_TOGGLE_ENTRY,
    INPUT_GUARD_DECIDE_ENTRY,
    INPUT_GUARD_REVOKE_ENTRY,
    MAX_SESSIONS,
    SECURITY_ALERT_ACK_ENTRY,
    TITLE,
    WAITING_CSS,
    WAITING_RETRY_SECONDS,
    HubDismissal,
    IgnoredCard,
    InputGuardRow,
    SecurityAlertRow,
    WaitingState,
    build_waiting_actions,
    build_waiting_html,
    build_waiting_summary,
    hub_dismissal_hides,
    ignored_card,
    normalize_stopped_retention,
    session_cards,
)
from .warncount import COUNTS_FILENAME


def _speak_notice(push, notice, *, source: str, logger) -> tuple[str, str]:
    """把一条通知**让她念出来**（0.6.14 起：口播与聊天留底分离）。

    为什么不能给 ``broadcast_notice`` 传 ``ai_behavior="respond"`` 了事：
    那个函数把原文推上 chat（``visibility=["chat"]``）**同时**打 respond，
    形状是"让她评论一段已经显示出来的文字"——原文和她的回复各出现一次。
    ``speak()`` 才是"让她把这段念出来"：respond 指示配 ``visibility=[]``
    （指令不上屏），另发一条 blind 留底把精确文字留下。

    返回 ``sent`` / 留底那条的结果，**永不抛异常**（``speak`` 自己兜住）。

    **念的与留底的是两句不同的话**（2026-11-26 真机逼出来的）：

    - 念的用 ``notice.spoken``——短、能念、**没有路径没有 UUID**。
      她把整条原文念出来的那次，用户原话是「他把这句话读出来了，
      他真就读出来了」「特别是直接读路径，那个更不应该」。
    - 留底的用 ``notice.lines()``——完整精确记录，给人复制粘贴查的。
      语音只能算附赠，精确文字永远靠这条。
    """
    spoken = notice.spoken or notice.headline
    said, kept = speak(
        push, spoken,
        source=source, logger=logger,
        priority=NOTICE_PRIORITY.get(_light_key(notice.light), 5),
        tag=_light_key(notice.light),
        keep="\n".join(notice.lines()),
        log_content=getattr(notice, "log_content", True),
    )
    return said, kept


# 聊天里显示的来源标签。红线 1：source 必须显式传，不能用默认空串。
SOURCE = "agent_deskmate"
PENDING_COMPLETIONS_FILENAME = "pending-completions.json"

# 当前阶段标记，原样出现在 status 入口的 ``stage`` 字段里。
# **阶梯是规划期的产物，别把它当成"功能清单"读**——阶梯之外还做了
# A 批（审批可信度）与 B 批（闸门与观测），见 README 的状态表。
# 改这个值之前先看 README：两边对不上，用户会以为插件降级了。
STAGE = "M0-lite-6"

# dump_events 读转录时往回扫的字节数。转录单文件可到数 MB，全量倒进来没意义。
TRANSCRIPT_TAIL_BYTES = 65536

# 单轮最多播几条，防止适配器积压后一次刷屏。
# 超出的部分进 ``_pending_pushes`` 队列，**下一轮接着发，不是丢掉**。
MAX_BROADCAST_PER_TICK = 5

# 观测事件重放账本：只存 ID 与处理阶段，不存事件内容或路径。
EVENT_DEDUP_MAX = 4096
EVENT_ORDER_MAX = 4096
EVENT_ORDER_GRACE_SECONDS = 3.0
EVENT_STATE_FED = 1
EVENT_STATE_DONE = 2


def _event_order_buffer(plugin: Any) -> EventOrderBuffer:
    """Lazily create ordering state, including for lightweight test hosts."""
    order = getattr(plugin, "_event_order", None)
    if order is None:
        order = plugin._event_order = EventOrderBuffer(
            max_items=EVENT_ORDER_MAX,
            grace_seconds=EVENT_ORDER_GRACE_SECONDS,
        )
    return order

# 单轮审批卡并发上限：模型 worker 已有界，SDK 建卡/结算也不能一次全放出去。
MAX_CARD_TASKS_PER_TICK = 8

# speak_test 的台词长度上限。侦查笔记的实测：句子越长她越容易跑偏
# （改写、加舞台提示、吞尾巴）。80 是判断值不是测出来的阈值，但方向明确——
# 这个入口是调试用的，不是让她念课文。
SPEAK_TEST_MAX = 80

# 积压队列的硬顶。第一道防线是 Coalescer（把 100 条相似删除合成一两条），
# 这个队列只是兜持续洪水的。超顶时丢**最旧**的——正在发生的动作比
# 30 秒前发生过的更值得被看见，而两边都还在审计里可查。
MAX_PENDING_PUSHES = 50

# 积压任务超过这个年龄直接丢弃：恢复/重载时不应该把几分钟前的旧播报
# 一次性倒出来。审计仍保留事实，Hub 只显示真正发成功的通知。
PUSH_JOB_TTL_SECONDS = 15.0
# 自动放行通知的最低间隔；同一批只播一条，其余去审计看。
AUTO_ALLOW_NOTICE_INTERVAL = 5.0


def _prune_pending_jobs(jobs: list[Callable[[], str]], now: float) -> list[Callable[[], str]]:
    """丢掉超过 TTL 的旧任务，避免恢复时集中释放。"""
    return [
        job for job in jobs
        if getattr(job, "persistent", False)
        or getattr(job, "event_id", "")
        or now - float(getattr(job, "created_at", now)) <= PUSH_JOB_TTL_SECONDS
    ]


@dataclass
class _PushJob:
    """带创建时间的推送任务；旧任务在恢复时直接过期。"""

    fn: Callable[[], str]
    created_at: float
    event_id: str = ""

    def __call__(self) -> str:
        return self.fn()


def _deliver_notice(plugin: Any, notice: Notice, *, voice_on: bool,
                    has_key: bool) -> str:
    """执行时才决定是否语音，并在真正发送成功后记入 Hub。"""
    broadcaster = plugin._broadcaster
    if broadcaster is None:
        return "dropped"
    speakable = (_should_speak(notice) and getattr(notice, "voice_allowed", True)
                 and has_key and voice_on and broadcaster.speak)
    reservation = previous = 0.0
    if speakable:
        reserve = getattr(broadcaster, "reserve_ai_behavior", None)
        if reserve is not None:
            behavior, reservation, previous = reserve()
        else:
            behavior = broadcaster.resolve_ai_behavior()
    else:
        behavior = "blind"
    if speakable and behavior == "respond":
        result = _speak_notice(
            plugin.push_message, notice,
            source=SOURCE, logger=plugin.logger)
        sent = (isinstance(result, tuple) and len(result) == 2
                and result[1] == "sent")
    else:
        result = broadcast_notice(
            plugin.push_message, notice,
            source=SOURCE, logger=plugin.logger,
            ai_behavior=behavior,
            log_content=getattr(notice, "log_content", True))
        sent = result == "sent"
    if behavior == "respond":
        audio_sent = (isinstance(result, tuple) and len(result) == 2
                      and result[0] == "sent")
        if audio_sent:
            broadcaster.mark_respond_sent()
        else:
            refund = getattr(broadcaster, "refund_respond_reservation", None)
            if refund is not None:
                refund(reservation, previous)
    if sent:
        # 完成摘要正文只留在 tracker 与本次投递链路，不进入 Hub 的最近
        # 播报记忆；附加解读的 headline 是固定标题，仍按原逻辑保留。
        if getattr(notice, "kind", "") != "completion_summary":
            plugin._recent_notices.append(notice.headline)
            records = getattr(plugin, "_recent_notice_records", None)
            if records is not None:
                key = (str(getattr(notice, "agent", "") or ""),
                       str(getattr(notice, "session", "") or ""))
                records.append((key, notice.headline))
        return "sent"
    return "dropped"


class _NoticeJob:
    """执行时才决定是否语音；摘要正文只在本次投递链路短暂存在。"""

    def __init__(self, plugin: "AgentDeskmatePlugin", notice: Notice, *,
                 created_at: float, voice_on: bool, has_key: bool,
                 event_id: str = "") -> None:
        self.plugin = plugin
        self.notice = notice
        self.created_at = created_at
        self.voice_on = voice_on
        self.has_key = has_key
        self.event_id = event_id
        self.persistent = notice.role in {ROLE_BOUNDARY, ROLE_WAITING}

    def __call__(self) -> str:
        return _deliver_notice(
            self.plugin, self.notice,
            voice_on=self.voice_on, has_key=self.has_key)


# 单个观测源连续失败时，日志最短间隔多少秒（B4）。
# 网关库锁是**持续状态**：不限制的话每 3 秒一条 warning，
# 日志会比播报还吵，真正要看的删除记录被冲掉。
SOURCE_ERROR_LOG_EVERY = 60.0

# B11 压掉的播报在「日志」页留几条痕迹。
# 压的时候静默是对的（B11 的目的就是少打扰），但静默到无迹可查不行：
# 2026-11-26 真机，用户打开「日志」页看到"还没有记录。"，
# 而插件刚刚吞了两条删除播报，面板上一个字都不提。
# 20 条够覆盖"刚才那几下是什么"，又不至于把这一页变成第二条播报流。
REVIEW_LOG_LIMIT = 20

# scan_now 每个数据源最多回看多少条事件。只读诊断，够看出规则对不对就行。
SCAN_EVENT_COUNT = 50

# scan_now 回显几条"将要播报"的原文，超过就截断。
SCAN_SAMPLE_LIMIT = 3

# 「审批挂起已解除」的记账保留多久。用来给同一张卡只释放一次——
# approval.snapshot() 按 retention（默认一小时）留着已了结记录，
# 不记账的话同一会话每分钟又被"释放"一次。取两小时是留足余量，
# 超时的条目对释放早就没有意义了（动作要么已闭环、要么已作废）。
GATE_RELEASE_MEMORY_SECONDS = 7200.0

# 审批中继默认端口。装进 Claude Code settings 的那条 command hook 用它，
# 改它之后必须重跑 hook_install，否则中继还在打旧端口（启动时会核对并报警）。
HOOKS_DEFAULT_PORT = 48921
# Claude Code 的 hook 超时（官方默认 600s）。我们的到期时间必须明显小于它，
# 否则我们还没到期宿主先断开，pending 永远等不到标记。
HOOK_TIMEOUT_SECONDS = 600
# 审批默认到期：hook 600s 前 30 秒。只标记 expired，不发任何决定。
DEFAULT_TIMEOUT_SECONDS = 570.0
DEFAULT_RETENTION_SECONDS = 3600.0


def code_fingerprint(plugin_dir: Any) -> str:
    """当前加载的代码指纹。规格 §17.6：用户在插件管理器里看不出跑的是哪一版。

    两条路，**都不假设 git 存在**（打包后没有 .git，git 也可能不在 PATH）：

    1. 有 .git 且 git 可用 → ``git rev-parse --short HEAD``
    2. 否则 → 插件自己的 .py 文件内容哈希（排序后拼起来算，保证稳定）

    刻意不 import hashlib/subprocess 到 async 函数里：本函数是同步的，
    在 startup 里被调用。subprocess 放在同步函数里也顺带避开 ASYNC 规则。
    """
    root = Path(plugin_dir)
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(root), capture_output=True, text=True, timeout=10, check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    digest = hashlib.sha256()
    try:
        for path in sorted(root.glob("*.py")):
            digest.update(path.name.encode("utf-8"))
            digest.update(path.read_bytes())
    except OSError:
        return "unknown"
    return "sha256:" + digest.hexdigest()[:12]


def _escape(text: str) -> str:
    """通用 HTML 转义。工具参数是 Agent 产的，不能当可信 HTML 直接拼。"""
    return _html.escape(str(text), quote=True)


class ExplainContextUpdate(BaseModel):
    """复核上下文开关的严格输入契约。"""

    enabled: bool = Field(default=False, strict=True)


class ModelConnectionUpdate(BaseModel):
    """统一模型连接输入；密钥只在本次 action 内存中流转。"""

    protocol: str = Field(default="openai", max_length=16)
    base_url: str = Field(default="https://api.deepseek.com", max_length=2048)
    model: str = Field(default="deepseek-chat", max_length=256)
    api_key: str = Field(default="", max_length=4096, repr=False,
                         json_schema_extra={"writeOnly": True})
    clear_api_key: bool = Field(default=False, strict=True)


class NotificationSettingsUpdate(BaseModel):
    """首屏通知设置；未提供的字段保持不变。"""

    boundary_notify: bool | None = Field(default=None, strict=True)
    failure_profile: str | None = Field(default=None, max_length=16)
    final_reply_mode: str | None = Field(default=None, max_length=16)
    final_reply_completion: bool | None = Field(default=None, strict=True)
    voice: bool | None = Field(default=None, strict=True)


class HubCardSettingsUpdate(BaseModel):
    """Hub 已关闭卡片保留时长；未提供的字段保持不变。"""

    closed_user_exit_seconds: int | None = Field(
        default=None, strict=True, ge=0, le=86400)
    closed_session_clear_seconds: int | None = Field(
        default=None, strict=True, ge=0, le=86400)
    closed_unknown_seconds: int | None = Field(
        default=None, strict=True, ge=0, le=86400)
    background_silence_seconds: int | None = Field(
        default=None, strict=True, ge=0, le=86400)
    input_guard_enabled: bool | None = Field(default=None, strict=True)
    input_guard_timeout_seconds: int | None = Field(
        default=None, strict=True, ge=1, le=240)
    input_guard_active_lease_seconds: int | None = Field(
        default=None, strict=True, ge=1, le=3600)
    input_guard_emergency_backend: str | None = Field(
        default=None, strict=True, max_length=16)


class StatusReply(BaseModel):
    """status 入口的输出契约。返回模型实例，不要返回 dict。"""

    status: str = Field(description="running / stopped")
    plugin_id: str = Field(description="插件 id，恒为 agent_deskmate")
    source: str = Field(description="播报来源标签，恒为 agent_deskmate")
    stage: str = Field(description="当前所处的 M0-lite 阶段")
    uptime_sec: float | None = Field(default=None, description="运行秒数；未启动为 null")
    adapters: dict[str, str] = Field(default_factory=dict, description="各观测适配器的就绪状态")
    approval: dict[str, int] = Field(
        default_factory=dict,
        description="审批中继状态：running / pending / allow / deny / ai / expired",
    )
    authorization: dict | None = Field(
        default=None,
        description="授权状态：granted / scopes / version / confirmed_time。"
                    "审批服务未运行时为 null",
    )
    build: str = Field(default="", description="代码指纹：git short sha 或内容哈希")
    hook: dict = Field(
        default_factory=dict,
        description="审批 hook 装配状态：installed / settings_file / port",
    )
    model: dict = Field(
        default_factory=dict,
        description="模型建议配置状态：enabled / configured / model / protocol。"
                    "**不含 api_key**",
    )


class DumpEventsReply(BaseModel):
    """dump_events 入口的输出契约。"""

    count: int = Field(description="实际返回的事件条数")
    events: list[dict] = Field(description="统一事件列表，最新在最后")
    sources: dict[str, str] = Field(default_factory=dict, description="各数据源的读取情况")


class PendingListReply(BaseModel):
    """pending_list 入口的输出契约：未决 + 已了结未删的。"""

    count: int = Field(description="返回的条数")
    pending: int = Field(description="其中还没决定的条数")
    items: list[dict] = Field(description="最新在前")


class AuditListReply(BaseModel):
    """audit_list 入口的输出契约。"""

    count: int = Field(description="返回的条数")
    items: list[dict] = Field(description="最新在前")
    text: str = Field(description="同一份审计的纯文本，便于直接复制导出")


class ScanNowReply(BaseModel):
    """scan_now 入口的输出契约。只读诊断：一次也不发送播报。"""

    events_read: int = Field(description="本轮实际检查的统一事件条数")
    hits: int = Field(description="规则命中条数（未去重）")
    broadcasts: int = Field(description="去重后预计会播报的条数")
    top_rules: list[dict] = Field(description="命中规则分布，按条数降序，如 [{'rule': 'delete', 'count': 3}]")
    samples: list[str] = Field(description="最多 3 条将要播报的原文，用于肉眼确认")
    sources: dict[str, str] = Field(default_factory=dict, description="各数据源的读取情况")


def _expand(path_value: object) -> Path | None:
    """展开配置里的 ~ 和环境变量；**没配置就返回 None**，不返回 Path()。

    不能返回 ``Path()``：它等于 ``.``，而 ``Path(".").is_dir()`` 是真的。
    于是缺配置会静默变成"观测当前工作目录"——插件进程的 cwd 是宿主的目录，
    那会扫出一堆无关 jsonl，还会打出"适配器就绪"的假日志。
    （这个坑是 test_scan 的缺配置用例当场抓到的。）
    """
    text = str(path_value or "").strip()
    if not text:
        return None
    return Path(os.path.expanduser(os.path.expandvars(text)))


MINE_ROOTS_MAX = 32
MINE_ROOT_MAX_CHARS = 1024


def _normalize_root(text: str) -> str:
    """把用户手敲的根目录归一成一种：``/`` → ``\\``，去末尾分隔符。

    **盘根的尾巴必须留住**（2026-11-29 修）。``C:\\`` 去掉尾巴会变成 ``C:``，
    而 ``os.path.abspath("C:")`` 的含义是"进程当前所在驱动器上的当前目录"，
    不是 C 盘根——`events._under_any` 走的正是这条。于是同一份配置换个
    启动目录就归到不同的盘里去：可能只匹配到一个子目录，也可能匹配整个 C:。
    存一个用户没写过的路径，比不归一更糟。

    ``"/"`` 也要归一成 ``"\\"``（原来它靠调用方的 ``or text`` 逃过归一化，
    原样存成 ``/``，配置里于是有两种写法——正是这个函数要消灭的东西）。
    """
    normalized = text.replace("/", "\\")
    while len(normalized) > 1 and normalized.endswith("\\"):
        trimmed = normalized[:-1]
        # ``C:\`` 的尾巴是路径的一部分；``\``（当前驱动器根）同理。
        # 判据：去掉尾巴后只剩一个字符（盘根），或是两字符的驱动器名。
        if len(trimmed) <= 1 or (len(trimmed) == 2 and trimmed[1] == ":"):
            break
        normalized = trimmed
    return normalized


def _to_number(value: object, default: float) -> float:
    """配置里的数值容错转换；坏值退回默认，不让观测循环崩。"""
    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    return result if result == result else default


def _hub_card_retention(config: dict[str, Any]) -> dict[str, float]:
    """读取 Hub 已关闭卡片的三档保留时长；坏值由纯函数退回默认。"""
    progress = config.get("progress")
    section = progress if isinstance(progress, dict) else {}
    return normalize_stopped_retention({
        "user_exit": section.get("closed_user_exit_seconds"),
        "session_clear": section.get("closed_session_clear_seconds"),
        "unknown": section.get("closed_unknown_seconds"),
    })


def _background_silence_seconds(config: dict[str, Any]) -> float:
    """后台状态静默上限；0 表示只在 Hub 展示，不标记超时。"""
    return normalize_background_silence(
        _tracker_section(config).get("background_silence_seconds"))


def _input_guard_settings(config: dict[str, Any]) -> tuple[bool, float, float]:
    section = _tracker_section(config)
    enabled = _to_bool(section.get("input_guard_enabled"), True)
    timeout = _to_number(
        section.get("input_guard_timeout_seconds"),
        DEFAULT_INPUT_GUARD_TIMEOUT_SECONDS,
    )
    lease = _to_number(
        section.get("input_guard_active_lease_seconds"),
        DEFAULT_INPUT_GUARD_ACTIVE_LEASE_SECONDS,
    )
    return enabled, min(240.0, max(1.0, timeout)), min(3600.0, max(1.0, lease))


def _to_bool(value: object, default: bool) -> bool:
    """配置里的布尔容错转换。只认显式的 true/false，其余（含 None）退回默认。"""
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return default


def _watch_section(config: dict[str, Any]) -> dict[str, Any]:
    """从 ``[agent_deskmate]`` 整节里取 ``watch`` 子表；没有就是空 dict。"""
    section = config.get("watch")
    return section if isinstance(section, dict) else {}


def _approval_section(config: dict[str, Any]) -> dict[str, Any]:
    """从 ``[agent_deskmate]`` 整节里取 ``approval`` 子表（规格 §5）。"""
    section = config.get("approval")
    return section if isinstance(section, dict) else {}


def _model_section(config: dict[str, Any]) -> dict[str, Any]:
    """从 ``[agent_deskmate]`` 整节里取 ``model`` 子表（5b：模型建议）。

    刻意不写死供应商：``protocol`` 只有 openai / anthropic 两种形状，
    ``base_url`` 指向哪里是用户的事。默认走 DeepSeek 官方只是因为
    本机现成有 key，不是偏好。
    """
    section = config.get("model")
    return section if isinstance(section, dict) else {}


def _tracker_section(config: dict[str, Any]) -> dict[str, Any]:
    """从 ``[agent_deskmate]`` 整节里取 ``progress`` 子表（C 批 §三）。

    键名叫 ``progress`` 而不叫 ``tracker``：对用户说的是"进度播报"，
    ``tracker`` 是实现里的类名。配置键不该泄露实现细节——今天叫 tracker，
    明天换掉实现，用户的配置文件不该跟着一起失效。
    """
    section = config.get("progress")
    return section if isinstance(section, dict) else {}


def _debug_section(config: dict[str, Any] | None) -> dict[str, Any]:
    """``[agent_deskmate.debug]`` 子表。**全是开发期用的东西，默认全关。**

    2026-11-28 新建（深审 I 条）。第一个键是 ``view_probe``。
    单独一段而不是塞进 ``progress``：这些开关的用户不是最终用户，
    混在一起会让人以为它们和语音/面板一样该随手调。
    """
    if not isinstance(config, dict):
        return {}
    section = config.get("debug")
    return section if isinstance(section, dict) else {}


#: 项目名给模型的两个档。见 ``agentquery._scrub``。
WORKSPACE_MODE_DIRNAME = "dirname"    # 末级目录名（默认）
WORKSPACE_MODE_LABEL = "label"        # 「项目 A」——一个字节真实路径都不给


def _workspace_mode_of(config: dict[str, Any] | None) -> str:
    """``[agent_deskmate.progress].workspace_mode`` → 给模型的那一档。

    **默认 ``dirname``**：用户在问"我在弄哪个项目"，没有目录名 Yui 答不了，
    这个工具就退化成"有几个会话在跑"。所以默认给末级目录名，
    并且这件事写在 README 与设置页里——**披露要让人知道，不是偷偷给**。

    ``label`` 给不想让任何目录名出机器的人：只说「项目 A」「项目 B」。

    坏值退回默认：这一档是披露宽严，猜错一个更严的方向没有意义
    （猜松了才是泄），所以坏值按最常用的那一档走，不按最严的。
    """
    raw = _tracker_section(config or {}).get("workspace_mode")
    text = str(raw or "").strip().lower()
    if text == WORKSPACE_MODE_LABEL:
        return WORKSPACE_MODE_LABEL
    return WORKSPACE_MODE_DIRNAME


def _tracker_config(section: dict[str, Any]) -> TrackerConfig:
    """配置子表 → TrackerConfig。缺键取默认，坏值退回默认（不让观测循环崩）。

    刻意**不做 clamp**：这些阈值是"多久没动静算异常"，用户填 0 或填 10^9
    只影响他自己看到的播报密度，没有安全后果。真正决定"会不会误报"的是
    真机 dry run 的实测（136 → 21 条），不是配置校验。

    ``failure_profile`` 控制失败提醒档位，默认 light。light/medium 不会
    因单次失败立刻标红；只有 heavy 立即标红。非法档位退回 light。
    """
    profile = str(section.get("failure_profile", "light")).strip().lower()
    if profile not in {"light", "medium", "heavy"}:
        profile = "light"
    return TrackerConfig(
        wait_escalate_seconds=_to_number(
            section.get("wait_escalate_seconds"), DEFAULT_CONFIG.wait_escalate_seconds),
        unclosed_action_seconds=_to_number(
            section.get("unclosed_action_seconds"), DEFAULT_CONFIG.unclosed_action_seconds),
        boundary_round_seconds=_to_number(
            section.get("boundary_round_seconds"), DEFAULT_CONFIG.boundary_round_seconds),
        completion_quiet_seconds=_to_number(
            section.get("completion_quiet_seconds"), DEFAULT_CONFIG.completion_quiet_seconds),
        fail_coalesce_seconds=_to_number(
            section.get("fail_coalesce_seconds"), DEFAULT_CONFIG.fail_coalesce_seconds),
        failure_confirm_seconds=_to_number(
            section.get("failure_confirm_seconds"), DEFAULT_CONFIG.failure_confirm_seconds),
        failure_profile=profile,
        # 「这一轮跑完了」**产品默认开口**。契约默认是关
        # （progress.NOTIFY_DEFAULTS：知会类且最吵），2026-11-26 用户明确
        # 要求跑完要提醒、而且要 Yui 说出来——更具体的需求覆盖那条默认。
        # 想关：``[agent_deskmate.progress] boundary_notify = false``。
        extra_notify_roles=frozenset(
            {ROLE_BOUNDARY} if _to_bool(section.get("boundary_notify"), True)
            else ()),
    )


def _should_speak(notice: Notice) -> bool:
    """这条通知值不值得让 Yui 开口念一遍。纯函数，单测直接打表。

    2026-11-27 按 `06-随手笔记/待处理命题.md` §2 那张**已经定稿**的表落地。
    那张表的原则是「按值不值得打断人分，不按事件多少分」，只给三类：

    - **项目出节点**——这一轮跑完了（boundary）、出事了（outcome 失败）。
      问卷两条核心痛点「不知道进度」「出错发现晚」的直接兑现。
    - **要你动手**——它停下来等你了（waiting）。

    非审批等待已有事件源：``progress._ROLE_FOR_EVENT`` 映射
    ``waiting_input`` / ``waiting``，并区分 input 与 question 等等待原因。
    审批 / 计划审核由 tracker 在源头抑制 Notice，只保留卡片 / Hub / HUD
    状态；这里保留 WAITING 角色不会把审批等待带进聊天或语音。

    ``action`` **刻意不在里面**：每一步工具调用都念一句就是滴答式播报，
      问卷补充槽原话「被 review / CI 反复唤醒烧钱」。语音比卡片侵入性高
      一个量级，所以宁可漏一念，不可多一念。

    outcome 额外挡一道灯：今天 outcome 的通知**全是**失败（成功的 outcome
    不产通知，见 ``tracker._on_outcome``），但不靠这个隐含前提——哪天加了
    "成功也播一条"，它不该自动开始念。
    """
    if notice.role not in SPOKEN_ROLES:
        return False
    if notice.role == ROLE_OUTCOME and notice.light is not Light.ERROR:
        return False
    return True


#: 要让 Yui 念出来的角色。见 ``_should_speak``。
SPOKEN_ROLES = frozenset({ROLE_BOUNDARY, ROLE_OUTCOME, ROLE_WAITING})


# 「调用结果码 → 卡片展示状态」的显式映射。
# 只有这里做这件事（见 _advice_for_card 的文档）。
# 刻意**穷举** model_advice 的每个 STATE_*：漏一个就意味着那个失败档位
# 会落到兜底态——功能上安全（卡片照样出），但用户看不到具体原因。
# 所以漏映射时 _degraded_advice 会记 warning，测试也会盯住这张表覆盖全。
_DISPLAY_STATE_FOR_OUTCOME = {
    # 成功：卡片渲染「建议 + 理由 + 依据」三行。内容由 _advice_for_card 填，
    # 状态名走这张表——保证"成功对应哪个展示态"也只有一处定义。
    STATE_OK: ADVICE_STATE_READY,
    STATE_NO_KEY: "no_key",
    STATE_AUTH_FAILED: ADVICE_STATE_FALLBACK,
    STATE_TIMEOUT: ADVICE_STATE_FALLBACK,
    STATE_INVALID: ADVICE_STATE_FALLBACK,
    STATE_BAD_RESPONSE: ADVICE_STATE_FALLBACK,
    STATE_DISABLED: ADVICE_STATE_FALLBACK,
    STATE_UNAUTHORIZED: "unauthorized",
    STATE_ERROR: ADVICE_STATE_FALLBACK,
}


def _command_of(request: Any) -> str:
    """从审批请求里取**完整**命令原文。

    2026-11-22 A 批之前这里是从 ``tool_summary`` 反推的：摘要被截到
    120 字，于是模型与卡片都只看得到命令的开头，而风险判定读的是全文——
    一条 150 字的命令在末尾挂 ``&& rm -rf ~``，判定看得见、人和模型都
    看不见。现在 ``ApprovalRequest`` 上直接带一份 ``full_command``，
    这里优先用它，不再有人从截断文本里反推。

    回退分支留给不带的调用方（老测试、别的构造路径）：宁可少一截，
    不要切错——所以仍按"工具名:"前缀剥一次。
    """
    full = str(getattr(request, "full_command", "") or "")
    if full.strip():
        return full
    if not request_has_command(request):
        return ""
    summary = str(getattr(request, "tool_summary", "") or "")
    name = str(getattr(request, "tool_name", "") or "")
    if name and summary.startswith(f"{name}:"):
        return summary[len(name) + 1:].strip()
    return summary


def _verbosity_of(config: dict[str, Any]) -> str:
    """「这是什么」讲多细。认不出的值按 standard——不猜用户想要多细。"""
    raw = str(_approval_section(config).get("explain_verbosity")
              or VERBOSITY_STANDARD).strip().lower()
    return raw if raw in VERBOSITIES else VERBOSITY_STANDARD


def _explain_context_enabled(config: dict[str, Any]) -> bool:
    """复核是否附带 Claude Code / Codex 对话上下文。默认关，关闭时完全不读文件。"""
    return _to_bool(_approval_section(config).get("explain_include_context"), False)


def _rule_conclusion(rule: str, severity: str, action_class: str, *,
                     unknown: bool = False, uncertain: bool = False) -> str:
    """说明卡与主卡共用同一套高风险口径。

    ``unknown`` / ``uncertain`` 只改变展示：没有识别出具体动作或解析不确定时，
    不再用“可继续”安慰用户；分类、门控与回填仍由既有事实决定。
    """
    if (rule == RULE_DISCARD or severity == "critical"
            or action_class == "irreversible"):
        return "建议拒绝"
    if unknown or uncertain:
        return "需你确认"
    if severity == "warn":
        return "谨慎确认"
    return "可继续"


def _task_evidence_supported(evidence: str, intent: dict[str, str]) -> bool:
    """任务证据必须是上下文中的逐字片段，不能只共享一个短前缀。"""
    text = "".join(str(evidence or "").split()).lower()
    if len(text) < 8:
        return False
    return any(
        text in "".join(str(intent.get(key) or "").split()).lower()
        for key in ("user_task", "agent_lead")
    )


def resolve_model_config(config: dict[str, Any], purpose: str = "advice") -> dict[str, str]:
    """模型连接的唯一解析入口。

    规范源是 ``[agent_deskmate.model]``；旧 ``approval.api_key`` 与
    ``auto_review`` 的非空覆盖值只作兼容回退。UI、advisor、reviewer、
    语音与审查开关都必须走这里，避免同一份配置多个答案。
    """
    section = _model_section(config)
    approval = _approval_section(config)
    review = config.get("auto_review")
    review = review if isinstance(review, dict) else {}
    override = review if purpose == "review" else {}
    protocol = str(override.get("protocol") or section.get("protocol")
                   or "openai").strip().lower()
    if protocol not in {"openai", "anthropic"}:
        protocol = "openai"
    return {
        "protocol": protocol,
        "base_url": str(override.get("base_url") or section.get("base_url")
                        or "https://api.deepseek.com").strip(),
        "api_key": str(override.get("api_key") or section.get("api_key")
                       or approval.get("api_key") or "").strip(),
        "model": str(override.get("model") or section.get("model")
                     or "deepseek-chat").strip(),
    }


def _advisor_from_config(config: dict[str, Any]) -> ModelAdvisor:
    """按统一连接配置造一个模型建议客户端。"""
    connection = resolve_model_config(config)
    approval = _approval_section(config)
    return ModelAdvisor(
        protocol=connection["protocol"],
        base_url=connection["base_url"],
        api_key=connection["api_key"],
        model=connection["model"],
        # 开关仍在 approval 节：ai_judgement 是"要不要建议"，
        # model 节只描述"连哪个模型"。拆开是为了不让一处配置管两件事。
        enabled=_to_bool(approval.get("ai_judgement"), False),
    )


def _has_model_key(config: dict[str, Any]) -> bool:
    """配了模型 key 吗。**``respond``（让她开口）的唯一门槛**（红线 3）。

    与 advisor / reviewer / 面板共用 ``resolve_model_config``，不再各读一套。
    """
    return bool(resolve_model_config(config)["api_key"])


def _reviewer_from_config(config: dict[str, Any]) -> AutoReviewer | None:
    """按配置造 B9 的自动审查客户端。**没配就返回 None**。

    返回 None 而不是"配一个 enabled=False 的"：那会让 ``_maybe_auto_allow``
    每次都要多判一次开关，而且状态行说不清"没接"和"关了"的区别。
    没接审查器时，B9 这条路整个不存在。

    复用 ``[agent_deskmate.model]`` 的连接信息（同一个模型端点），
    但**开关独立**：``[agent_deskmate.auto_review] enabled``。
    模型建议开着不代表要开自动审查——前者只说话，后者真的会放行。
    """
    review = config.get("auto_review")
    review = review if isinstance(review, dict) else {}
    if not _to_bool(review.get("enabled"), False):
        return None
    connection = resolve_model_config(config, purpose="review")
    reviewer = AutoReviewer(
        protocol=connection["protocol"],
        base_url=connection["base_url"],
        api_key=connection["api_key"],
        model=connection["model"],
        enabled=True,
    )
    gap = reviewer.missing()
    if gap:
        # 配了开关却缺东西：不当"没配"，要说明缺什么。
        # 静默忽略的后果是用户以为审查在跑，其实一次都没发生过。
        _REVIEWER_GAP[0] = gap
        return None
    _REVIEWER_GAP[0] = ""
    return reviewer


# 装配 B9 时缺的那一样。模块级而不是 self 上：_start_approval_service 里
# 要用它打日志，而那时 self._approval 还没建起来。
_REVIEWER_GAP: list[str] = [""]


# ── B11：播报压制审查 ──────────────────────────────────────────────────────

#: 只有这两档**有资格**送审。**critical 永远不在内**——不是配置项，
#: 是设计决定：极高危档在 approval.warning_mode_for_tier 里被钉成
#: 「强制常亮，永不递减」，理由原话是"连点 3 次删 node_modules 之后，
#: 第 4 次的 rm -rf ~ 仍要整行红字"。让模型压掉 critical 等于把那条约
#: 递减到零，比它明令禁止的还远。而且转录观测到的删除**没有审批卡片**，
#: 压掉播报就是用户根本不知道它删了东西。
#:
#: 写成常量而不是读配置：一个能把它开到 critical 的旋钮，
#: 迟早会被当成"减少打扰"拧到底。
_REVIEWABLE_SEVERITIES = frozenset({"warn", "notice"})


def _reviewable_broadcast(hit: RuleHit) -> bool:
    """这条命中够格送模型审吗。纯函数。

    只看严重度与"严重的原因"，不看规则名——和 ``auto_decide_gate``
    按动作类别排同一个理由：规则名会随规则库增删而变，靠名字判迟早漏一条。

    ``critical`` 按成文规矩永不送审（「极高危档强制常亮，永不递减」），
    那条规矩防的是**真的灾难**被模型放掉。但 2026-11-26 真机：一晚
    57 条 critical 里约 52 条是"目标被变量/通配符藏住"——我们并不知道
    要删什么，却说它严重。B8 原话「不许拿【严重】冒充一个我们并不掌握的
    事实」。用户原话：「这个根本不严重，它就只是正常的任务执行」。

    所以：**critical 里"只因为说不清而严重"的那一类可以送审**
    （``commands.opacity_is_the_only_reason``）。有真的危险目标在里面的
    （`~` / 盘根 / 系统目录 / 工作区外）一律不给送审，规矩一格没让。

    **版本控制目录同样一律不送审**（``destroys_irreversible_state``）：
    B11 给模型的授权是"识别常规"，**不是"重新定危险"**。``rm -rf .git``
    的严重度是 warn，而 warn 默认可送审——模型一句"常规"就能把这条压掉，
    而被压掉的是一次不可恢复的销毁（提交历史 + 全部未提交工作）。
    它两难（刚 clone 完删是常规），所以不升红字，但**不许没人看就过去**。
    """
    command = hit.command or hit.summary
    if hit.uncertain or hit.uncertainty_reasons or parse_uncertainty(command):
        return False
    if len(command) > REVIEW_MAX_COMMAND_CHARS:
        return False
    if destroys_irreversible_state(command):
        return False
    if hit.severity in _REVIEWABLE_SEVERITIES:
        return True
    if hit.severity != "critical":
        return False
    command = hit.command or hit.summary
    return opacity_is_the_only_reason(command, hit.working_directory)


def _downgrade_unconfirmed_critical(hit: RuleHit) -> RuleHit:
    """「说不清」的 critical 在没得到模型确认时降成 warn。

    2026-11-27 用户定调：「我倾向于不接受误报」。**没有正面证据就不该
    顶着「严重」**——那个档位是规则猜的（"目标被变量藏住了"），不是事实。

    降档**不降可见性**：照旧播、照旧上屏，用户少看到一个红字，
    不会少知道一件事。summary 里补一句实话，让它看得出为什么降。

    真有危险目标在里面的（`~` / 盘根 / 系统目录 / 工作区外）原样返回——
    那是已知事实，不靠模型确认。
    """
    if hit.severity != "critical":
        return hit
    command = hit.command or hit.summary
    if not opacity_is_the_only_reason(command, hit.working_directory):
        return hit
    return hit.model_copy(update={
        "severity": "warn",
        "summary": hit.summary + "；模型没审成，说不清严重程度，按警告处理",
    })


def _broadcast_reviewer(config: dict[str, Any]) -> AutoReviewer | None:
    """按配置造 B11 的审查客户端。**没配 / 没开 / 缺东西都返回 None**。

    复用 ``[agent_deskmate.auto_review]`` 那一整节——同一个模型端点、
    同一份 key、同一个开关。不另起一节的理由：那是两个开关管同一件事，
    用户开了 B9 以为 B11 也跟着开（或反过来），而面板要多解释一遍。

    返回 None 时 B11 这条路整个不存在，播报照旧——**这就是 fail-open**。
    """
    return _reviewer_from_config(config)


def _facts_for_hit(hit: RuleHit) -> str:
    """给模型的「目标本地事实」（B10 第 3 类输入）。复用审批那一份。

    刻意不自己写第二套：``approval.local_facts_for`` 已经只做四件事
    （存在 / 文件或目录 / 多大 / 在不在工作目录内），且**不看内容**。
    再写一份就等于给"给模型看什么"开第二个口子。
    """
    record = SimpleNamespace(request=SimpleNamespace(
        full_command=hit.command or "", working_directory=hit.working_directory or ""))
    try:
        facts = local_facts_for(record)
        if hit.dry_run:
            facts = (facts + "；" if facts else "") + "执行方式：Git clean dry-run，只预览，不删除"
        return facts
    except Exception as exc:            # noqa: BLE001 —— 事实说不清就别给
        return f"（本地事实取不到：{type(exc).__name__}）"


def _lanlan_of(ctx: dict[str, None] | None) -> str | None:
    """从宿主注入的 ``_ctx`` 里取当前角色名。取不到就 None。

    宿主给**每个**入口都注入 ``_ctx``（``entry_runtime._HOST_INJECTED_ARG``），
    ``lanlan_name`` 是其中一个字段。timer 入口原来写 ``**_`` 把它整个吞了，
    于是「在等你」面板建的时候不知道自己是绑在谁身上的——见
    ``_sync_waiting_view`` 里 ``target_lanlan`` 那段（2026-11-28 I 条）。

    **None 是合法值**：SDK 那侧的默认行为就是"用当下的 current_lanlan"，
    拿不到名字时不传就好，不猜。
    """
    if not isinstance(ctx, dict):
        return None
    name = ctx.get("lanlan_name")
    text = str(name or "").strip()
    return text or None


def _mine_roots(config: dict[str, Any]) -> list[Path]:
    """读用户声明的"这些目录里的会话是我自己开的"（``[agent_deskmate.mine].roots``）。

    这是**用户给的事实**，不是插件的猜测，所以它可以当归因依据（决策记录 §2 逃生口）。
    没声明 → 空列表 → 一切按「发起者未知」处理。
    """
    mine = config.get("mine")
    raw = mine.get("roots") if isinstance(mine, dict) else None
    if not isinstance(raw, (list, tuple)):
        return []
    roots: list[Path] = []
    for item in raw:
        path = _expand(item)
        if path is not None:
            roots.append(path)
    return roots


# ── 只读诊断（scan_now） ────────────────────────────────────────────────────
# 这一整块刻意与常驻轮询的状态隔离，理由见 diagnose() 的文档字符串。
# 放在模块级而不是类方法里，是为了能在没有宿主 ctx 的情况下单测。

def _scan_transcript_tail(projects_dir: Path, count: int) -> list[UnifiedEvent]:
    """只读扫一遍**最新**转录文件的尾部。

    只看最新一个文件：常驻轮询按 mtime 扫多个文件，但诊断要的是"刚才发生了什么"，
    那永远在最新的文件里。全扫多个文件既慢又没必要。
    """
    files = iter_transcript_files(projects_dir)
    if not files:
        return []
    newest = files[0]
    size = newest.stat().st_size
    offset = max(0, size - TRANSCRIPT_TAIL_BYTES)
    events, _ = read_new_transcript_events(newest, offset)
    # B8：诊断也要走同一条 cwd 线索，否则"预计播 N 条【严重】"
    # 与常驻轮询实际播的【警告】对不上——诊断自己就成了第二套判据。
    # 用一次性缓存（这一批内部沿用即可，跨批次不借）。
    return CwdCache().fill(events)[-count:]


def _scan_gateway_tail(db_path: Path, count: int) -> list[UnifiedEvent]:
    """按 rowid 回看最后 ``count`` 行（一次性，不动常驻水位）。"""
    watermark = current_watermark(db_path)
    events, _ = read_new_gateway_events(db_path, max(0, watermark - count), limit=count)
    return events[-count:]


def _hits_for_event(event: UnifiedEvent, mine_roots: list[Path] = ()) -> list[RuleHit]:
    """一个事件跑当前阶段所有规则。先归因，再判规则。

    删除类用完整命令判（summary 被截断，会漏掉长命令里的 rm）；
    失败类按真实状态码定严重度，不从 summary 文本反解析。
    ``source`` 把归因字段带进 RuleHit——不传就是「未知」，规则层绝不自己猜。
    """
    attributed = attribute(event, mine_roots=mine_roots)
    hits: list[RuleHit] = []

    if attributed.event == "tool_use":
        # MCP 下派与删除类互斥：MCP 工具没有 Bash 的 command 字段，
        # 删除规则本来就无从判起。先看下派，命中就不再判别的。
        if delegated_server(attributed.tool):
            hit = evaluate_delegation(attributed)
            if hit is not None:
                hits.append(hit)
        elif attributed.command:
            # 不确定性不再整条静音：删除段仍有可信目标就播，并标注不确定。
            # 自动放行侧由 parse_uncertainty 继续 fail-closed。
            analysis = analyze_command(
                attributed.command, attributed.working_directory)
            hits.extend(evaluate_delete_segments(
                attributed.command,
                agent=attributed.agent, session=attributed.session, ts=attributed.ts,
                source=attributed,
                analysis=analysis,
            ))

    elif attributed.event == "error":
        if attributed.source_type == "proxy_request_logs":
            hit = evaluate_failure(
                status_code=attributed.status_code,
                error_message=attributed.summary,
                agent=attributed.agent, session=attributed.session, ts=attributed.ts,
                source=attributed,
            )
        else:
            hit = evaluate_transcript_error(attributed)
        if hit is not None:
            hits.append(hit)

    return hits


def diagnose(config: dict[str, Any], *, log=None,
             per_source: int = SCAN_EVENT_COUNT) -> ScanNowReply:
    """读一遍观测源并跑规则，返回统计；**一次播报都不发送**。

    刻意不复用常驻轮询的三个状态（transcript offset、gateway rowid、合并器），
    复用会同时造成两个 bug：
      1) 把还没轮到的增量消费掉 → 3 秒后的 timer 看不到这些事件，**播报被吞**；
      2) 推进合并器的记账 → 同一条真播报反而被这次诊断**抑制**。
    所以这里自己读尾部，配一个一次性的合并器估算"会播几条"。

    因此 ``broadcasts`` 的语义是"这批事件若是新鲜的，会播几条"——
    它不知道常驻轮询已经播过什么，所以刚刚播过的同类事件这里可能仍计 1。
    这是有意的取舍：诊断宁可多说一条，也不能让宿主少播一条。
    """
    section = _watch_section(config)
    events: list[UnifiedEvent] = []
    sources: dict[str, str] = {}

    projects_dir = _expand(section.get("claude_projects_dir"))
    if projects_dir is not None and projects_dir.is_dir():
        events.extend(_scan_transcript_tail(projects_dir, per_source))
        sources["claude_code_transcript"] = str(projects_dir)
    else:
        sources["claude_code_transcript"] = "未配置或目录不存在"

    db_path = _expand(section.get("cc_switch_db"))
    if db_path is not None and db_path.is_file():
        events.extend(_scan_gateway_tail(db_path, per_source))
        sources["gateway_metadata"] = str(db_path)
    else:
        sources["gateway_metadata"] = "未配置或文件不存在"

    mine_roots = _mine_roots(config)
    coalescer = Coalescer(window_seconds=_to_number(config.get("coalesce_seconds"), 60.0))
    hits: list[RuleHit] = []
    broadcasts = 0
    samples: list[str] = []
    for event in events:
        for hit in _hits_for_event(event, mine_roots):
            hits.append(hit)
            if coalescer.offer(hit) is None:
                continue  # 一次性合并器：同键在窗口内只算一条
            broadcasts += 1
            if len(samples) < SCAN_SAMPLE_LIMIT:
                samples.append(render_text(hit))

    counts: dict[str, int] = {}
    for hit in hits:
        counts[hit.rule] = counts.get(hit.rule, 0) + 1
    top_rules = [
        {"rule": rule, "count": count}
        for rule, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]

    if log is not None:
        log.info("scan_now：事件 {} 条，命中 {} 条，预计播报 {} 条，来源 {}",
                 len(events), len(hits), broadcasts, sources)
    return ScanNowReply(
        events_read=len(events),
        hits=len(hits),
        broadcasts=broadcasts,
        top_rules=top_rules,
        samples=samples,
        sources=sources,
    )


@neko_plugin
class AgentDeskmatePlugin(NekoPluginBase):

    def __init__(self, ctx):
        super().__init__(ctx)
        self.file_logger = self.enable_file_logging(log_level="INFO")
        self.logger = self.file_logger
        self._started_at: float | None = None
        self._watch_lock = asyncio.Lock()
        self._watch_paths: dict[str, str] | None = None
        self._transcript_adapter: ClaudeCodeAdapter | None = None
        self._gateway_adapter: GatewayAdapter | None = None
        self._broadcaster: Broadcaster | None = None
        self._approval: ApprovalGateway | None = None
        self._input_guard: InputControlGuard | None = None
        self._input_guard_store: InputControlStore | None = None
        self._security_alerts: SecurityAlertManager | None = None
        # 「在等你」常驻面板（0.6.25）。``_waiting_signature`` 记上一次刷新的内容指纹，
        # 没变就不动——年龄每秒在变，跟着刷就是每秒一次 host 投递。
        # ``_waiting_view_id`` 是当前那个视图的 id；None 表示没有。
        self._waiting_signature: tuple | None = None
        self._waiting_view_id: str | None = None
        # 纯展示层关闭 / 忽视；不写 tracker、不抑制通知，插件重载即清空。
        self._hub_dismissals: dict[tuple[str, str], HubDismissal] = {}
        self._hub_card_open: dict[tuple[str, str], bool] = {}
        # 最近几条通知，喂 AgentHUD 任务卡的"最近发生"那一块。
        # **只存 Notice**（detail 本来就是类别级、不含命令行），不存命令原文。
        self._recent_notices: deque = deque(maxlen=5)
        # 带会话键的最近通知：Hub「最近发生」按会话去重，每个会话只留
        # 最新一条，全局再限制 5 条，避免同一会话的完成播报刷满列表。
        self._recent_notice_records: deque[tuple[tuple[str, str], str]] = deque(
            maxlen=20)
        self._last_auto_allow_notice_at = 0.0
        # 「在等你」面板的总开关。**在 _poll_once 里刷新而不是 approval_tick
        # 里读**：approval_tick 是 1 秒一轮，每轮 dump 一次配置会把
        # ``_plugin_config()`` 的调用率翻三倍，而这个开关几年才动一次，
        # 3 秒延迟没有可感知的影响。
        self._waiting_view_on: bool = True
        # 「在等你」面板上一次**提交失败**的时刻（``approval_tick`` 的 now）。
        # 0 = 没失败过。见 ``_sync_waiting_view`` 里那道限流重试。
        self._waiting_failed_at: float = 0.0
        # 「在等你」那张视图**绑在哪个角色上**。create_view 按创建那一刻的
        # current_lanlan 绑定，而 get_view 不传 target_lanlan 时用的是当下的
        # 那个——中途换角色就会更新到别人身上。所以创建时记下来，
        # 之后每次 get_view 都带它（2026-11-28 I 条）。
        self._waiting_lanlan: str | None = None
        # 视图探针的开发开关缓存。None = 还没读过（第一次用的时候读一次）。
        # **刻意不做热刷新**：这个开关几年才动一次，而它只在真机验证那几分钟
        # 里开着；为了它每轮 dump 一次配置不值得。改完重载即可。
        self._probe_on: bool | None = None
        self._hint_logged = False
        # 5b：模型建议客户端 + 跑它的线程池。advisor 为 None 表示零 key 默认态。
        self._advisor: ModelAdvisor | None = None
        self._advice_pool: ThreadPoolExecutor | None = None
        # B11 播报复审与卡片建议/解释分开 worker：一批格式重试不能堵住审批卡。
        self._review_pool: ThreadPoolExecutor | None = None
        # **观测层的可变状态集中在这里创建**（B 批回归：曾把 _source_state
        # 只写在 on_config_change 里，于是每次重载后第一轮 poll 就
        # AttributeError，播报全停）。新加一个字段只许改这一个方法。
        self._reset_watch_state()

    def _persist_pending_completions(self) -> None:
        """重载/改配置前暂存尚未播出的完成确认，避免 30 秒窗口被重置吞掉。"""
        tracker = getattr(self, "_tracker", None)
        if tracker is None:
            return
        try:
            items = tracker.pending_completions()
            atomic_write_json(
                self.data_path(PENDING_COMPLETIONS_FILENAME),
                {"version": 1, "items": items},
            )
        except Exception as exc:  # noqa: BLE001 —— 暂存失败不能阻断关闭/重载
            self.logger.warning("暂存待完成播报失败（{}）", type(exc).__name__)

    def _restore_pending_completions(self, config: dict[str, Any]) -> None:
        """启动后恢复安全完成摘要；转录已更新则放弃，避免补播过时结论。"""
        try:
            path = self.data_path(PENDING_COMPLETIONS_FILENAME)
            if not path.exists():
                return
            payload = json.loads(path.read_text(encoding="utf-8"))
            items = payload.get("items", []) if isinstance(payload, dict) else []
            if not isinstance(items, list):
                items = []
            if not items:
                return
        except (OSError, ValueError, AttributeError) as exc:
            self.logger.warning("读取待完成播报暂存失败（{}）", type(exc).__name__)
            return

        projects_dir = _expand(_watch_section(config).get("claude_projects_dir"))
        mtimes: dict[str, float] = {}
        if projects_dir is not None and projects_dir.is_dir():
            try:
                mtimes = {item.stem: item.stat().st_mtime
                          for item in iter_transcript_files(projects_dir)}
            except OSError as exc:
                self.logger.warning("核对转录时间失败（{}），本轮不恢复完成播报",
                                    type(exc).__name__)
                mtimes = {}
        now = time.time()
        restored = 0
        for record in items:
            if not isinstance(record, dict) or record.get("agent") != "claude-code":
                continue
            try:
                due_at = float(record["due_at"])
                session = str(record["session"])
            except (KeyError, TypeError, ValueError):
                continue
            if now - due_at > 600 or due_at > now + 60:
                continue
            mtime = mtimes.get(session)
            if mtime is None or mtime > due_at + 5:
                continue
            if self._tracker.restore_completion(record):
                restored += 1
        # 无论恢复还是放弃，清空暂存，避免下次启动重复补播。
        try:
            atomic_write_json(path, {"version": 1, "items": []})
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("清理待完成播报暂存失败（{}）", type(exc).__name__)
        if restored:
            self.logger.info("已恢复 {} 条重载前的完成确认", restored)

    def _reset_watch_state(self) -> None:
        """观测层的可变状态归零。``__init__`` 与配置变更都走这里。

        **必须在 ``__init__`` 里就调**：watch_tick 是 3 秒 timer，
        它不等配置变更就可能跑第一轮。少建一个字段的后果不是
        "某个功能没有"，而是那一轮整个抛异常、播报全停——
        而这种故障在日志里只是一行 AttributeError，极容易被忽略。
        """
        # 压在合并器手里的通知：重载/改配置时会被丢掉。**必须留一行**——
        # 这个项目的硬规矩是"一条都不许丢"，而这里是唯一一个会丢的地方
        # （跨批次合并的代价）。不记这一行，用户少了通知却查不到原因。
        held = getattr(self, "_merger", None)
        if held is not None and len(held):
            self.logger.warning(
                "重载时丢弃 {} 条压在合并窗口里的通知（最晚晚 {}s，"
                "跨批次合并的代价）", len(held), self._merge_window)
        pending_events = getattr(self, "_event_outbox", None)
        if pending_events:
            self.logger.warning(
                "重载时有 %d 个观测事件尚未完成播报入队，将随适配器重置丢弃",
                len(pending_events))
        # B11：在飞的一批审查。**它回来的结论没人接了**——queue 和 future
        # 都要重建。必须留一行：用户少看到几条播报，而这里是她唯一能查到
        # 原因的地方。方向上是 fail-closed（丢了），但范围只有 warn/notice，
        # 且窗口只有一次审查的时间（最坏 8 秒）。
        in_flight = getattr(self, "_review_future", None)
        if in_flight is not None and not in_flight.done():
            self.logger.warning(
                "重载时有一批 {} 条播报正在审查，其结论将无人接收"
                "（那几条不会补播）", len(getattr(self, "_review_queue", ()) or ()))
        self._watch_paths = None
        self._transcript_adapter = None
        self._gateway_adapter = None
        # Codex 的 rollout tail（2026-11-29 D 批）。**只覆盖三角色**——
        # `waiting` 拿不到，审批事件只在 app-server / stdin 中继里，rollout 不落。
        self._codex_adapter = None
        # opencode 的本地 SQLite（2026-11-29 F 批）。**第四源**，同样只读：
        # 库里的 credential / account 两张表是本机实测的明文凭据，适配器
        # 连那两张表都不进 SQL（隐私白名单由投毒测试钉着）。
        self._opencode_adapter = None
        self._broadcaster = None
        # B4：各观测源上一次报错的时间，用于限频（见 ``_poll_source``）。
        self._source_error_at: dict[str, float] = {}
        # B6：各观测源的真实就绪状态（见 ``_adapter_status``）。
        self._source_state: dict[str, str] = {}
        # C 批 §三：进度/出错状态机。**建在这里而不是 _ensure_watchers**：
        # 后者开头有 `if self._broadcaster is not None: return` 的缓存早退，
        # 塞在它后半段的初始化会被缓存路径整条绕过，第一次 poll 就 AttributeError。
        self._tracker = ProgressTracker()
        self._tracker_cfg: TrackerConfig | None = None
        # 最终回复只在内存中短暂停留；重载 / 配置变更全部丢弃。
        self._final_reply_manager = FinalReplyManager(self.logger)
        # SessionEnd 来自 HTTP handler 线程；只在 poll 线程排空，避免跨线程改状态机。
        self._session_end_queue: queue.SimpleQueue = queue.SimpleQueue()
        # Stop 来自 HTTP handler 线程；同样只在 poll 线程排空，避免跨线程改状态机。
        self._stop_queue: queue.SimpleQueue = queue.SimpleQueue()
        # Uncommitted source batches stay cached while the global reorder buffer
        # holds any of their events; polling them again would only duplicate work.
        self._pending_source_batches: dict[str, PollBatch] = {}
        self._event_order: EventOrderBuffer | None = None
        # 本轮没发完的推送。**这个字段修的是一个已发布 bug**：0.3.2 在
        # 条数上限处直接 `return`，而适配器的 offset 在那之前已经推进过了，
        # 于是日志写"余下留待下一轮"、实际那条通知永久消失。
        # 规则层丢的就是一条删除播报——不可接受。
        self._pending_pushes: list[Callable[[], str]] = []
        # 水位事务性：事件 ID → 已喂状态机 / 输出已完成；outbox 最多保留
        # 一个被 pending 硬顶挡住的候选事件，重放时先续发，不重复喂 tracker。
        self._event_ledger: OrderedDict[str, int] = OrderedDict()
        self._event_outbox: dict[str, dict[str, Any]] = {}
        # P1c(b)：同目录通知的跨批次合并器。**建在这里**而不是 _ensure_watchers，
        # 理由同 _tracker——那条路有缓存早退，会被整条绕过。
        # 压在它手里的通知最晚晚一个窗口（默认 20s）发出；重载时会丢掉，
        # 见 _reset_watch_state 里那条 warning。
        self._merger = NoticeMerger()
        self._merge_window = NOTICE_MERGE_SECONDS
        # P1c：闸门自己造成的失败登记簿。**建在这里**而不是 _ensure_watchers，
        # 理由同 _tracker——那条路有缓存早退，会被整条绕过。
        # 审批网关起不起来都不影响它（起不来时这本簿子永远是空的，
        # 等于"没有自伤失败"，正是没有审批时的正确表现）。
        self._gated = GatedFailureLog()
        # P1b：已经"释放"过的审批 request_id → 首次见到它的时刻。
        # 同一张卡只释放一次（snapshot 会留着已了结记录一小时）。
        # 审批网关起不起来都不影响它（起不来时这本账永远是空的）。
        self._gate_released: dict[str, float] = {}

        # ── B11：播报压制审查的状态 ──────────────────────────────────────
        # 三个容器分工是刻意的：
        #   _review_queue      本轮排队等送审的命中
        #   _review_future     正在飞的那一批（None = 闲着）
        #   _review_survivors  审查说"要播"的，等下一轮 tick 取走
        # **survivors 用 Queue 不用 list**：它由线程池写、tick 读，
        # 而 list 的 append/extend 虽然在 GIL 下不会撕裂，读的时候
        # 可能只看到一半——那会让一条播报凭空消失，而这种故障在日志里
        # 什么都不留。Queue 的锁是显式的。
        self._review_queue: list[RuleHit] = []
        self._review_future: Future | None = None
        self._review_survivors: queue.SimpleQueue = queue.SimpleQueue()
        # 三个计数器只进日志与面板，用来回答"这东西花了多少 key"。
        self._review_submitted = 0
        self._review_suppressed = 0
        self._review_failed = 0
        # 实际问模型的遍数。**单独一个计数器**：它高说明模型在格式上很挣扎，
        # 是该换模型还是该简化 prompt 的直接依据；混在 failed 里看不出来。
        self._review_attempts = 0
        # B11 压掉了什么的**痕迹**。计数器只说"压掉几条"，不说压掉了什么——
        # 2026-11-26 真机：用户打开「日志」页看到"还没有记录。"，
        # 而插件刚刚静默吞了两条删除播报。压的时候静默是对的，
        # 静默到无迹可查就是另一回事了。
        # ``deque(maxlen=…)`` 自带淘汰，``append`` 原子，工作线程直接写不用加锁。
        self._review_log: deque[dict[str, Any]] = deque(maxlen=REVIEW_LOG_LIMIT)
        # 恢复/重载不继承旧播报队列与 Hub 流水，避免打开瞬间集中释放。
        self._recent_notices.clear()
        records = getattr(self, "_recent_notice_records", None)
        if records is not None:
            records.clear()
        self._last_auto_allow_notice_at = 0.0
        self._waiting_signature = None
        self._waiting_failed_at = 0.0
        getattr(self, "_hub_card_open", {}).clear()

    # ── 生命周期 ───────────────────────────────────────────────────────────
    # startup 用 async def、shutdown 用 def，刻意对齐官方 memo_reminder 的写法：
    # 真机（Steam 版）日志里见过官方 app_launcher 报
    #   TypeError: object Ok can't be used in 'await' expression
    # 而它的 lifecycle 是同步 def 返回 Ok。本机源码树与 Steam 版不同版本，
    # 无法读 Steam 的 host（mypyc 编译成 .pyd），所以按最接近的样板对齐，
    # 剩下的靠真机验收确认。

    @lifecycle(id="startup")
    async def on_startup(self, **_):
        # 宿主复用插件实例时，不继承上一轮关闭前的积压任务与 Hub 流水。
        self._reset_watch_state()
        self._started_at = time.time()
        build = await asyncio.to_thread(code_fingerprint, self.plugin_dir)
        self.logger.info(
            "同桌猫启动 plugin_id={} source={} stage={} 代码={}",
            self.plugin_id, SOURCE, STAGE, build,
        )
        config = await self._plugin_config()
        self._last_config = config
        self._log_first_run_hint(config)
        self._start_approval_service(config)
        # B12 P0-3：「怎么关」那一行必须等审批服务建起来之后才打——
        # 它读 _approval.reviewer_connected()，早一步调就是死代码。
        self._log_auto_allow_setting_line()
        return Ok({
            "status": "running",
            "plugin_id": self.plugin_id,
            "source": SOURCE,
            "stage": STAGE,
        })

    def _on_agent_session_end(self, agent: str, session: str, reason: str) -> None:
        if getattr(self, "_input_guard", None) is not None:
            self._input_guard.session_end(agent, session, reason)
        self._session_end_queue.put((agent, session, reason, time.time()))

    def _start_approval_service(self, config: dict[str, Any]) -> None:
        """起审批 HTTP 服务（M0-lite-5 / 5a 门控）。

        刻意**不用 asyncio 任务**：AGENTS.md 说 startup 返回时它创建的任务会被
        取消，而审批要活到用户点按钮那一刻。守护线程不受影响。
        端口绑不上只让审批中继不可用，观测与播报照常跑。

        ``api_key`` 只用来判断"有没有 key"，**不落日志、不进卡片、不给模型**。
        """
        # 5b：模型建议客户端。零 key（默认）时它是配好的但 enabled=False，
        # 卡片建议块走降级文案，不会有人去调模型。
        self._advisor = _advisor_from_config(config)
        if self._advice_pool is None:
            # 有界并发：多张审批卡不能互相排到模型建议后面。
            # 放线程池是因为它是阻塞 IO，不能卡住审批 timer。
            self._advice_pool = ThreadPoolExecutor(
                max_workers=4, thread_name_prefix="deskmate-advice")
        if self._review_pool is None:
            self._review_pool = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="deskmate-review")
        section = _approval_section(config)
        port = int(_to_number(section.get("port"), HOOKS_DEFAULT_PORT))
        timeout = _to_number(section.get("timeout_mark_expired"), DEFAULT_TIMEOUT_SECONDS)
        retention = _to_number(section.get("retention_seconds"), DEFAULT_RETENTION_SECONDS)
        auto_decide = str(section.get("auto_decide") or AUTO_OFF).strip().lower()
        if auto_decide not in (AUTO_OFF, AUTO_LOW_RISK_ONLY):
            self.logger.warning(
                "approval.auto_decide 取值不明（{}），按 off 处理", auto_decide,
            )
            auto_decide = AUTO_OFF
        input_enabled, input_timeout, input_lease = _input_guard_settings(config)
        self._input_guard_store = InputControlStore(
            self.data_path("input-control.json"))
        if self._input_guard_store.load_error:
            self.logger.warning("输入防护事件快照读取失败（{}），已保留损坏文件副本",
                                self._input_guard_store.load_error)
        self._input_guard = InputControlGuard(
            self._input_guard_store,
            enabled=input_enabled,
            timeout_seconds=input_timeout,
            active_lease_seconds=input_lease,
            audit_callback=lambda **fields: (
                self._approval._record_input_control_audit(**fields)  # noqa: SLF001
                if self._approval is not None else None
            ),
        )
        security_alert_store = SecurityAlertStore(
            self.data_path("security-alerts.json"))
        if security_alert_store.load_error:
            self.logger.warning(
                "安全告警快照读取失败（%s）", security_alert_store.load_error)
        self._security_alerts = SecurityAlertManager(
            security_alert_store,
            audit_callback=lambda **fields: (
                self._approval._record_input_control_audit(**fields)  # noqa: SLF001
                if self._approval is not None else None
            ),
        )
        self._approval = ApprovalGateway(
            self.logger,
            port=port,
            relay_token=ensure_relay_token(self.data_path()),
            session_end_handler=self._on_agent_session_end,
            stop_handler=lambda agent, session, status, tasks, crons: self._stop_queue.put(
                (agent, session, status, tasks, crons, time.time())),
            input_guard=self._input_guard,
            security_alerts=self._security_alerts,
            timeout_seconds=max(1.0, timeout),
            retention_seconds=max(60.0, retention),
            ai_judgement=_to_bool(section.get("ai_judgement"), False),
            auto_decide=auto_decide,
            auto_decide_max_severity=str(
                section.get("auto_decide_max_severity") or "notice").strip().lower(),
            has_api_key=bool(self._advisor.api_key),
            audit_path=self.data_path("audit.jsonl"),
            authorization_path=self.data_path("authorization.json"),
            warning_counts_path=self.data_path(COUNTS_FILENAME),
            # **建议层的可用性单独传**（规格 Q4）：它跟 L2 的判断后端是两件事。
            # 曾经这里传的是"judge 在不在"，而 judge 恒为 None，于是模型建议
            # 明明在工作，启动行一直显示「生效=建议否」。
            advice_backend_ready=self._advisor.configured(),
            # B9 自动审查档。默认 None（没配 / 没签字都不接）。
            reviewer=_reviewer_from_config(config),
        )
        if _REVIEWER_GAP[0]:
            self.logger.warning(
                "自动审查档已配置但不可用（{}），该档不生效", _REVIEWER_GAP[0],
            )
        if not self._approval.start():
            self._approval = None
            return
        self._check_installed_hook_port(port)
        self._check_input_guard_hook(port)
        self._check_codex_relay()
        if timeout >= HOOK_TIMEOUT_SECONDS:
            self.logger.error(
                "approval.timeout_mark_expired={}s 不小于 hooks.json 的 hook 超时 {}s，"
                "我们还没到期宿主就先断开了，pending 会永远等不到标记",
                timeout, HOOK_TIMEOUT_SECONDS,
            )

    def _check_installed_hook_port(self, port: int) -> None:
        """启动自检：已装进 Claude Code settings 的那条 hook 还好不好用。

        判定**不在这个方法里**——在 ``hookhealth.classify_hook`` /
        ``refine_with_relay``。这里是它的一个消费者（另一个是设置面板）。
        两处各写一遍就是两套判据，诊断自己就成了第二套判据
        （B8 同类缺陷：诊断与常驻轮询对不上）。

        本方法保留启动时才有的**副作用**：中继副本过期就自动重写。
        面板是只读消费者，不修，只报告。
        """
        target = settings_path()
        installed = installed_hook(target, self.data_path())
        health = classify_hook(installed, target=target, expected_port=port)
        health = refine_with_relay(
            health, script=installed.get("script") if installed else None,
            plugin_dir=self.plugin_dir,
        )
        end_installed = installed_hook(
            target, self.data_path(), event=SESSION_END_EVENT_NAME)
        end_health = classify_session_end_hook(
            end_installed, target=target, expected_port=port)
        if end_health.state != hookhealth.OK:
            getattr(self.logger, end_health.log_method)(
                end_health.log_message, *end_health.log_args)

        stop_installed = installed_hook(
            target, self.data_path(), event=STOP_EVENT_NAME)
        stop_health = hookhealth.classify_stop_hook(
            stop_installed, target=target, expected_port=port)
        if stop_health.state != hookhealth.OK:
            getattr(self.logger, stop_health.log_method)(
                stop_health.log_message, *stop_health.log_args)

        # 过期：启动时自动修（这是启动自检的传统行为），修不好才报错。
        if health.state == hookhealth.OUTDATED:
            source = source_relay_path(self.plugin_dir)
            script = (installed or {}).get("script")
            ok, why = sync_relay(source, script)
            if not ok:
                self.logger.error(
                    "审批中继副本与插件里的版本不一致，且重写失败：{}。"
                    "请调一次 hook_install 入口重写这条 hook", why,
                )
                return
            self.logger.warning(
                "审批中继副本（{}）与插件里的版本不一致，已自动重写。"
                "这条 hook 指向的就是它，所以下一次权限请求起就用上新版；"
                "若重写一直不成功，请调一次 hook_install 入口", script,
            )
            return

        # 用方法名而不是数字级别：测试桩的 logger 只有 info/warning/error。
        getattr(self.logger, health.log_method)(
            health.log_message, *health.log_args)

    def _check_input_guard_hook(self, port: int) -> None:
        """A2619 hook health; never calls an unknown version connected."""

        target = settings_path()
        installed = installed_hook(
            target, self.data_path(), event=PRE_TOOL_EVENT_NAME)
        skill_installed = installed_hook(
            target, self.data_path(), event=PRE_SKILL_EVENT_NAME)
        script = (installed or {}).get("script")
        current: bool | None = None
        if script:
            current = (
                relay_matches(
                    self.plugin_dir / INPUT_GUARD_SCRIPT_NAME, script)
                and relay_matches(
                    self.plugin_dir / INPUT_GUARD_POLICY_NAME,
                    Path(script).with_name(INPUT_GUARD_POLICY_NAME))
                and relay_matches(
                    self.plugin_dir / SECURITY_ALERT_SCRIPT_NAME,
                    Path(script).with_name(SECURITY_ALERT_SCRIPT_NAME))
            )
        health = classify_input_guard_hook(
            installed,
            target=str(target),
            expected_port=port,
            version_supported=input_guard_version_supported(claude_code_version()),
            script_current=current,
            skill_installed=skill_installed,
            require_skill=True,
        )
        if installed is not None and health.state in {OUTDATED, SCRIPT_MISSING}:
            ok, why = sync_input_guard(self.plugin_dir, self.data_path())
            if ok:
                current = (
                    relay_matches(
                        self.plugin_dir / INPUT_GUARD_SCRIPT_NAME, script)
                    and relay_matches(
                        self.plugin_dir / INPUT_GUARD_POLICY_NAME,
                        Path(script).with_name(INPUT_GUARD_POLICY_NAME))
                    and relay_matches(
                        self.plugin_dir / SECURITY_ALERT_SCRIPT_NAME,
                        Path(script).with_name(SECURITY_ALERT_SCRIPT_NAME))
                )
                health = classify_input_guard_hook(
                    installed,
                    target=str(target),
                    expected_port=port,
                    version_supported=input_guard_version_supported(claude_code_version()),
                    script_current=current,
                    skill_installed=skill_installed,
                    require_skill=True,
                )
                if health.state == "ok":
                    self.logger.warning("输入防护中继与检测器副本已自动修复（{}）", script)
            else:
                self.logger.error("输入防护中继与检测器副本修复失败：{}", why)
        if health.state != "ok":
            getattr(self.logger, health.log_method)(
                health.log_message, *health.log_args)

    def _check_codex_relay(self) -> None:
        """启动自检 · Codex 那条中继：副本在不在、过不过期。

        **为什么单独一个方法而不并进 ``_check_installed_hook_port``**：
        那边判的是 Claude Code 的 `settings.json`，用的是 `hookhealth.classify_hook`
        那一整套判据；Codex 这边只有一件事——「`~/.codex/hooks.json` 里写着的那份
        中继脚本还在不在、是不是当前版本」。两件事的判据不同，合成一个方法
        就是两套判据共用一个名字（B8 同类缺陷）。

        **为什么必须在启动时修**：数据目录里的中继副本不会自己更新。
        插件升级改了中继协议、而 codex 的 hook 还指向旧副本时，症状是
        「Codex 那边什么都不弹」——而 `~/.codex/hooks.json` 是用户全局配置，
        我们看不见它坏了。所以每次启动都对一次，坏了当场重写 + 告警。

        **hooks.json 不存在就什么都不做**：没配 codex 观测源是本机的常态，
        不该为一个不存在的配置刷日志。
        """
        try:
            config = codex_hooks_path()
        except OSError as exc:
            self.logger.warning("读不到 Codex 的 hooks 配置路径（{}）：{}",
                                type(exc).__name__, exc)
            return
        if not config.is_file():
            return
        try:
            referenced = codex_relay_script(config)
        except (OSError, ValueError) as exc:
            # 解析不出路径 ≠ 没装。**不许静默**：那是用户装了但装歪了，
            # 而他看到的症状同样是"Codex 那边什么都不弹"。
            self.logger.warning(
                "Codex 的 hooks 配置（{}）解析不出中继脚本路径（{}）：{}。"
                "同桌猫对 Codex 的审批不会生效", config, type(exc).__name__, exc)
            return
        if referenced is None:
            self.logger.info(
                "Codex 的 hooks 配置（{}）里没有同桌猫的审批中继，跳过", config)
            return
        sources = [(self.plugin_dir / name, referenced.with_name(name))
                   for name in (CODEX_RELAY_SCRIPT_NAME, CC_RELAY_SCRIPT_NAME)]
        for source, _target in sources:
            if not source.is_file():
                self.logger.error(
                    "Codex 审批中继的源码不在插件目录里（{}），无法同步", source)
                return
        try:
            for source, target in sources:
                stale = not relay_matches(source, target)
                ok, why = sync_relay(source, target)
                if not ok:
                    self.logger.error(
                        "Codex 审批中继副本写不进 {}：{}。Codex 的审批请求会全部落空",
                        target, why)
                    return
                if stale:
                    self.logger.warning(
                        "Codex 审批中继副本（{}）与插件里的版本不一致，已自动重写。"
                        "codex 的 hook 指向的就是它，所以下一次审批起就用上新版",
                        target)
        except OSError as exc:
            self.logger.error(
                "同步 Codex 审批中继失败（{}）：{}", type(exc).__name__, exc)
            return

    def _log_first_run_hint(self, config: dict[str, Any]) -> None:
        """首启引导：没声明 mine roots 就在日志里提示一次。

        **只打日志，不播报**——这是配置建议，不是观测结果，按红线 1
        不能走 push_message 打扰用户。也不猜归因：提示只告诉用户
        "想显示『你自己开的』需要声明什么"，不替他声明。

        顺带把审批语义写在这里（规格 Q2：那段话从主卡上搬走了，搬到
        「这是什么」与首启提示两处）。**到期不等于拒绝**这句话必须有个
        地方说清楚，否则用户会以为"不点就是不同意"。
        """
        if not _mine_roots(config):
            self.logger.info(
                "提示：未配置 [agent_deskmate.mine] roots，删除类播报的主语将显示为"
                "「发起者未知」。想让它显示「你自己开的 claude-code」，在配置里声明"
                "你常开会话的目录（例如 roots = [\"D:\\\\demo\"]）。"
                "这是你自己给的事实，插件不猜；详见 config.example.toml。"
            )
        self.logger.info(
            "审批语义：允许后 Claude Code 继续这次调用；拒绝则中止这次调用"
            "（不会掐掉整个回合）。到期无人决定 = 视为未决定，由 Claude Code "
            "自己接手，插件不代你判断，也不把「一直没点」记成拒绝。"
            "卡片上点「这是什么」可以看到这段说明、会话与工作目录。"
        )
        self._log_codex_source_hint(config)
        # P2：「怎么关」**不在这里说**——搬到 _log_auto_allow_setting_line()，
        # 由 on_startup 在 _start_approval_service() 之后调。
        # 原来它就写在本方法里，而 on_startup 的顺序是"先 _log_first_run_hint、
        # 后 _start_approval_service"，于是 self._approval 恒为 None，
        # 那一行一次都没打印过（B12 P0-3）。死代码比没有代码更坏：
        # 它让人以为"怎么关"已经告诉过用户了。

    def _log_codex_source_hint(self, config: dict[str, Any]) -> None:
        """本机有 Codex 会话记录、但没配观测源时，提示一次。

        **为什么值得单独一句**：`codex_sessions_dir` 默认不生效
        （D 批的决定：没有配置就没有适配器，不在代码里硬编码兜底路径）。
        于是本机明明有 `~/.codex/sessions`、也装了 codex，三角色播报却一条都没有——
        而用户从界面上看到的只是"暂无数据源"，不知道差一行配置。

        **只打日志，不播报**（同 `_log_first_run_hint`：这是配置建议，
        按红线 1 不能走 push_message）。也**不自动开**：观测源要用户自己选，
        替他打开一个他没要的观测源，比不提示更糟。

        **只在目录里真有 rollout 时才说**：光有个空目录不说明用户在跑 codex。
        """
        watch = _watch_section(config)
        if str(watch.get("codex_sessions_dir") or "").strip():
            return                      # 配了（哪怕配错）——那不是本条提示的事
        default = Path(DEFAULT_SESSIONS_DIR.replace("~", str(Path.home())))
        try:
            if not default.is_dir() or not any(default.rglob("rollout-*.jsonl")):
                return
        except OSError:
            return                      # 读不了就不猜：本机装没装 codex 说不清
        self.logger.info(
            "提示：检测到本机有 Codex 会话记录（{}），但未配置 "
            "[agent_deskmate.watch] codex_sessions_dir，这一路暂时不观测。"
            "想看到 Codex 的动作/结果/轮次，在配置里加一行 "
            "codex_sessions_dir = \"~/.codex/sessions\"（详见 config.example.toml）。",
            default,
        )

    def _log_auto_allow_setting_line(self) -> None:
        """设置页常驻那一行的日志版：自动放行开着没有、怎么关（P2）。

        **必须由 on_startup 在 _start_approval_service() 之后调用**——
        它读 ``self._approval.reviewer_connected()``，而审批服务到那才建出来。
        单独拆一个方法，而不是调整那两句的相对顺序：顺序会被人无意改回去，
        方法名不会。

        **只打日志，不播报**（红线 1）：这是配置说明，不是观测结果。
        """
        if self._approval is None or not self._approval.reviewer_connected():
            return
        self.logger.info(
            "{}；要关掉，把配置里的自动审查档改回关闭即可"
            "（授权记录仍在，开关关着一样不动作）。",
            auto_allow_setting_line(enabled=True),
        )

    @lifecycle(id="shutdown")
    def on_shutdown(self, **_):
        self.logger.info("同桌猫关闭")
        self._persist_pending_completions()
        self._reset_watch_state()
        if self._approval is not None:
            self._approval.stop()
            self._approval = None
        review_pool = getattr(self, "_review_pool", None)
        if review_pool is not None:
            review_pool.shutdown(wait=True)
            self._review_pool = None
        if self._advice_pool is not None:
            # 建议调用最长 15s，等它跑完再收摊——硬关会留下半截 HTTP 请求。
            self._advice_pool.shutdown(wait=True)
            self._advice_pool = None
        self._advisor = None
        self._started_at = None
        return Ok({"status": "shutdown"})

    @lifecycle(id="config_change")
    def on_config_change(self, **_):
        """配置改了就让下一轮重新读路径与合并窗口，不等重启。

        **刻意不碰审批授权**：授权是用户在卡片上签过字的，不是配置项。
        配置变更自动恢复/修改授权，就等于插件能自己给自己授权——
        规格 §2 硬规则 2 明令禁止。真要撤授权，用户改配置关掉 L1/L2 即可
        （授权记录在手，开关关着，一样不动作）。
        """
        self._persist_pending_completions()
        # 观测层的可变状态全部归零，下一轮按新配置重建。
        # 审批授权**刻意不碰**：授权是用户在卡片上签过字的，不是配置项。
        # 配置变更自动恢复/修改授权，就等于插件能自己给自己授权——
        # 规格 §2 硬规则 2 明令禁止。真要撤授权，用户改配置关掉 L1/L2 即可
        # （授权记录在手，开关关着，一样不动作）。
        self._reset_watch_state()
        self.logger.info("配置已变更，观测适配器将在下一轮重建（审批授权不受影响）")
        return Ok({"status": "reloaded"})

    # ── 配置 ───────────────────────────────────────────────────────────────

    async def _plugin_config(self) -> dict[str, Any]:
        """读出 ``[agent_deskmate]`` **整节**。缺配置时返回空 dict，不猜默认值。

        刻意返回整节而不是只返回 ``watch`` 子表：``coalesce_seconds`` 在
        ``[agent_deskmate]`` 顶层（见 config.example.toml），不在 ``watch`` 里。
        旧代码只取 ``watch`` 子表后读 ``coalesce_seconds``，**永远读不到**，
        用户改这个键会被静默忽略——现在按文件里的真实层级读。
        """
        try:
            dumped = await self.config.dump(timeout=5.0)
        except Exception as exc:
            self.logger.warning("读取配置失败：{}", type(exc).__name__)
            return {}
        section = dumped.get("agent_deskmate")
        return section if isinstance(section, dict) else {}

    # ── 观测轮询（M0-lite-4 的常驻部分） ──────────────────────────────────

    def _ensure_watchers(self, config: dict[str, Any]) -> Broadcaster | None:
        """按当前配置建好适配器与播报器。配置没给路径就返回 None（不猜默认值）。"""
        if self._broadcaster is not None:
            return self._broadcaster

        section = _watch_section(config)
        projects_dir = _expand(section.get("claude_projects_dir"))
        db_path = _expand(section.get("cc_switch_db"))
        # Codex 的 rollout 根目录。**配了就用配的；没配就自己去发现。**
        #
        # 2026-11-30 改（用户反馈）：「他们不可能为此翻我自己都不知道的地方的」。
        # 原口径是"没有配置就没有适配器、要开的人自己加一行"——那要求用户
        # 先知道 `~/.codex/sessions` 在哪，而这个知识不该是门槛。
        #
        # 现在走发现层（`adapters/discovery.py` 的登记表）：**面板和装配用
        # 同一份表**，不会再出现"面板说看得见、装配说没配"。
        #
        # 当初反对兜底的两条理由，逐条再看：
        # ① "会让用户没想开 codex 的机器上多一个源"——不存在了，
        #    `observed_data_path` 有**存在性门槛**，目录不在就返回 None；
        # ② "测试会意外读到开发者的真数据"——那是测试隔离问题，
        #    现在测试显式传 home（见 tests/test_discovery.py），
        #    不再靠"代码不兜底"来间接实现隔离。
        codex_dir = _expand(section.get("codex_sessions_dir"))             or observed_data_path("codex")
        transcript_ok = projects_dir is not None and projects_dir.is_dir()
        gateway_ok = db_path is not None and db_path.is_file()
        # **Codex 不算"两个观测源"之一**：它 absent 不代表插件没东西可看，
        # 所以不参与下面那个"两个都不可用就跳过"的判断——只在真配了时才建。
        codex_ok = codex_dir is not None and codex_dir.is_dir()
        # opencode 的本地 SQLite。与 codex 同口径：配了用配的，没配自己发现
        # （发现层有存在性门槛，没装就什么都不建）。
        opencode_db = _expand(section.get("opencode_db"))             or observed_data_path("opencode")
        opencode_ok = opencode_db is not None and opencode_db.is_file()
        if not transcript_ok and not gateway_ok and not codex_ok and not opencode_ok:
            self.logger.warning(
                "所有观测源都不可用（transcript={} gateway={} codex={} opencode={}），本轮跳过",
                projects_dir or "未配置", db_path or "未配置",
                codex_dir or "未配置", opencode_db or "未配置",
            )
            # 一个都配不了也要记状态：否则 status 永远显示"未启动"，
            # 而真实原因是没配路径（B6）。
            self._source_state["claude_code_transcript"] = (
                "path_missing" if projects_dir is not None else "unconfigured")
            self._source_state["gateway_metadata"] = (
                "path_missing" if db_path is not None else "unconfigured")
            self._source_state["codex_rollout"] = (
                "path_missing" if codex_dir is not None else "unconfigured")
            self._source_state["opencode_db"] = (
                "path_missing" if opencode_db is not None else "unconfigured")
            return None

        coalesce_seconds = _to_number(config.get("coalesce_seconds"), 60.0)
        # 路径配了但不存在时同样不建适配器——建了也只会 poll 出空，还误导日志。
        # **每一源各自记一份真实状态**（B6）：老实现 status 里写死 "ready"，
        # 用户看到 ready 就以为删除播报一定在，而适配器可能从没建起来。
        # 假状态比没有状态更糟——它让排查从正确的方向开始错起。
        self._transcript_adapter = ClaudeCodeAdapter(projects_dir) if transcript_ok else None
        self._source_state["claude_code_transcript"] = (
            "ready" if transcript_ok else
            ("path_missing" if projects_dir is not None else "unconfigured"))
        # B4：网关适配器**单独兜**。它的构造就要读库（取当前 rowid 水位），
        # 库被锁 / 表被改名 / WAL 缺 -shm 都会在这里抛。
        # 老实现没有这一层：GatewayAdapter 一抛，_ensure_watchers 整轮失败，
        # 转录适配器永远建不起来——**网关坏了，删了什么都不播**。
        self._gateway_adapter = None
        self._source_state["gateway_metadata"] = (
            "ready" if gateway_ok else
            ("path_missing" if db_path is not None else "unconfigured"))
        if gateway_ok:
            try:
                self._gateway_adapter = GatewayAdapter(db_path)
            except GatewayReadError as exc:
                self._source_state["gateway_metadata"] = "init_failed"
                self.logger.warning(
                    "网关观测源建不起来（{}），本轮起只有转录生效：{}",
                    type(exc).__name__, exc)
        # D 批：Codex 的 rollout tail。**第三源，单独兜**——和网关同一个理由：
        # 它建不起来不该让另两个源也塌。absent 是常态（本机没装 codex），
        # 所以只在真配了且目录存在时才建，否则记 unconfigured 但不告警。
        self._codex_adapter = None
        self._source_state["codex_rollout"] = (
            "ready" if codex_ok else
            ("path_missing" if codex_dir is not None else "unconfigured"))
        if codex_ok:
            try:
                self._codex_adapter = CodexAdapter(codex_dir, logger=self.logger)
            except OSError as exc:
                self._source_state["codex_rollout"] = "init_failed"
                self.logger.warning(
                    "Codex 观测源建不起来（{}），本轮起只有转录与网关生效：{}",
                    type(exc).__name__, exc)
        # opencode 的本地 SQLite。**第四源，单独兜**——和网关同一个理由：
        # 它建不起来不该让另三个源也塌。构造就要读库（取 rowid 水位 + 判版本），
        # 库被锁 / 表被改名 / 读撕裂都在这里抛。
        self._opencode_adapter = None
        self._source_state["opencode_db"] = (
            "ready" if opencode_ok else
            ("path_missing" if opencode_db is not None else "unconfigured"))
        if opencode_ok:
            try:
                self._opencode_adapter = OpenCodeAdapter(
                    opencode_db, logger=self.logger)
            except OpenCodeReadError as exc:
                self._source_state["opencode_db"] = "init_failed"
                self.logger.warning(
                    "opencode 观测源建不起来（{}），本轮起只有前三个源生效：{}",
                    type(exc).__name__, exc)
        self._broadcaster = Broadcaster(
            self.push_message, self.logger, source=SOURCE,
            coalescer=Coalescer(window_seconds=coalesce_seconds),
            log_commands=_to_bool(config.get("log_commands"), False),
            # 「让猫娘说一说」。默认关——见 Broadcaster.__init__ 的理由。
            speak=_to_bool(_approval_section(config).get("broadcast_speak"), False),
        )
        self.logger.info(
            "观测适配器就绪 transcript={} gateway={} codex={} opencode={} "
            "合并窗口={}s 播报方式={}",
            projects_dir, db_path, codex_dir or "未配置",
            opencode_db or "未配置", coalesce_seconds,
            "猫娘复述" if self._broadcaster.speak else "只出文字",
        )
        return self._broadcaster

    def _poll_source(self, name: str, adapter: Any) -> PollBatch:
        """轮询一个观测源，失败只降级**这一个**源（B4）。

        生产适配器返回 ``PollBatch``：读取时不推进最终水位，``commit()``
        由 ``_poll_once`` 在下游处理完成后调用。旧适配器/测试桩没有
        ``poll_batch`` 时才退回 ``poll()``，并用空 commit 保持兼容。
        """
        try:
            poll_batch = getattr(adapter, "poll_batch", None)
            if poll_batch is not None:
                return poll_batch()
            return PollBatch(list(adapter.poll()), lambda: None)
        except OSError as exc:
            now = time.monotonic()
            last = self._source_error_at.get(name, 0.0)
            if now - last >= SOURCE_ERROR_LOG_EVERY:
                self._source_error_at[name] = now
                self.logger.warning("{}观测源本轮读取失败（{}），已跳过：{}",
                                    name, type(exc).__name__, exc)
            return PollBatch([], lambda: None)
        except (GatewayReadError, OpenCodeReadError) as exc:
            now = time.monotonic()
            last = self._source_error_at.get(name, 0.0)
            if now - last >= SOURCE_ERROR_LOG_EVERY:
                self._source_error_at[name] = now
                self.logger.warning("{}观测源本轮读取失败（{}），已跳过：{}",
                                    name, type(exc).__name__, exc)
            return PollBatch([], lambda: None)

    def _sync_tracker_config(self, config: dict[str, Any]) -> None:
        """配置变了就换一个新 tracker。

        **换而不是改**：ProgressTracker 是纯函数层，没有 setter，也不该有——
        阈值属于 TrackerConfig 这个冻结值。换实例会丢掉在途状态
        （未回包、待确认失败），那是故意的：用户刚改的阈值不该被
        上一轮的旧计时继续支配。
        """
        cfg = _tracker_config(_tracker_section(config))
        if cfg == self._tracker_cfg:
            return
        self._tracker_cfg = cfg
        self._tracker = ProgressTracker(cfg)
        self.logger.info(
            "进度状态机阈值就绪 等待升级={:g}s 未回包={:g}s 回合静默={:g}s "
            "完成确认={:g}s 合并={:g}s 失败确认={:g}s",
            cfg.wait_escalate_seconds, cfg.unclosed_action_seconds,
            cfg.boundary_round_seconds, cfg.completion_quiet_seconds,
            cfg.fail_coalesce_seconds, cfg.failure_confirm_seconds)
        self._sync_merge_window(_tracker_section(config))

    def _sync_merge_window(self, section: dict[str, Any]) -> None:
        """同目录通知的跨批次合并窗口（P1c(b)）。

        **刻意不并进上面那行日志**：那一行是真机验收的"主通过信号"，
        任务包要求它一字不差。合并窗口单独一行，改配置时能看到用了哪套值。

        键和 ``fail_coalesce_seconds`` 是兄弟——一个是状态机内部的按会话去重，
        一个是播出层的按工作目录合并。放在同一节里，用户找得到。
        """
        window = _to_number(section.get("notice_merge_seconds"),
                            NOTICE_MERGE_SECONDS)
        if window == self._merge_window:
            return
        self._merge_window = window
        self._merger.set_window(window)
        if window <= 0:
            self.logger.info("同目录通知跨批合并已关闭（notice_merge_seconds=0）："
                             "通知当轮就发，不带「另有 N 个会话」")
        else:
            self.logger.info("同目录通知跨批合并窗口就绪 窗口={:g}s", window)

    def _final_reply_capture_enabled(self, config: dict[str, Any]) -> bool:
        """Read final text only when interpretation can actually be delivered."""
        if final_reply_mode(_tracker_section(config).get("final_reply_mode")) != MODE_INFO:
            return False
        if not _has_model_key(config):
            return False
        approval = getattr(self, "_approval", None)
        return (approval is not None
                and AUTH_SCOPE_FINAL_REPLY_CLOUD in approval.authorized_scopes())

    def _final_reply_completion_enabled(self, config: dict[str, Any]) -> bool:
        """完成摘要的独立同意开关；不改变附加解读的现有门控。"""
        section = _tracker_section(config)
        return (_to_bool(section.get("final_reply_completion"), False)
                and _to_bool(section.get("boundary_notify"), True)
                and self._final_reply_capture_enabled(config))

    def _feed_tracker(self, event: UnifiedEvent) -> list[Notice]:
        """一个事件 → 零或一条 Signal → 零或多条 Notice。

        ``signal_from_event`` 返回 None 是**正常分支**（占位消息、没有
        action_id 的 tool_use、没有判决的 error），不是错误。所以这里不记
        日志——按实测占比它才是多数，记一行就会把日志刷成噪音。

        P1c：闸门自己造成的失败照旧进 tracker（要闭环那个 action），
        但带上 ``self_inflicted``——tracker 会只闭环、不当成 Agent 的失败。
        **不在这里把事件整个丢掉**：那样 ``open_actions`` 里那个 action
        永远配不上 outcome，570 秒后变成一条「有一步没有回包」，
        用一个假警报换掉另一个假警报。
        """
        signal = signal_from_event(
            event, self_inflicted=self._is_gate_caused(event))
        if signal is None:
            return []
        return self._tracker.feed(signal)

    # ── P1c：闸门自己造成的失败 ───────────────────────────────────────────

    def _record_gate_stopped(self) -> None:
        """把「工具没跑成」的已了结审批记进自伤簿。

        数据源就是 ``approval.snapshot()``——和 ``_approval_blocked_sessions``
        同一份。刻意**不**在审批的各个了结点上打补丁：那里有五六处
        （用户点、L2 放行、到期、回填断开、关服务），漏一处的表现是
        "自伤抑制静默失效"，而这种失效在日志里什么都没有。
        轮询全扫 + ``record`` 幂等，是唯一不会漏的形状。

        代价是每 3 秒扫一遍已了结记录。记录数受 ``retention_seconds``
        限制（默认一小时），实测量级在几十条，扫一遍的成本可以忽略。
        """
        approval = self._approval
        if approval is None:
            return
        for row in approval.snapshot():
            if row.get("state") == "pending" or not row.get("tool_did_not_run"):
                continue
            self._gated.record(
                session=str(row.get("session_id") or ""),
                request_id=str(row.get("request_id") or ""),
                tool_use_id=str(row.get("tool_use_id") or ""),
                kind=str(row.get("tool_name") or ""),
            )

    def _is_gate_caused(self, event: UnifiedEvent) -> bool:
        """这个失败事件是插件自己的闸门造成的吗。

        只对 ``tool_result`` 且 ``is_error`` 问这个问题——其它事件问了
        也会被 ``Signal.__post_init__`` 拒收，不如一开始就不问。
        """
        if event.event != EVENT_TOOL_RESULT or event.is_error is not True:
            return False
        mode = self._gated.claim(
            session=event.session,
            tool_use_id=event.tool_use_id or "",
            degraded_window=GATED_DEGRADED_WINDOW_SECONDS)
        if mode == MODE_DEGRADED:
            # 降级路径每次都要留痕。静默的降级等于没有降级——真机上
            # 出了一次"该报的没报"，排查时唯一能依靠的就是这一行。
            # **在 Claude Code 上这是常态**（hook 负载不带 tool_use_id，
            # 证据链见 gated 模块 docstring），所以这一行不是异常信号，
            # 是"现在跑的是粗判"的常态标记。
            self.logger.info(
                "审批造成的失败按降级规则静音：会话 {} 拿不到 tool_use_id，"
                "只能按「会话 + {:g}s 窗口内首次」判，未做精确配对",
                event.session or "无", GATED_DEGRADED_WINDOW_SECONDS)
        return bool(mode)

    def _released_gate_sessions(
        self, still_blocked: set[tuple[str, str]]) -> set[tuple[str, str]]:
        """本轮「审批挂起解除、且工具不会再有结果」的 (agent, session)。

        P1b 收尾。判据就是 ``tool_did_not_run``——和 ``_record_gate_stopped``
        同一条：到期没人点 / 回填被断开 / 用户点拒绝，三种情况下那个工具
        调用都没跑。而到期按设计**不回填**（``approval.DECIDED_BY_EXPIRED``：
        不拒绝、不回填、不记成"已拒绝"），所以那个 outcome 永远不会来。

        于是每张没人点的卡到期后都会留下一个永远配不上 outcome 的
        open_action，而挂起标记一解除它就早就过了 300 秒——下一轮必报一条
        「有一步没有回包」，还把耗时写成一个夸大的数字（0.6.0 真机 §3：
        12:33 的动作、12:42:53 到期、12:44:09 播报"执行了 10 分 46 秒"）。
        ``tick(blocked=...)`` 挡得住挂着的期间，挡不住解除的那一秒，
        所以要把这些会话交出去让 tracker 作废那些动作。

        **幂等靠 request_id 记账**：snapshot() 按 retention 留着已了结记录，
        不记账的话同一会话每分钟又被"释放"一次，每次都白扫一遍 open_actions。

        ``still_blocked``：当前还挂着别的审批的会话要排除——它确实还有
        一个正当被扣住的动作，等那张卡了结了再释放，别提前作废掉。
        """
        approval = self._approval
        if approval is None:
            return set()
        now = time.time()
        released: set[tuple[str, str]] = set()
        for row in approval.snapshot():
            if row.get("state") == "pending" or not row.get("tool_did_not_run"):
                continue
            request_id = str(row.get("request_id") or "")
            if not request_id or request_id in self._gate_released:
                continue
            self._gate_released[request_id] = now
            session = str(row.get("session_id") or "")
            if not session:
                # 后台/无会话场景：键匹配不上任何 tracker 桶，跳过。
                # 猜一个 session 比不跳更糟（同 _approval_blocked_sessions）。
                continue
            agent = str(row.get("agent") or "") or AGENT_CLAUDE_CODE
            released.add((agent, session))
        # 记账跟着保留期走，别无限长。
        for stale in [key for key, at in self._gate_released.items()
                      if now - at > GATE_RELEASE_MEMORY_SECONDS]:
            del self._gate_released[stale]
        return released - still_blocked

    def _approval_blocked_sessions(self) -> set[tuple[str, str]]:
        """当前有审批挂在等人点的 (agent, session)。

        给 ``ProgressTracker.tick()`` 当 ``blocked`` 用：这些会话的
        **「未回包」判定整段跳过**。

        为什么需要它（2026-11-24 真机）：审批挂着时，那条工具调用没有
        ``tool_result`` 是因为 PermissionRequest hook 在阻塞等回填，
        **不是 Agent 卡住**。而 tracker 只看得见"有 action 无配对 outcome"，
        300 秒后必然判成「它可能卡住了」。用户屏幕上同时挂着审批卡和
        "它可能卡住了"，自相矛盾。

        治本要建 ``PendingApproval → WAITING`` 桥（让播报说"它在等你审批"），
        那是单独一批；这一条是桥建好之前的正确中间态——**宁可少说一句，
        不要指错方向**。

        刻意**不**用"调大 unclosed_action_seconds"：那会让真卡住也跟着晚发现，
        直接违背"出错发现晚"这条原始痛点。
        """
        approval = self._approval
        if approval is None:
            return set()
        blocked: set[tuple[str, str]] = set()
        for row in approval.snapshot():
            if row.get("state") != "pending":
                continue
            session = str(row.get("session_id") or "")
            if not session:
                # 后台/无会话场景：键会是 ("", request_id)。没有 session 就
                # 匹配不上任何 tracker 桶，跳过——猜一个 session 比不跳更糟。
                continue
            agent = str(row.get("agent") or "") or AGENT_CLAUDE_CODE
            blocked.add((agent, session))
        return blocked

    def _prune_pending_pushes(self, now: float) -> None:
        """丢掉超过 TTL 的旧任务，避免恢复时集中释放。"""
        self._pending_pushes = _prune_pending_jobs(self._pending_pushes, now)

    def _drain_stop_events(self) -> None:
        """把 HTTP Stop 快照放入与轮询事件共享的全局时间缓冲。"""
        order = _event_order_buffer(self)
        while len(order) < EVENT_ORDER_MAX:
            try:
                agent, session, status, tasks, crons, at = self._stop_queue.get_nowait()
            except queue.Empty:
                return
            order.add_hook(
                "stop", (agent, session, status, tasks, crons, at), at)

    def _drain_session_ends(self) -> None:
        """把 HTTP SessionEnd 放入与轮询事件共享的全局时间缓冲。"""
        order = _event_order_buffer(self)
        while len(order) < EVENT_ORDER_MAX:
            try:
                agent, session, reason, at = self._session_end_queue.get_nowait()
            except queue.Empty:
                return
            order.add_hook("session_end", (agent, session, reason, at), at)

    def _event_key(self, event: UnifiedEvent) -> str:
        """生产事件由适配器给稳定 ID；旧桩/缺字段时才用元数据回退。"""
        if event.event_id:
            return event.event_id
        parts = (
            event.agent, event.session, event.event, event.ts,
            event.tool_use_id or "", event.source_type,
            str(event.status_code), str(event.is_error),
            event.subagent_id,
        )
        return "fallback:" + "|".join(parts)

    def _remember_event(self, event_id: str, state: int) -> None:
        ledger = getattr(self, "_event_ledger", None)
        if ledger is None:
            ledger = self._event_ledger = OrderedDict()
        ledger[event_id] = state
        ledger.move_to_end(event_id)
        while len(ledger) > EVENT_DEDUP_MAX:
            ledger.popitem(last=False)

    def _flush_event_outbox(self, event_id: str, *, reviewer: Any,
                            broadcaster: Broadcaster, now: float,
                            voice_on: bool, has_key: bool) -> bool:
        """把一个候选事件的输出整体入队；pending 硬顶不够时原样留着重试。"""
        outbox = getattr(self, "_event_outbox", None)
        if outbox is None:
            outbox = self._event_outbox = {}
        effects = outbox.get(event_id)
        if effects is None:
            self._remember_event(event_id, EVENT_STATE_DONE)
            return True

        hits = list(effects.get("hits", []))
        notices = list(effects.get("ready_notices", []))
        if reviewer is None:
            hits = merge_multi_delete(hits)

        jobs: list[Callable[[], str]] = []
        review_hits: list[Any] = []
        for hit in hits:
            if reviewer is not None and _reviewable_broadcast(hit):
                review_hits.append(hit)
                continue
            jobs.append(_PushJob(
                partial(broadcaster.broadcast,
                        _downgrade_unconfirmed_critical(hit)),
                now, event_id=event_id,
            ))
        notices.sort(key=lambda notice: 0 if notice.role in {
            ROLE_BOUNDARY, ROLE_WAITING} else 1)
        for notice in notices:
            jobs.append(_NoticeJob(
                self, notice, created_at=now, voice_on=voice_on,
                has_key=has_key, event_id=event_id,
            ))

        if len(self._pending_pushes) + len(jobs) > MAX_PENDING_PUSHES:
            return False

        # 先确认 pending 容得下，再碰合并器/审查队列，避免重放被自己的窗口吞掉。
        for hit in review_hits:
            kept = broadcaster.coalesce(hit)
            if kept is not None:
                self._review_queue.append(kept)
        self._pending_pushes.extend(jobs)
        del outbox[event_id]
        self._remember_event(event_id, EVENT_STATE_DONE)
        return True

    def _job_sort_key(self, job: Callable[[], str]) -> tuple[int, int]:
        if isinstance(job, _NoticeJob):
            return (1, 0 if job.notice.role in {ROLE_BOUNDARY, ROLE_WAITING} else 1)
        return (0, 0)

    def _trim_pending_overflow(self, jobs: list[Callable[[], str]]) -> list[Callable[[], str]]:
        """硬顶仍然有效；但带 event_id 的任务不丢，优先淘汰无归属的旧任务。"""
        if len(jobs) <= MAX_PENDING_PUSHES:
            return jobs
        event_jobs = [job for job in jobs if getattr(job, "event_id", "")]
        other_jobs = [job for job in jobs if not getattr(job, "event_id", "")]
        keep_other = max(0, MAX_PENDING_PUSHES - len(event_jobs))
        dropped = other_jobs[:max(0, len(other_jobs) - keep_other)]
        keep = {id(job) for job in event_jobs}
        keep.update(id(job) for job in other_jobs[-keep_other:] if keep_other)
        kept = [job for job in jobs if id(job) in keep]
        self.logger.warning(
            "积压推送 %d 条超过硬顶 %d 条，丢弃最旧的 %d 条（事件任务保留）",
            len(jobs), MAX_PENDING_PUSHES, len(dropped))
        return kept

    def _poll_once(self, config: dict[str, Any]) -> list[str]:
        """扫观测源 → 全局重排 → 规则/状态机 → 入队 → 提交水位。"""
        broadcaster = self._ensure_watchers(config)
        if broadcaster is None:
            return []

        mine_roots = _mine_roots(config)
        has_key = _has_model_key(config)
        final_reply_enabled = self._final_reply_capture_enabled(config)
        if self._transcript_adapter is not None:
            self._transcript_adapter.capture_final_text = final_reply_enabled
        voice_on = _to_bool(_tracker_section(config).get("voice"), True)
        self._waiting_view_on = _to_bool(
            _tracker_section(config).get("waiting_view"), True)

        order = _event_order_buffer(self)
        self._drain_stop_events()
        self._drain_session_ends()
        pending_batches = getattr(self, "_pending_source_batches", None)
        if pending_batches is None:
            pending_batches = self._pending_source_batches = {}

        def read_batch(name: str, adapter: Any) -> PollBatch:
            batch = pending_batches.get(name)
            if batch is None:
                # Once the reorder buffer is saturated, do not pull more source
                # history until the existing backlog has drained.
                if len(order) >= EVENT_ORDER_MAX:
                    return PollBatch([], lambda: None)
                batch = self._poll_source(name, adapter)
                pending_batches[name] = batch
            sidecar = getattr(batch, "final_replies", None)
            if sidecar:
                if final_reply_enabled:
                    for event_id, text in sidecar.items():
                        self._final_reply_manager.stage(event_id, text, time.time())
                sidecar.clear()
            for event in batch.events:
                if not order.has_event(batch, event):
                    order.add_event(batch, event, self._event_key(event))
            return batch

        batches: list[tuple[str, PollBatch]] = []
        if self._transcript_adapter is not None:
            batches.append(("转录", read_batch("转录", self._transcript_adapter)))
        if self._gateway_adapter is not None:
            batches.append(("网关", read_batch("网关", self._gateway_adapter)))
        if self._codex_adapter is not None:
            batches.append(("Codex", read_batch("Codex", self._codex_adapter)))
            note = self._codex_adapter.unreadable_note()
            if note:
                self._source_state["codex_rollout"] = "format_unreadable"
        if self._opencode_adapter is not None:
            batches.append(("opencode", read_batch("opencode", self._opencode_adapter)))
            if self._opencode_adapter.unreadable_note():
                self._source_state["opencode_db"] = "tool_calls_missing"

        self._sync_tracker_config(config)
        self._restore_pending_completions(config)
        self._record_gate_stopped()

        if getattr(self, "_event_ledger", None) is None:
            self._event_ledger = OrderedDict()
        if getattr(self, "_event_outbox", None) is None:
            self._event_outbox = {}
        ledger = self._event_ledger
        outbox = self._event_outbox
        failures = getattr(self, "_event_failures", None)
        if failures is None:
            failures = self._event_failures = OrderedDict()
        reviewer = _broadcast_reviewer(config)
        now = time.time()

        overflow = len(order) >= EVENT_ORDER_MAX
        if overflow and not getattr(self, "_event_order_overflow_logged", False):
            self.logger.warning(
                "全局事件重排缓冲达到上限 {} 条，提前释放并推进水位；"
                "更晚到达的旧事件将按迟到隔离", EVENT_ORDER_MAX)
            self._event_order_overflow_logged = True
        elif len(order) < EVENT_ORDER_MAX:
            self._event_order_overflow_logged = False

        stale_count = 0
        stale_sources: set[str] = set()
        for item in order.ready(now, force=overflow):
            stale = order.is_stale(item)
            if stale:
                stale_count += 1
                stale_sources.add(str(item.payload[0].agent)
                                  if item.kind == "event"
                                  else str(item.payload[0]))
            if item.kind == "stop":
                if stale:
                    order.resolve(item)
                    continue
                agent, session, status, tasks, crons, at = item.payload
                try:
                    self._tracker.observe_stop(agent, session, at, status, tasks, crons)
                    self._final_reply_manager.invalidate_session(
                        agent, session,
                        preserve_completion=status == BACKGROUND_CLEAR)
                except Exception as exc:  # noqa: BLE001 - hook poison must not stop tick
                    self.logger.error(
                        "Stop 观测项处理失败，已隔离（{}）：{} / {}",
                        type(exc).__name__, agent, session)
                order.resolve(item)
                continue
            if item.kind == "session_end":
                if stale:
                    order.resolve(item)
                    continue
                agent, session, reason, at = item.payload
                try:
                    self._tracker.stop(agent, session, at, reason=reason)
                    self._final_reply_manager.invalidate_session(agent, session)
                except Exception as exc:  # noqa: BLE001 - hook poison must not stop tick
                    self.logger.error(
                        "SessionEnd 观测项处理失败，已隔离（{}）：{} / {}",
                        type(exc).__name__, agent, session)
                order.resolve(item)
                continue

            event, event_id = item.payload
            if stale:
                # Late events must not mutate tracker state, but read-only rule
                # broadcasts still carry user-visible safety information.
                self._final_reply_manager.discard(event_id)
            elif event.event == EVENT_TOOL_RESULT and self._approval is not None:
                # 终端批准 Plan 后不一定关闭 hook 连接；转录 tool_result 是
                # 原生流程已处理的可靠信号，只同步卡片，不替终端做决定。
                self._approval.note_terminal_outcome(
                    event.tool_use_id or "", agent=event.agent,
                    session=event.session)
            state = ledger.get(event_id, 0)
            if state == EVENT_STATE_DONE:
                self._final_reply_manager.discard(event_id)
                order.resolve(item)
                continue
            stage = "prepare"
            try:
                if event_id not in outbox:
                    stage = "hits"
                    hits = _hits_for_event(event, mine_roots)
                    stage = "feed"
                    notices = (self._feed_tracker(event)
                               if not stale and state != EVENT_STATE_FED else [])
                    if not stale and event.event == EVENT_TURN_END:
                        quiet = (self._tracker_cfg.completion_quiet_seconds
                                 if self._tracker_cfg is not None
                                 else DEFAULT_CONFIG.completion_quiet_seconds)
                        completion_enabled = self._final_reply_completion_enabled(config)
                        if completion_enabled and str(event_id).startswith("claude-code:"):
                            self._tracker.mark_completion_summary_retry(
                                event.agent, event.session, event_id,
                                now + FINAL_REPLY_RETRY_SECONDS)
                        self._final_reply_manager.activate(
                            event_id, event, self._tracker, quiet,
                            completion=completion_enabled)
                    # 先保存原始通知并标记状态机已推进，再进合并器。
                    # 合并器抛异常时，重放只续做合并/入队，不重复喂 tracker。
                    outbox[event_id] = {
                        "hits": hits,
                        "notices": notices,
                        "ready_notices": [],
                        "prepared": False,
                    }
                    if not stale and state != EVENT_STATE_FED:
                        self._remember_event(event_id, EVENT_STATE_FED)
                effects = outbox[event_id]
                if not effects["prepared"]:
                    stage = "merge"
                    notices = list(effects["notices"])
                    effects["ready_notices"] = (
                        self._merger.offer(notices, now) if notices else [])
                    effects["prepared"] = True
                stage = "flush"
                flushed = self._flush_event_outbox(
                    event_id, reviewer=reviewer, broadcaster=broadcaster,
                    now=now, voice_on=voice_on, has_key=has_key)
            except Exception as exc:
                # 单事件确定性异常不能卡住整条轮询，也不能静默丢事件。
                # 前两次保留批次重试；第三次隔离该事件并继续后续事件。
                count = failures.get(event_id, 0) + 1
                failures[event_id] = count
                failures.move_to_end(event_id)
                while len(failures) > EVENT_DEDUP_MAX:
                    failures.popitem(last=False)
                self.logger.error(
                    "观测事件处理失败（{} 阶段，第 {}/3 次，{}）：{}",
                    stage, count, type(exc).__name__, event_id)
                if count >= 3:
                    failures.pop(event_id, None)
                    outbox.pop(event_id, None)
                    self._remember_event(event_id, EVENT_STATE_DONE)
                    order.resolve(item)
                    continue
                break
            failures.pop(event_id, None)
            if not flushed:
                break
            order.resolve(item)

        if stale_count:
            self.logger.warning(
                "隔离 {} 条晚于全局事件水位的旧事件（来源：{}）；"
                "规则播报保留，状态机不重放",
                stale_count, ",".join(sorted(stale_sources)) or "unknown")
        global_notices: list[Notice] = []
        try:
            blocked = self._approval_blocked_sessions() | order.pending_sessions()
        except Exception as exc:  # noqa: BLE001 - approval snapshot must not suppress tick
            self.logger.error("审批阻塞快照失败（{}），本轮继续", type(exc).__name__)
            blocked = order.pending_sessions()
        try:
            dropped = self._tracker.release_gate(self._released_gate_sessions(blocked))
            for (agent, session), count in sorted(dropped.items()):
                self.logger.info(
                    "审批结束后作废 {} 个未闭环动作：{} 会话 {}"
                    "（工具没跑成，等不到结果，不报未回包）",
                    count, agent, session or "无")
        except Exception as exc:  # noqa: BLE001 - one phase must not suppress the rest
            self.logger.error("审批闸门结算失败（{}），本轮继续", type(exc).__name__)
        quiet = (self._tracker_cfg.completion_quiet_seconds
                 if self._tracker_cfg is not None
                 else DEFAULT_CONFIG.completion_quiet_seconds)
        # 摘要必须先于 tracker.tick：到 due / deadline 时，manager 要么提交模型，
        # 要么把状态落成 failed；否则 tick 会先发通用保底，摘要失败说明永远赶不上。
        try:
            global_notices.extend(self._final_reply_manager.poll(
                now, self._tracker, enabled=final_reply_enabled,
                quiet_seconds=quiet,
                connection=resolve_model_config(config) if final_reply_enabled else {},
                pool=self._advice_pool))
        except Exception as exc:  # noqa: BLE001 - interpretation must never stop polling
            self.logger.error("最终回复解读轮询失败（{}），本轮继续", type(exc).__name__)
        try:
            global_notices.extend(self._tracker.tick(time.time(), blocked))
        except Exception as exc:  # noqa: BLE001 - tick poison must not stop delivery
            self.logger.error("进度状态机 tick 失败（{}），本轮继续", type(exc).__name__)
        try:
            global_notices = self._merger.offer(global_notices, now)
        except Exception as exc:  # noqa: BLE001 - merger poison must not stop delivery
            self.logger.error("通知合并失败（{}），本轮继续", type(exc).__name__)

        self._pending_pushes = _prune_pending_jobs(self._pending_pushes, now)
        jobs: list[Callable[[], str]] = list(self._pending_pushes)
        self._pending_pushes = []
        for hit in self._drain_review_survivors():
            jobs.append(_PushJob(
                partial(broadcaster.broadcast, hit, already_coalesced=True), now))
        global_notices.sort(key=lambda notice: 0 if notice.role in {
            ROLE_BOUNDARY, ROLE_WAITING} else 1)
        for notice in global_notices:
            jobs.append(_NoticeJob(
                self, notice, created_at=now, voice_on=voice_on, has_key=has_key))
        jobs.sort(key=self._job_sort_key)

        # 下游规则、状态机与播报队列都已完成；此刻才提交各源水位。
        for name, batch in batches:
            if not order.batch_complete(batch):
                continue
            try:
                batch.commit()
            except Exception as exc:
                self.logger.warning(
                    "观测源水位提交失败（{}），下轮允许重放：{}",
                    type(exc).__name__, exc)
            else:
                pending_batches.pop(name, None)
                order.forget_batch(batch)

        outcomes: list[str] = []
        for job in jobs:
            if len(outcomes) >= MAX_BROADCAST_PER_TICK:
                break
            outcomes.append(job())

        overflow_jobs = jobs[len(outcomes):]
        if overflow_jobs:
            self._pending_pushes = self._trim_pending_overflow(overflow_jobs)
            self.logger.info("本轮推送已达上限 {} 条，余下 {} 条下一轮接着发",
                             MAX_BROADCAST_PER_TICK, len(self._pending_pushes))

        self._maybe_submit_review(reviewer)
        return outcomes

    # ── B11：播报压制审查 ─────────────────────────────────────────────────

    def _drain_review_survivors(self) -> list[RuleHit]:
        """取走审查说"要播"的那批。线程安全（队列自带锁）。"""
        out: list[RuleHit] = []
        while True:
            try:
                out.append(self._review_survivors.get_nowait())
            except queue.Empty:
                return out

    def _maybe_submit_review(self, reviewer: AutoReviewer | None) -> None:
        """队列非空就送一批去审。**不在 tick 里等结果**。"""
        if reviewer is None:
            return
        # 上一批跑完了就把槽位还回去。
        #
        # **不清的后果是 B11 一辈子只审一批。** ``_review_future`` 从提交起
        # 就一直非 None，而守卫写的是 ``is not None``——第一批审完之后
        # 槽位永不释放，后面每条可审播报都静默压进 ``_review_queue``：
        # 不送审、不播报、不打日志，面板上四个计数器一个都不动。
        # 2026-11-26 真机实测：19:54 审掉一批，之后所有 warn 删除与失败
        # 事件全部无声消失，而日志干干净净，什么都没报。
        if self._review_future is not None:
            if not self._review_future.done():
                return
            self._review_future = None
        pool = getattr(self, "_review_pool", None) or self._advice_pool
        if pool is None:
            return
        batch = self._review_queue[:REVIEW_BATCH_MAX]
        if not batch:
            return
        del self._review_queue[:len(batch)]
        self._review_submitted += len(batch)
        self._review_future = pool.submit(
            self._run_review_batch, batch, reviewer)
        self.logger.info("送审 {} 条播报（累计 {} 条，队列余 {}）",
                         len(batch), self._review_submitted, len(self._review_queue))

    def _run_review_batch(self, batch: list[RuleHit],
                          reviewer: AutoReviewer) -> list[RuleHit]:
        """跑在线程池里。**任何异常都变成"全部照旧播"**，永不抛。

        这是 B11 的 fail-open 落点。压制的反面是"用户少知道一件事"，
        所以它必须由模型**明确**说 low+allow 触发；而放行的反面是
        "多问用户一次"，所以 B9 失败时是交给人——两个方向别抄反。
        """
        items = []
        for hit in batch:
            items.append({
                "command": hit.command or hit.summary,
                "cwd": hit.working_directory or "",
                "rule": hit.rule,
                "severity": hit.severity,
                "matched": hit.matched,
                "facts": _facts_for_hit(hit),
            })
        try:
            survives, detail, attempts = reviewer.review_batch(items=items)
        except Exception as exc:            # noqa: BLE001 —— 见文档字符串
            survives, detail, attempts = None, f"审查抛异常（{type(exc).__name__}）", 0
        # 重试次数单独记：它高说明模型在格式上很挣扎，是该换模型还是该
        # 简化 prompt 的直接依据。混在 failed 里看不出来。
        self._review_attempts += attempts
        if survives is None:
            self.logger.info("审查没成（问了 {} 遍），{} 条照旧播：{}",
                             attempts, len(batch), detail or "未知")
            # **没有正面证据就不顶着「严重」。**
            #
            # 2026-11-27 用户定调：「我倾向于不接受误报……这个事情应该可以
            # 接入 DeepSeek 所采用的自动审核的偏离 prompt 判断」。
            #
            # 「说不清」的 critical 是规则猜的，不是事实。模型问不出话来
            # （超时 / 连不上 / 三遍都答歪）时，那个猜测就没有第二方确认，
            # 这时仍播——**但不该再自称严重**。降成 warn，照旧上屏，
            # 用户少看到一个红字，不会少知道一件事。
            #
            # 只降"严重 solely 来自说不清"的那一类。真有危险目标在里面的
            # （`~` / 盘根 / 系统目录 / 工作区外）是已知事实，不靠模型确认，
            # 一格不降——「极高危档强制常亮，永不递减」防的就是它们。
            survivors = [_downgrade_unconfirmed_critical(hit)
                         for hit in batch]
            self._review_failed += len(batch)
        else:
            survivors = [hit for hit, keep in zip(batch, survives) if keep]
            dropped = len(batch) - len(survivors)
            self._review_suppressed += dropped
            self.logger.info("审查完成（问了 {} 遍）：{} 条不播，{} 条照旧播"
                             "（累计压掉 {}）", attempts, dropped, len(survivors),
                             self._review_suppressed)
            # 压掉了什么，留一份能在「日志」页看见的痕迹。
            # 计数器只回答"压掉几条"，不回答"压掉了什么"——而后者才是
            # 用户判断"该不该继续开着这个开关"的依据。
            now = time.time()
            for hit, keep in zip(batch, survives):
                if keep:
                    continue
                self._review_log.append({
                    "ts": now,
                    "kind": "suppressed",
                    "text": f"没播 · {hit.summary}",
                    "severity": hit.severity,
                    "attempts": attempts,
                })
        for hit in survivors:
            self._review_survivors.put(hit)
        return survivors
    @timer_interval(id="watch", seconds=3)
    async def watch_tick(self, **_):
        """每 3 秒扫一次观测源。
        ``seconds`` 必须是整数字面量，不能写 ``seconds=WATCH_SECONDS``——
        ``neko-plugin check`` 对装饰器做 AST 静态分析（``_decorator_keyword_literal``），
        只认字面量，写常量名会直接报 error。所以这里写死 3，
        要改间隔就改这一行，别抽常量。

        handler 必须 async def（同步的每次 tick 都会报错，见 runtime-model.md）。
        阻塞的 I/O 丢进线程；push_message 是普通调用，任何线程都能用。
        """
        if self._watch_lock.locked():
            return
        async with self._watch_lock:
            try:
                config = await self._plugin_config()
                await asyncio.to_thread(self._poll_once, config)
            except Exception as exc:  # noqa: BLE001  一轮失败不能杀死 timer
                self.logger.warning("观测轮询异常（{}）：{}", type(exc).__name__, exc)

    # ── 审批中继（M0-lite-5） ──────────────────────────────────────────────

    @timer_interval(id="approval", seconds=1)
    async def approval_tick(self, _ctx: dict | None = None, **_):
        """把新来的审批请求变成卡片、把已了结的结果写回卡片、播报自动放行。

        单独一个 1 秒 timer，不并进 3 秒的观测轮询：审批是"人在等"的交互，
        晚 3 秒才弹出卡片，体感就是插件坏了。

        建卡片必须在这里做：``create_card`` 是 async 的 SDK 调用，而 hook 的
        handler 跑在纯线程里，没有事件循环可 await。

        **不在这里推任何"状态摘要"**（B12 P0-2）：未决条数改由 ``status``
        入口按需返回。实测一次自动放行会在审查的 1–2 秒里让计数 0→1→0，
        于是先播「有 1 条待判断」、两秒后又播「没有了」——用户看到的是假警报，
        那比没提示更坏。要计数自己查，插件不推。

        ``_ctx`` 命名而不是继续 ``**_``：宿主给**每个**入口都注入它
        （``entry_runtime._HOST_INJECTED_ARG``），里面带 ``lanlan_name``。
        面板要拿它记住"这张视图是绑在哪个角色上的"——见
        ``_sync_waiting_view`` 里 ``target_lanlan`` 那段。
        """
        if getattr(self, "_security_alerts", None) is not None:
            self._security_alerts.tick()
            self._security_alerts.replay_spool(
                self.data_path(SECURITY_ALERT_SPOOL_FILENAME))
        if getattr(self, "_input_guard", None) is not None:
            self._input_guard.tick()
            for notice in self._input_guard.drain_notices():
                push_text(
                    self.push_message, notice,
                    source=SOURCE, priority=10, logger=self.logger,
                    tag="input_guard", ai_behavior="blind",
                )
        if self._approval is None:
            return
        try:
            new_pending = list(self._approval.take_new())
            if new_pending:
                semaphore = asyncio.Semaphore(MAX_CARD_TASKS_PER_TICK)

                async def create(pending: Any) -> None:
                    async with semaphore:
                        await self._create_approval_card(pending)

                results = await asyncio.gather(
                    *(create(p) for p in new_pending),
                    return_exceptions=True,
                )
                for pending, result in zip(new_pending, results):
                    if isinstance(result, asyncio.CancelledError):
                        raise result
                    if isinstance(result, BaseException):
                        self.logger.warning(
                            "审批卡片创建异常（{}），请求 {} 继续等待到期：{}",
                            type(result).__name__, pending.request.request_id, result,
                        )
            settled = list(self._approval.settle_pending_cards())
            if settled:
                semaphore = asyncio.Semaphore(MAX_CARD_TASKS_PER_TICK)

                async def settle(pending: Any) -> None:
                    async with semaphore:
                        await self._settle_approval_card(pending)

                results = await asyncio.gather(
                    *(settle(p) for p in settled),
                    return_exceptions=True,
                )
                for pending, result in zip(settled, results):
                    if isinstance(result, asyncio.CancelledError):
                        raise result
                    if isinstance(result, BaseException):
                        self.logger.warning(
                            "审批卡片结算异常（{}），请求 {} 下轮重试：{}",
                            type(result).__name__, pending.request.request_id, result,
                        )
            auto_allowed = list(self._approval.take_auto_allowed())
            if auto_allowed:
                now = time.time()
                if now - self._last_auto_allow_notice_at >= AUTO_ALLOW_NOTICE_INTERVAL:
                    await self._announce_auto_allow(auto_allowed[0])
                    self._last_auto_allow_notice_at = now
                if len(auto_allowed) > 1:
                    self.logger.info(
                        "本轮 {} 条自动放行，仅播报 1 条，其余详见审批审计",
                        len(auto_allowed))
            await self._sync_waiting_view(time.time(), lanlan=_lanlan_of(_ctx))
        except Exception as exc:  # noqa: BLE001  一轮失败不能杀死 timer
            self.logger.warning("审批卡片处理异常（{}）：{}", type(exc).__name__, exc)

    def _recent_notice_lines(self, limit: int = 5) -> list[str]:
        """每个会话只保留最新一条，再按全局上限截断。"""
        records = getattr(self, "_recent_notice_records", None)
        if records is None:
            return list(self._recent_notices)[-limit:]
        latest: dict[tuple[str, str], str] = {}
        for key, text in records:
            latest.pop(key, None)
            latest[key] = text
        return list(latest.values())[-limit:]

    async def _sync_waiting_view(self, now: float,
                                 lanlan: str | None = None) -> None:
        """「在等你」常驻面板。**有按钮**——它就是审批卡的一键放行面。

        （2026-11-28 改：原文写「只读，没有按钮」，而 ``create_view``
        一直传着 ``actions=build_waiting_actions(state)``。深审 B 条点出来的
        不一致——docstring 说没有的东西，代码发了十几年也不会有人发现。）

        挂在 ``approval_tick`` 里而不是另起一个 timer：这个面板的全部依据就是
        审批挂起状态，而那个状态只在审批这一侧变。另起一个 timer 只会多一份
        「什么时候该刷」的判断，而两份判断必然漂移。

        因为带按钮，它必须带上**风险信息**：严重度徽标、命令字数与截断说明，
        并且 ``risk >= warn`` 时只留「只这一次 / 拒绝」（见
        ``waiting_view._ONE_CLICK_ALLOW_RISKS``）。一个看不见全局的界面
        不该提供"以后别再问"。

        三级动作：

        - **N 归零** → ``close()``。常驻面板最怕变成又一块永远亮着的装饰。
        - **计数变了** → **重新 create**。宿主语义是「关掉之后 update 不会
          重新打开」，而用户完全可能嫌烦关掉它；计数变化是真事件，
          值得让它再亮一次（不抢焦点，只亮圆点——0.6.24 真机实测过）。
        - **只有分钟数变了** → ``update()``。年龄每秒在变，跟着刷就是每秒一次
          投递；``signature()`` 已经把没变的挡掉了。

        **不需要 key**：``create_view`` 底层是 ``push_message`` 的 blind 分支，
        不走模型。所以零 key 用户也看得见这一栏——它不是"解释类功能"。
        """
        if self._approval is None:
            return
        security_forced = bool(
            (getattr(self, "_security_alerts", None) is not None
             and self._security_alerts.snapshot(open_only=True))
            or (getattr(self, "_input_guard", None) is not None
                and self._input_guard.snapshot(unresolved_only=True))
        )
        if not self._waiting_view_on and not security_forced:
            if self._waiting_view_id is not None:
                try:
                    await self.ctx.get_view(
                        self._waiting_view_id,
                        target_lanlan=self._waiting_lanlan).close()
                except Exception as exc:  # noqa: BLE001 关闭失败下轮再试
                    self.logger.warning("关闭「在等你」面板失败（{}）：{}",
                                        type(exc).__name__, exc)
                    return
                self._waiting_view_id = None
                self._waiting_lanlan = None
                self._waiting_signature = None
                self.logger.info("「在等你」面板已关闭（设置中已撤下）")
            return
        # 会话状态来自 tracker（谁在跑、灯是什么、这一轮用了什么），
        # 待决审批来自 gateway（谁在等）。两侧各管一半，拼起来才是那张卡。
        tracker_sessions = []
        if self._tracker is not None:
            tracker_sessions = list(self._tracker.sessions())
        approvals = self._approval.snapshot()
        retention = _hub_card_retention(getattr(self, "_last_config", {}) or {})
        dismissals = getattr(self, "_hub_dismissals", {})
        for key, dismissal in list(dismissals.items()):
            if dismissal.mode == "snooze" and dismissal.until <= now:
                dismissals.pop(key, None)
        # 先取全量候选，再过滤 / 计数 / 截断：被隐藏的卡片也要计入恢复入口，
        # 不能因为前 5 张之外还有隐藏卡就让“撤销并恢复”消失。
        all_cards = session_cards(
            approvals=approvals, sessions=tracker_sessions, now=now,
            max_sessions=None, stopped_retention=retention,
            background_silence_seconds=_background_silence_seconds(
                getattr(self, "_last_config", {}) or {}))
        cards_by_key = {(card.agent, card.session): card for card in all_cards}
        card_open = getattr(self, "_hub_card_open", None)
        if card_open is None:
            card_open = self._hub_card_open = {}
        for key in list(card_open):
            if key not in cards_by_key:
                card_open.pop(key, None)
        while len(card_open) > 256:
            card_open.pop(next(iter(card_open)))
        for key, dismissal in list(dismissals.items()):
            card = cards_by_key.get(key)
            if (dismissal.mode == "close" and card is not None
                    and not hub_dismissal_hides(card, dismissal, now)):
                # 已观察到新活动 / 审批 / 错误：关闭令完成，不再 hysteresis 回吸。
                dismissals.pop(key, None)
        visible = tuple(
            card for card in all_cards
            if (card.agent, card.session) not in dismissals
            or not hub_dismissal_hides(
                card, dismissals[(card.agent, card.session)], now)
        )
        hidden_count = len(all_cards) - len(visible)
        ignored: list[IgnoredCard] = []
        for card in all_cards:
            key = (card.agent, card.session)
            dismissal = dismissals.get(key)
            if (dismissal is not None and dismissal.mode == "snooze"
                    and now < dismissal.until and card.manageable
                    and card.status in {"running", "waiting"}):
                ignored.append(ignored_card(card, dismissal.until, now))
        input_guard_rows = tuple(
            InputGuardRow(
                incident_id=str(row.get("incident_id") or ""),
                agent=str(row.get("agent") or "claude-code"),
                session=str(row.get("session_id") or ""),
                state=str(row.get("state") or "unconfirmed"),
                summary=str(row.get("summary") or "检测到键鼠接管操作"),
                action=str(row.get("action") or "键盘 / 鼠标控制"),
                target=str(row.get("target") or ""),
                created_at=float(row.get("created_at") or 0),
                updated_at=float(row.get("updated_at") or 0),
                expires_at=float(row.get("expires_at") or 0),
                input_digest=str(row.get("input_digest") or ""),
                cancel_result=str(row.get("cancel_result") or ""),
            )
            for row in (
                self._input_guard.snapshot(unresolved_only=True)
                if getattr(self, "_input_guard", None) is not None else []
            )
        )
        security_alert_rows = tuple(
            SecurityAlertRow(
                alert_id=str(row.get("alert_id") or ""),
                agent=str(row.get("agent") or "claude-code"),
                reason_code=str(row.get("reason_code") or ""),
                rule=str(row.get("rule") or ""),
                risk_tier=str(row.get("risk_tier") or ""),
                count=max(1, int(row.get("count") or 1)),
                created_at=float(row.get("created_at") or 0),
                updated_at=float(row.get("updated_at") or 0),
                version=int(row.get("version") or 1),
            )
            for row in (
                self._security_alerts.snapshot(open_only=True)
                if getattr(self, "_security_alerts", None) is not None else []
            )
        )
        state = WaitingState(
            cards=visible[:MAX_SESSIONS],
            notices=tuple(self._recent_notice_lines()),
            hidden_count=hidden_count,
            ignored=tuple(ignored),
            input_guard=input_guard_rows,
            security_alerts=security_alert_rows,
            open_cards=tuple(
                (agent, session, opened)
                for (agent, session), opened in sorted(card_open.items())
                if (agent, session) in cards_by_key
            ),
        )
        signature = state.signature()
        if signature == self._waiting_signature:
            return
        # 上次提交失败过：**限流重试**（2026-11-28 H 条）。
        # 签名改成"成功后才记"（见下面 except），于是一次失败之后下一 tick
        # 就会重试——这是对的，但 approval_tick 是 1 秒一轮，不限流的话
        # 一次持续失败就是每秒一发提交 + 每秒一条 warning。
        # 而日志本该是「少播一条的唯一痕迹」，被它自己填满就成了噪音。
        if self._waiting_failed_at and \
                now - self._waiting_failed_at < WAITING_RETRY_SECONDS:
            return
        previous = self._waiting_signature

        try:
            # **收起条件改成「一张卡都没有」**（2026-11-29，原来是 ``count == 0``
            # 即"没有待决审批"）。
            #
            # 原来的判据让这个面板退化成了待办清单：会话还在跑，只是恰好没有
            # 待决审批，整个视图就关了——用户回来看不到"它还在跑"，只看到
            # 一个空的面孔。而「替你看着 Agent」要回答的正是"现在什么在跑"。
            #
            # 新判据下，**会话活着就不收**：``session_cards`` 会把在跑的会话
            # 排进来，跑完的靠 ``IDLE_AFTER_SECONDS``（300s）做grace 期，
            # 那之后自然掉出卡片、视图才收。所以"完成后保留 5 分钟"不需要
            # 另造一套计时器——那个常量本来就是干这个的。
            #
            # **虚报才是滥用，真活着不是**：这里没有任何"把完成的报成运行中"
            # 的成分，收起的依据始终是"确实没有会话、也没有审批了"。
            if (not state.cards and not state.hidden_count
                    and not state.input_guard and not state.security_alerts):
                if self._waiting_view_id is not None:
                    await self.ctx.get_view(
                        self._waiting_view_id,
                        target_lanlan=self._waiting_lanlan).close()
                    self.logger.info("「在等你」面板已收起（没有在跑的会话，也没有待决定的审批了）")
                    self._waiting_view_id = None
                    self._waiting_lanlan = None
                # 收起也是成功的一次投递：签名照记，失败计时清掉。
                # 不记的话下一 tick 又从头跑一遍。
                self._waiting_signature = signature
                self._waiting_failed_at = 0.0
                return

            html_text = build_waiting_html(state)
            summary = build_waiting_summary(state)
            # 计数变了才重建：见 docstring 第三条。
            if previous is None or previous[0] != state.count \
                    or self._waiting_view_id is None:
                # **记住这张视图绑在哪个角色上**（2026-11-28 I 条）。
                # ``create_view`` 的 SDK 原话是"bound to its original
                # character"——它按创建那一刻的 current_lanlan 绑定。
                # 而 ``get_view`` 不传 target_lanlan 时用的是**当下**的
                # current_lanlan。用户中途换了角色，更新就落到另一个人身上，
                # 而 ``_waiting_view_id`` 还指着旧 id——面板看着不动，
                # 或者更糟：动到了别人那儿。
                self._waiting_lanlan = lanlan
                view = await self.ctx.create_view(
                    title=TITLE, html=html_text, css=WAITING_CSS,
                    summary=summary,
                    actions=build_waiting_actions(state),
                    target_lanlan=lanlan,
                )
                self._waiting_view_id = view.id
                self.logger.info("「在等你」面板已弹出 {}（{} 条）",
                                 view.id, state.count)
            else:
                await self.ctx.get_view(
                    self._waiting_view_id,
                    target_lanlan=self._waiting_lanlan).update(
                    html=html_text, summary=summary,
                    actions=build_waiting_actions(state))
            # **成功之后才记签名**（2026-11-28 H 条）。老实现在 try 之前
            # 就记了，于是一次提交失败之后，只要别的东西不变就再也不重试——
            # 有待决审批却没有 HUD，而用户完全看不出是哪一环没成功。
            self._waiting_signature = signature
            self._waiting_failed_at = 0.0
        except CardSubmissionError as exc:
            # 面板发不出去≠审批不存在：卡片照旧弹、照旧能点。
            # 这一栏是附赠，不能因为它发不出去就搅了主线。
            # 签名**不记**、只记失败时刻——上面那道限流靠它。
            self.logger.warning("「在等你」面板提交失败（{}）：{}",
                                type(exc).__name__, exc)
            self._waiting_view_id = None
            self._waiting_failed_at = now

    async def _announce_auto_allow(self, pending: Any) -> None:
        """自动放行后发一条 blind 通知（规格 §2 硬规则 4）。

        自动放行**不弹卡片**（要人点就失去意义），但绝不能不吭声——
        看不见的放行等于后门。所以这里必须说清"放了什么、凭什么"。

        **P2 之后只发三行**（见 ``auto_allow_notice``）：放了什么 /
        它要干什么 / 凭什么。授权溯源、模型名、机制说明、关闭方法
        **一律不进通知**——它们全在审计里（``audit_list`` 看得见），
        通知里多一行就是把最该被看见的那行往下推。

        **渠道只走 ``["chat"]``**（B12 P0-1，真机实测）：``["hud"]`` 后端确认
        送到前端，但角色旁那行小字始终不显示，切页面更是彻底看不见。
        所有"要让用户看见"的文案一律 chat，不再往 hud 发任何东西。
        """
        request = pending.request
        self.logger.info(
            "自动放行通知：请求 {}（{}，{}）", request.request_id,
            pending.judge_model or "-", pending.judge_reason or "-",
        )
        # P2：固定三行——放了什么 / 它要干什么 / 凭什么。
        # 模型名、授权版本、机制说明、关闭方法**一律不进通知**，全进审计
        # （audit_list 看得见）；「怎么关」由设置页那一行常驻显示。
        text = auto_allow_notice(
            tool_name=request.tool_name or "",
            command=_command_of(request),
            reason=pending.judge_reason or "",
            rule=pending.rule or "",
        )
        try:
            self.push_message(
                source=SOURCE,
                visibility=["chat"],
                ai_behavior="blind",
                parts=[{"type": "text", "text": text}],
                priority=4,
            )
        except Exception as exc:  # noqa: BLE001  通知发不出去不影响已放行的调用
            self.logger.warning("自动放行通知发送失败（{}）：{}",
                                type(exc).__name__, exc)

    def _warning_policy(self, pending: Any) -> WarningPolicy:
        """这一次的警示该长成什么样（规格 Q3）。

        配置读不到就按出厂默认（前几次红字 / n=3）——**卡片是核心功能，
        一个配置项读不出来不该让它消失**。``seen`` 由计数文件给，
        同一目标档位第几次命中（含这次）。

        **极高危档永不递减**（B2）：连点 3 次删 `node_modules` 之后，
        第 4 次的 `rm -rf ~` 仍要整行红字。这里强制常亮，覆盖用户的递减配置——
        和 ``auto_decide_gate`` 的封顶阈值同一个理由：安全件的下限
        不该被体验旋钮调没。
        """
        section = _approval_section(getattr(self, "_last_config", None) or {})
        tier = str(getattr(pending, "risk_tier", "") or "")
        return WarningPolicy(
            mode=warning_mode_for_tier(
                tier, section.get("warning_emphasis")),
            first_n=int(_to_number(section.get("warning_first_n"),
                                   DEFAULT_WARNING_FIRST_N)),
            seen=self._approval.note_warning(warning_key(tier)),
        )

    async def _create_approval_card(self, pending: Any) -> None:
        request = pending.request
        # 主语用归因语法生成，和播报说同一套话——不能卡片一套、播报一套。
        subject = describe_actor(
            executor=request.agent or "claude-code",
            requester_evidence="", requester=None,
        )
        body = request.tool_summary or request.tool_name or "未知工具"
        if not request_has_command(request):
            # 计划正文、文件路径与文件内容都不是 shell 命令：不要让命令建议
            # 模型把它们当命令猜，也不让后续规则层解析文件路径。
            advice = {"state": ADVICE_STATE_FALLBACK,
                      "conclusion": CONCLUSION_UNSURE,
                      "reason": "", "basis": ""}
        else:
            advice = await self._advice_for_card(pending)
        # 整份建议留在记录上：解释卡要显示模型的理由与依据（规格 P3）。
        pending.advice = advice
        # 红字递减（规格 Q3）：先记一次命中，再按"第几次"决定警示长成
        # 红字还是徽标。**只影响外观**——门控那边一个字节都没改。
        warning = await asyncio.to_thread(self._warning_policy, pending)
        # 卡片与模型用**同一份完整命令**（A 批 A1）：不再从截断的摘要反推。
        command = _command_of(request) if request_has_command(request) else ""
        tool_action = (tool_action_summary(request.tool_name, request.tool_input)
                       if not request_has_command(request) and request.tool_name != PLAN_REVIEW_TOOL
                       else "")
        # 2026-11-24 真机验收 §5.4：模型的结论不再进主卡，只进「这是什么」
        # （见 approval.explain_request 的 conclusion 参数）。这里仍然算 advice
        # 是为了审计与自动放行判断，卡片上不显示它。
        html = await asyncio.to_thread(
            build_card_html,
            subject=subject, tool_summary=body, session_id=request.session_id,
            working_directory=request.working_directory,
            advice_state=advice["state"],
            risk=pending.severity, action_class=pending.action_class,
            rule=pending.rule,
            command=command,
            command_request=request_has_command(request),
            tool_action=tool_action,
            tool_name=request.tool_name,
            plan=request.plan,
            upstream=request.upstream, warning=warning,
            logger=self.logger,
            agent=request.agent,
            timeout_seconds=self._approval.timeout_seconds,
            uncertainty_reasons=pending.uncertainty_reasons,
            analysis=pending.analysis,
            target_missing=pending.target_missing,
        )
        try:
            card = await self.ctx.create_card(
                html=html,
                css=CARD_CSS,
                actions=build_card_actions(request.request_id, request.tool_name),
                summary=(f"审批：{subject} 请求审核计划"[:80]
                         if request.tool_name == "ExitPlanMode"
                         else f"审批：{subject} 请求执行 {body}"[:80]),
            )
        except CardSubmissionError as exc:
            # 卡片发不出去≠审批不存在：hook 还在等，到期后会按 expired 收尾。
            self.logger.warning("审批卡片提交失败（{}），请求 {} 将走到期标记",
                                exc, request.request_id)
            return
        self._approval.attach_card(request.request_id, card.id)
        self.logger.info("审批卡片已弹出 {}（请求 {}）", card.id, request.request_id)

    async def _advice_for_card(self, pending: Any) -> dict[str, str]:
        """给卡片取「建议 + 理由 + 依据」。**只填卡片，不参与任何回填。**

        规格 §8：模型只给建议，永不代决。所以这里的产出全部流进
        ``build_card_html`` 的建议块，没有任何一条路通向 ``hook_response``。
        L2 自动放行仍然要用户签字 + 门控全过 + 有判断后端，那条路不接这个类。

        **这里是「调用结果码 → 卡片展示状态」的唯一翻译点。**
        ``model_advice.STATE_*`` 与 ``approval.ADVICE_STATES`` 是两套词，
        曾经有人把前者直接当后者传，模型一成功就 ``ADVICE_TEXT["ok"]``
        KeyError，整张卡片崩掉（真机实测：第一次真实请求卡片根本没弹出来）。
        所以这里显式映射，并且**翻译结果必须落进 ADVICE_STATES**，
        落不进去就按未知状态兜底——宁可没有建议，不能没有卡片。

        调用放在线程池里：模型是阻塞 IO，最坏等 15s，不能卡住审批 timer
        （timer 一轮还要建别的卡、推 HUD）。
        """
        advisor = self._advisor
        if advisor is None or not advisor.enabled:
            return self._degraded_advice(self._approval.advice_state())
        # 没签字 → 不给建议。授权是 L1 的前提，不是可选项。
        if "ai_judgement" not in self._approval.authorized_scopes():
            return self._degraded_advice(ADVICE_STATE_FALLBACK,
                                         reason_override="unauthorized")
        gap = advisor.missing()
        if gap:
            self.logger.info("模型建议降级：{}", gap)
            return self._degraded_advice("no_key")

        request = pending.request
        command = _command_of(request)
        # 命令超过卡片展示上限时（A 批 A1 第 5 条）：**结论强制「无法判断」**。
        # 理由：用户只看得到前 80 字，此时任何"建议允许"都是在信息不全的
        # 情况下替他省掉最不该省的那一步。模型照样调用（它的 prompt 里带头
        # 尾全文），理由仍进「这是什么」——但结论行必须是第三态。
        # 字数走 commands.command_length（B5：与播报、审计同一个数）。
        total_chars = command_length(command)
        over_limit = total_chars > COMMAND_DISPLAY_MAX
        if over_limit:
            self.logger.info(
                "请求 {} 的命令 {} 字超过展示上限 {}，建议结论按无法判断呈现",
                request.request_id, total_chars, COMMAND_DISPLAY_MAX,
            )
        loop = asyncio.get_running_loop()
        try:
            advice = await loop.run_in_executor(
                self._advice_pool, lambda: advisor.suggest(
                    tool_name=request.tool_name,
                    command=command,
                    cwd=request.working_directory or "",
                    risk=(f"{pending.severity}；执行方式：dry-run，只预览，不删除"
                          if getattr(pending.analysis, "dry_run", False)
                          else pending.severity),
                ))
        except Exception as exc:  # noqa: BLE001  建议失败不能炸掉建卡
            self.logger.warning("模型建议调用异常（{}）：{}", type(exc).__name__, exc)
            return self._degraded_advice(ADVICE_STATE_FALLBACK)

        if not advice.ok:
            self.logger.info("模型建议降级：state={} detail={}",
                             advice.state, advice.detail)
            degraded = self._degraded_advice(_DISPLAY_STATE_FOR_OUTCOME.get(
                advice.state, ADVICE_STATE_FALLBACK))
            # 没有模型结论时，结论行落最保守的第三态——那正是"该有人决定"的
            # 时刻，插件不替用户判断（规格 §8）。
            degraded["conclusion"] = CONCLUSION_UNSURE
            return degraded

        # **高风险不显示「建议允许」**（A 批 A2 第 3 条，规格 §2 硬规则 3）：
        # critical / 不可恢复的请求上，模型硬说 allow 也压成"无法判断"，
        # 并把这次冲突写进审计。卡片上只看得到结果，看不到"模型本来想放行"，
        # 而事后复盘时这两件事的差别很大。
        conclusion, conflict = safe_conclusion(
            advice.suggestion, risk=pending.severity,
            action_class=pending.action_class, rule=pending.rule)
        if over_limit or getattr(pending, "uncertain", False):
            # 看不全或解析不确定时不给"建议允许"。
            conclusion = CONCLUSION_UNSURE
        if conflict:
            self.logger.warning(
                "请求 {}：{}（模型说 {}，风险 {}，类别 {}）",
                request.request_id, conflict, advice.suggestion,
                pending.severity, pending.action_class,
            )

        basis = (f"工具 {request.tool_name or '未知'}；"
                 f"工作目录 {request.working_directory or '未知'}；"
                 f"本地规则风险档 {pending.severity}"
                 f"（{pending.rule or '未命中'}）；模型 {advice.model}")
        # 结论行只准三种写法（规格 P2）：建议允许 / 建议拒绝 /
        # 无法判断，需要你决定。模型的 allow / deny / unsure token 在这里
        # 翻译成人话，绝不上卡片。理由与依据不进主卡（规格 P3：折叠进
        # 「这是什么」），但它们要留在记录上，解释卡用。
        return {"state": _DISPLAY_STATE_FOR_OUTCOME[STATE_OK],
                "conclusion": conclusion,
                "reason": advice.reason, "basis": basis,
                "conflict": conflict}

    def _degraded_advice(self, state: str,
                         reason_override: str | None = None) -> dict[str, str]:
        """降级的建议块：只给一个展示状态，不给任何建议内容。

        **self-check**：state 必须落在 ``approval.ADVICE_STATES`` 里。
        不在就退回兜底态并记一条 warning——这就是那条"两套词表"的防线，
        以后谁再加第三种叫法，这里会当场抓住，而不是等真机上卡片消失。
        """
        chosen = reason_override or state
        if not is_known_advice_state(chosen):
            self.logger.warning(
                "模型建议给出了卡片不认识的展示状态 {!r}，按「无建议」渲染", chosen)
            chosen = ADVICE_STATE_FALLBACK
        return {"state": chosen, "conclusion": CONCLUSION_UNSURE,
                "reason": "", "basis": ""}

    @staticmethod
    def _context_unavailable_note(reason: str) -> str:
        """把不含内容的原因码翻译成用户能理解、且不泄露内部字段的说明。"""
        if reason == "missing_path":
            return "任务上下文已开启，但本次请求没有提供转录路径；先显示命令和文件信息。"
        if reason in {"target_not_found", "target_ambiguous"}:
            return "任务上下文已开启，但无法唯一定位当前调用；先显示命令和文件信息。"
        if reason == "no_user_task":
            return "任务上下文已开启，但找不到对应的真实用户任务；先显示命令和文件信息。"
        return "任务上下文已开启，但暂时找不到对应任务；先显示命令和文件信息。"

    async def _explanation_review(self, pending: Any) -> dict[str, str]:
        """「这是什么」的按需模型复核；只解释，绝不参与审批回填。

        上下文只作为本次模型输入，不缓存、不写盘、不进入说明卡。开关开启但
        当前调用无法定位时，不拿模型套话充数，直接保留本地事实。
        """
        context_enabled = _explain_context_enabled(
            getattr(self, "_last_config", {}) or {})
        local_script_summary = heredoc_script_summary(_command_of(pending.request))
        if local_script_summary:
            self.logger.info("说明复核请求 {}：本地脚本摘要，未调用模型",
                             pending.request.request_id)
            return {
                "state": STATE_OK,
                "summary": local_script_summary,
                "recommendation": "unsure",
                "origin": "本地脚本摘要（未调用模型）",
                "detail": "本地脚本摘要（未调用模型）",
                "context_used": "no",
                "context_reason": "local_heredoc",
            }
        intent = None
        context_reason = "not_attempted"
        advisor = self._advisor
        if advisor is None or not advisor.enabled:
            context_reason = "advisor_disabled"
            result = {"state": STATE_DISABLED,
                      "note": "未开启模型建议，只能展示规则层能讲准的事实。"}
        elif "ai_judgement" not in self._approval.authorized_scopes():
            context_reason = "unauthorized"
            result = {"state": STATE_UNAUTHORIZED,
                      "note": "尚未授权模型建议，只能展示规则层事实。"}
        else:
            gap = advisor.missing()
            if gap:
                context_reason = "no_key"
                result = {"state": STATE_NO_KEY,
                          "note": "未配 key，无法做语义复核；仍可查看规则事实。"}
            else:
                if context_enabled:
                    context_reasons: list[str] = []
                    intent = await asyncio.to_thread(
                        read_agent_intent,
                        pending.request.agent,
                        pending.request.transcript_path,
                        tool_use_id=pending.request.tool_use_id,
                        tool_name=pending.request.tool_name,
                        command=_command_of(pending.request),
                        tool_input_digest=getattr(pending.request,
                                                  "tool_input_digest", ""),
                        turn_id=getattr(pending.request, "turn_id", ""),
                        reason_out=context_reasons,
                    )
                    context_reason = (context_reasons[0] if context_reasons
                                      else ("ok" if intent else "unavailable"))
                    if intent is None:
                        result = {
                            "state": "no_context",
                            "note": self._context_unavailable_note(context_reason),
                        }
                else:
                    context_reason = "disabled"
                if not context_enabled or intent is not None:
                    loop = asyncio.get_running_loop()
                    explain_kwargs = dict(
                        tool_name=pending.request.tool_name,
                        command=_command_of(pending.request),
                        cwd=pending.request.working_directory or "",
                        severity=pending.severity,
                        rule=pending.rule,
                        action_class=pending.action_class,
                        facts=await asyncio.to_thread(local_facts_for, pending),
                        uncertainty_reasons=pending.uncertainty_reasons,
                        dry_run=bool(getattr(pending.analysis, "dry_run", False)),
                        intent=intent,
                    )
                    try:
                        if self._advice_pool is not None:
                            review = await loop.run_in_executor(
                                self._advice_pool,
                                lambda: advisor.explain(**explain_kwargs),
                            )
                        else:
                            review = await asyncio.to_thread(
                                advisor.explain, **explain_kwargs)
                        result = review.as_dict()
                        if not intent:
                            for key in ("task_evidence", "necessity", "alignment"):
                                result[key] = ""
                        if (intent and result.get("task_evidence")
                                and not _task_evidence_supported(
                                    result["task_evidence"], intent)):
                            result["task_evidence"] = ""
                            result["evidence_rejected"] = "yes"
                        if review.state != STATE_OK:
                            result["note"] = (
                                "模型复核失败，只展示规则层能讲准的事实。"
                            )
                        elif review.detail:
                            result["note"] = (
                                "模型返回格式不完整，已展示可读部分；请勿当作决定依据。"
                            )
                    except Exception as exc:  # noqa: BLE001  解释失败不能炸掉审批入口
                        self.logger.warning("解释复核异常（{}）", type(exc).__name__)
                        result = {"state": STATE_ERROR,
                                  "note": "模型复核失败，只展示规则层事实。"}
        result["context_used"] = "yes" if intent else "no"
        result["context_reason"] = context_reason
        self.logger.info("解释复核请求 {}：state={} model={} context={} reason={}",
                         pending.request.request_id, result.get("state", ""),
                         result.get("model", ""), result["context_used"],
                         context_reason)
        return result

    async def _settle_approval_card(self, pending: Any) -> None:
        """用户点完（或到期）后把卡片改成结果态，并清掉按钮防重复点。"""
        request = pending.request
        if not pending.card_id:
            return
        if pending.decided_by == DECIDED_BY_TERMINAL:
            note = "已在 Agent 终端处理，这张插件审批卡已同步结束。"
        elif pending.decided_by == DECIDED_BY_USER:
            if request.tool_name == PLAN_REVIEW_TOOL:
                note = ("已批准计划，Claude Code 已退出计划模式。"
                        if pending.decision == APPROVE_ALLOW
                        else "已拒绝，继续留在计划模式修改计划。")
            else:
                note = ("已允许，Claude Code 继续执行。"
                        if pending.decision == APPROVE_ALLOW
                        else "已拒绝，这次调用被中止。")
        elif pending.decided_by == DECIDED_BY_AI:
            # L2 只可能自动 allow。文案必须点明"凭你的授权"，不能写成插件自己的决定。
            # **两处都不写内部词**：不写"L2"（层级名），也不用审计那一版
            # 授权溯源（``v1:ai_judgement,auto_decide by=user``）——那是给
            # 事后对账的精确写法，印在卡片上就是让用户猜配置键名。
            # P2：与通知同一套三行。授权溯源与模型名进审计，不上屏。
            note = auto_allow_notice(
                tool_name=pending.request.tool_name or "",
                command=_command_of(pending.request),
                reason=pending.judge_reason or "",
                rule=pending.rule or "",
            )
        else:
            # 到期：只陈述事实——宿主自己处理的，我们没做判断。
            # **不许出现"已自动拒绝"**，那是把宿主的决定安到插件头上。
            note = "已过期：宿主已自行处理，本插件未做判断。"
        try:
            card = self.ctx.get_card(pending.card_id)
            await card.update(html=build_result_html(note), summary=note[:60], actions={})
        except CardSubmissionError as exc:
            self.logger.warning("审批结果卡片更新失败（{}）：请求 {}",
                                exc, request.request_id)
        self._approval.mark_announced(request.request_id)

    # ── 让 Yui 查问本机编码 Agent 的活动（0.6.27）─────────────────────────
    #
    # **为什么是 ``@llm_tool`` 而不是 ``@plugin_entry``**：主对话模型不直接调
    # plugin_entry——那要经喵能力分派（Yui 调 dispatch_task → 喵能力侧模型挑
    # 入口 → 才轮到我们）。本机日志佐证：Yui 的工具表里 ``agent_deskmate``
    # 出现 0 次。而这个用例正是官方文档「克制使用」例外里那句
    # 「**必须**让主对话模型直接调用的能力」——用户当场问、Yui 当场答。
    #
    # 取舍全文见 ``05-任务与实验/TASK-2026-11-27-Yui查问编码Agent活动-取舍待拍板.md``。
    #
    # **只收一句 question，不收 id**：``prompts_task_tools.py`` 的 docstring
    # 写明主对话会话几轮就换一次，给它 id 它记不住。
    #
    # **main_server 重启后它会失效且插件探不到**（``tool_registry`` 是
    # ``LLMSessionManager`` 的内存属性）。恢复靠重载插件——注册只在启动时
    # 做一次。文档原话：「插件没有合规的办法探测 main_server 是否重启过」。

    def _recent_decisions(self, limit: int = 20) -> list[dict]:
        """最近的审批决定，**最新在前**。没有审批服务就空表。

        走 ``ApprovalGateway.audit_rows()`` 而不是读 audit.jsonl：那份
        本来就在内存里（``_audit`` 列表，审计写入时同步append），再开一次
        文件 I/O 只会多一条能失败的路径，而这个工具跑在 LLM 工具调用里——
        它一抛，Yui 那边看到的就是工具调用失败。

        ``limit`` 取 20 而不是全部：摘要里只回 ``AUDIT_MAX``（4）条，
        多取只是白白多算。而且这个列表会随会话数增长，全量搬过来等于
        每次调用都重建一份用不到的副本。

        **必须放在 ``@llm_tool`` 装饰器之前**：插到装饰器和它的函数中间，
        装饰器就套到本方法上了——``ask_coding_agents`` 会静默丢失工具元数据，
        而症状是"工具消失了"，查起来要绕一圈。
        """
        if self._approval is None:
            return []
        try:
            return self._approval.audit_rows()[:limit]
        except Exception as exc:  # noqa: BLE001  这是旁路信息，不该让工具调用失败
            self.logger.warning("取最近决定失败（{}），本轮不答这类问题",
                                type(exc).__name__)
            return []

    @llm_tool(
        name=TOOL_NAME,
        description=TOOL_DESCRIPTION,
        parameters=TOOL_PARAMETERS,
        timeout=TOOL_TIMEOUT,
        # role=None：对所有猫娘可见。换角色不该让这个工具消失。
    )
    async def ask_coding_agents(self, *, question: str = "", **_):
        """本机编码 Agent 在干什么。**只读内存，不碰 jsonl**。

        v1 只用 tracker 的会话状态 + 审批快照 + 最近通知流水——这三样已经
        覆盖"在跑 / 在等 / 刚发生"。jsonl 冷数据路径**刻意不做**：
        "三天前干了什么"是另一个问题，需要一份懒建索引，混进来只会让这版
        两边都验不透。

        ``question`` 收下来但**不解析**——那是模型的事。我们给它事实，
        它自己组织语言。在这儿做意图判断就等于再造一个路由器，
        而误判的代价是 Yui 答非所问。

        2026-11-29 方向三 3b：多给一样事实——**最近的放行/拒绝决定**
        （``audit_rows()``，仍是内存）。在此之前这个工具答不了"刚才那条
        怎么就让它跑了"，用户只能自己去翻 audit.jsonl。
        """
        if self._approval is None and self._tracker is None:
            return Ok({"answer": empty_answer()})

        sessions = []
        if self._tracker is not None:
            sessions = list(self._tracker.sessions())
        approvals = (self._approval.snapshot()
                     if self._approval is not None else [])
        answer = summarize(
            sessions=sessions, approvals=approvals,
            notices=self._recent_notice_lines(), now=time.time(),
            # 「项目名怎么给模型」。默认给末级目录名——用户在问"我在弄
            # 哪个项目"，没这个名字她答不了。想更严就设成 label
            # （只说「项目 A」）。见 ``agentquery._scrub`` 与 README。
            workspace_mode=_workspace_mode_of(self._last_config),
            # 最近的放行/拒绝决定（2026-11-29 方向三 3b）。回答"刚才那条
            # 怎么就让它跑了"——在此之前事后追问没有入口，用户只能去翻
            # audit.jsonl。**只回谁决定的/什么档/凭什么，不带命令原文**
            # （见 ``agentquery._audit_line``）。
            audit=self._recent_decisions(),
        )
        # 一条活动都没有时，**明确说"没有"**——让 Yui 能直接答"没有"，
        # 而不是拿着一份空摘要编。这是用户点名的验收项：误报和漏报
        # 在这个工具上一样贵。
        if not sessions and not approvals:
            answer = empty_answer()
        return Ok({"answer": answer})

    # ── AgentHUD 视图探针（2026-11-27，create_view 首次接入）────────────────
    #
    # **这三个入口是探针，不是产品功能。** 它们验证的是宿主 11-27 新增的
    # ``ctx.create_view()``：视图弹不弹得出来、按钮回调拿不拿得到 args、
    # 关掉之后 update 会不会把视图重新拉出来。验完就留着——它无害
    # （一张不对应任何真实请求的假卡），而且是以后真做 AgentHUD 时的回归基线。
    #
    # 和审批卡那条路的区别，一句话：**审批卡进聊天，视图进 AgentHUD 的
    # 插件内容页签**。所以它不继承审批卡的任何状态——没有 pending、
    # 没有回填、没有到期。用户点哪个都只是改这张卡自己。
    #
    # 三处 id 必须完全一致（``actions`` 的 ``entry`` / ``@ui.action(id=)`` /
    # ``@plugin_entry(id=)``），对不上就是按钮点了没反应。
    #
    # ⚠️ **插在这里的教训**：这三个入口原本插在 ``approval_decide`` 的装饰器
    # 与它的 ``async def`` 之间，结果那对装饰器落到了 ``view_probe`` 头上——
    # ``view_probe`` 的 meta.id 变成 ``approval_decide``，而真正的
    # ``approval_decide`` 一个装饰器都没有。表现是「view_probe 没注册」
    # 加「审批按钮莫名其妙还能用」。**往装饰器堆旁边插代码，先看一眼
    # 装饰器归属哪个 def。**
    #
    # ⚠️ **2026-11-28 加了开发开关**（深审 I 条）：SDK 里每插件每角色
    # **只有一个活动视图**，谁调探针都会顶掉「在等你」面板，而
    # ``_waiting_view_id`` 还指着旧 id——面板看着不动，或者更糟，
    # 之后某次 update 落到探针那张上。默认关掉之后没人能误触它。
    # **验完记得关回去**：开着的时候它一直在抢那个唯一视图位。

    def _probe_enabled(self) -> bool:
        """视图探针的开发开关。``[agent_deskmate.debug].view_probe``，默认关。

        为什么不删这个入口：它是 0.6.26 四按钮唯一的真机验证入口
        （``ctx.create_view`` 首次接入那轮全靠它）。删了就没法验。
        但**默认必须关**——SDK 里每插件每角色只有一个活动视图，
        开着的时候任何人调它都会顶掉「在等你」面板。
        """
        if self._probe_on is None:
            self._probe_on = _to_bool(
                _debug_section(self._last_config).get("view_probe"), False)
        return self._probe_on

    @ui.action(id=ENTRY_VIEW_PROBE, label=tr(
        "entry.view_probe.name", default="AgentHUD 视图探针"))
    @plugin_entry(
        id=ENTRY_VIEW_PROBE,
        name=tr("entry.view_probe.name", default="AgentHUD 视图探针"),
        description=tr(
            "entry.view_probe.description",
            default="在 AgentHUD 的插件内容页签里弹一张假审批卡（允许 / 拒绝 / "
                    "关掉），用来验证 ctx.create_view：视图能不能弹出、按钮回调"
                    "能不能拿到 args 并改卡片。不对应任何真实请求，点哪个都不"
                    "影响 Claude Code。",
        ),
    )
    async def view_probe(self, _ctx: dict | None = None):
        """弹探针视图。**每调一次换一个新 view_id**（宿主语义：替换旧实例）。

        **开发开关关着时直接拒绝**：它抢的是每插件每角色唯一的活动视图位，
        误触一次就把「在等你」面板顶掉了。见 ``_probe_enabled``。
        """
        if not self._probe_enabled():
            return Err(SdkError(
                "视图探针没开。它是开发期验证 ctx.create_view 用的，"
                "开着会占掉 AgentHUD 里唯一的活动视图位（把「在等你」面板"
                "顶掉）。要验就把 [agent_deskmate.debug].view_probe 设成 "
                "true，**验完记得关回去**。"))
        probe_id = new_probe_id()
        try:
            view = await self.ctx.create_view(
                title="同桌猫 · 视图探针",
                html=build_view_html(probe_id),
                css=VIEW_CSS,
                actions=build_view_actions(probe_id),
                summary=f"AgentHUD 视图探针 {probe_id}",
            )
        except CardSubmissionError as exc:
            # 提交失败≠没执行：宿主本地队列拒了它。探针要把这个分清楚，
            # 不然"没弹出来"会被误读成"create_view 不好使"。
            self.logger.warning("视图探针提交失败（{}）：{}",
                                type(exc).__name__, exc)
            return Err(SdkError(f"视图没提交成功：{exc}"))
        self.logger.info("视图探针已弹出 {}（探针 {}）", view.id, probe_id)
        return Ok({"message": f"探针视图已弹出（编号 {probe_id}）",
                   "view_id": view.id})

    @ui.action(id=ENTRY_VIEW_DECIDE, label=tr(
        "entry.view_probe_decide.name", default="探针按钮回调"))
    @plugin_entry(
        id=ENTRY_VIEW_DECIDE,
        name=tr("entry.view_probe_decide.name", default="探针按钮回调"),
        description=tr(
            "entry.view_probe_decide.description",
            default="视图探针上「允许 / 拒绝」的落点：把收到的参数原样回显到"
                    "同一张视图上。正常不会手动调用它。",
        ),
    )
    async def view_probe_decide(self, probe_id: str, decision: str,
                                _ctx: dict):
        """按钮回调。**这条就是用户要验的第三条**：args 到不到得了、能不能改卡。

        ``_ctx`` 由宿主给，视图回调里带 ``view_id`` 与 ``lanlan_name``。
        ``get_view()`` 只恢复发送句柄、不读内容——所以改卡片靠的是
        ``update()``，而句柄必须从回调里拿（插件自己不记 view_id：
        视图不持久化，记了下次运行也对不上）。
        """
        if not self._probe_enabled():
            # 探针关着的时候，屏幕上不该有它的按钮；真有（宿主缓存了旧视图）
            # 也让它落空，不要把「在等你」那张顶掉。
            return Err(SdkError("视图探针没开（见 view_probe 的说明）"))
        view_id = _ctx.get("view_id") if isinstance(_ctx, dict) else None
        if not view_id:
            # 宿主没给 view_id：这是契约被破坏，不是"视图关了"。
            # 明确报出来，别让按钮显示一个莫名的成功。
            self.logger.warning("视图回调没拿到 view_id（_ctx={}）",
                                sorted(_ctx) if isinstance(_ctx, dict) else _ctx)
            return Err(SdkError("宿主没给 view_id，改不了这张卡"))
        lanlan = _ctx.get("lanlan_name") if isinstance(_ctx, dict) else None
        try:
            view = self.ctx.get_view(view_id, target_lanlan=lanlan)
            await view.update(
                html=build_probe_result_html(probe_id=probe_id, decision=decision,
                                       view_id=view_id,
                                       lanlan_name=lanlan or ""),
                summary=f"探针 {probe_id}：{decision}",
                # actions={} 清空按钮——和审批卡"已决定"同一个形状：
                # 决定完了还留着一排可点的按钮，用户会以为还能改。
                actions={},
            )
        except CardSubmissionError as exc:
            self.logger.warning("视图探针更新失败（{}）：{}",
                                type(exc).__name__, exc)
            return Err(SdkError(f"参数收到了，但卡片没改成：{exc}"))
        self.logger.info("视图探针回调 {}：decision={} probe={}",
                         view_id, decision, probe_id)
        return Ok({"message": f"已{decision}，卡片已更新"})

    @ui.action(id=ENTRY_VIEW_CLOSE, label=tr(
        "entry.view_probe_close.name", default="关掉探针视图"))
    @plugin_entry(
        id=ENTRY_VIEW_CLOSE,
        name=tr("entry.view_probe_close.name", default="关掉探针视图"),
        description=tr(
            "entry.view_probe_close.description",
            default="视图探针上「关掉」的落点：结束这次显示实例，验证 close "
                    "之后的 update 不会把视图重新拉出来。",
        ),
    )
    async def view_probe_close(self, probe_id: str, _ctx: dict):
        """``close()`` 结束的是**这次显示实例**，不是插件业务。

        宿主语义：关掉之后 ``update()`` 照旧提交得动，但**不会重新打开**
        也不会抢焦点。这条探针顺手验这件事——先 close 再 update 一行字，
        用户看不到那行字就说明语义和我们理解的一致。
        """
        if not self._probe_enabled():
            return Err(SdkError("视图探针没开（见 view_probe 的说明）"))
        view_id = _ctx.get("view_id") if isinstance(_ctx, dict) else None
        if not view_id:
            return Err(SdkError("宿主没给 view_id，关不掉这张卡"))
        lanlan = _ctx.get("lanlan_name") if isinstance(_ctx, dict) else None
        try:
            view = self.ctx.get_view(view_id, target_lanlan=lanlan)
            await view.close()
            # close 之后照样发一次 update：**看不到才对**。
            # 看得到就说明宿主会因 update 重新打开，那我们对语义的理解是错的。
            await view.update(html=build_closed_html(probe_id),
                              summary=f"探针 {probe_id}：已关掉")
        except CardSubmissionError as exc:
            self.logger.warning("视图探针关闭失败（{}）：{}",
                                type(exc).__name__, exc)
            return Err(SdkError(f"没关成：{exc}"))
        self.logger.info("视图探针已关闭 {}（探针 {}）", view_id, probe_id)
        return Ok({"message": "已关掉"})

    @ui.action(id=INPUT_GUARD_DECIDE_ENTRY, label=tr(
        "entry.input_guard_decide.name", default="决定本次键鼠操作"))
    @plugin_entry(
        id=INPUT_GUARD_DECIDE_ENTRY,
        name=tr("entry.input_guard_decide.name", default="决定本次键鼠操作"),
        description=tr(
            "entry.input_guard_decide.description",
            default="只决定当前这一次键鼠操作；不记住权限、不跨会话复用。",
        ),
    )
    async def input_guard_decide(self, incident_id: str, decision: str,
                                 input_digest: str, _ctx: dict):
        if (not isinstance(_ctx, dict) or not self._waiting_view_id
                or _ctx.get("view_id") != self._waiting_view_id):
            return Err(SdkError("键鼠授权必须来自当前任务卡视图"))
        if decision not in {"allow", "deny"}:
            return Err(SdkError("未知的键鼠授权决定"))
        if getattr(self, "_input_guard", None) is None:
            return Err(SdkError("输入防护尚未启动"))
        if decision == "allow":
            result = self._input_guard.authorize_once(
                incident_id, expected_digest=input_digest)
        else:
            result = self._input_guard.deny(incident_id)
        if result in {"unknown", "expired", "audit-failed"} or (
                decision == "allow" and result != "resolved"):
            return Err(SdkError("这次键鼠请求未获允许：已失效、摘要不匹配、超时或审计不可用"))
        await self._sync_waiting_view(time.time(), lanlan=_lanlan_of(_ctx))
        return Ok({"message": "已允许这一次" if decision == "allow" else "已拒绝并停止本轮"})

    @ui.action(id=INPUT_GUARD_REVOKE_ENTRY, label=tr(
        "entry.input_guard_revoke.name", default="撤销键鼠授权"))
    @plugin_entry(
        id=INPUT_GUARD_REVOKE_ENTRY,
        name=tr("entry.input_guard_revoke.name", default="撤销键鼠授权"),
        description=tr(
            "entry.input_guard_revoke.description",
            default="撤销后续键鼠授权；没有可信停止确认时不会宣称正在执行的操作已停止。",
        ),
    )
    async def input_guard_revoke(self, incident_id: str, _ctx: dict):
        if (not isinstance(_ctx, dict) or not self._waiting_view_id
                or _ctx.get("view_id") != self._waiting_view_id):
            return Err(SdkError("键鼠收权必须来自当前任务卡视图"))
        if getattr(self, "_input_guard", None) is None:
            return Err(SdkError("输入防护尚未启动"))
        result = self._input_guard.revoke(incident_id, reason="用户从任务卡撤销授权")
        if result == "unknown":
            return Err(SdkError("这次键鼠请求已结束"))
        await self._sync_waiting_view(time.time(), lanlan=_lanlan_of(_ctx))
        return Ok({"message": "已撤销后续授权；停止状态以可信层确认为准"})

    @ui.action(id=SECURITY_ALERT_ACK_ENTRY, label=tr(
        "entry.security_alert_ack.name", default="确认已知晓安全告警"))
    @plugin_entry(
        id=SECURITY_ALERT_ACK_ENTRY,
        name=tr("entry.security_alert_ack.name", default="确认已知晓安全告警"),
        description=tr(
            "entry.security_alert_ack.description",
            default="只确认你已看到告警；不代表操作已执行、已停止或已修复。",
        ),
    )
    async def security_alert_ack(self, alert_id: str, version: int, _ctx: dict):
        if (not isinstance(_ctx, dict) or not self._waiting_view_id
                or _ctx.get("view_id") != self._waiting_view_id):
            return Err(SdkError("安全告警确认必须来自当前任务卡视图"))
        if not isinstance(alert_id, str) or not alert_id or len(alert_id) > 80:
            return Err(SdkError("安全告警标识无效"))
        if isinstance(version, bool) or not isinstance(version, int):
            return Err(SdkError("安全告警版本无效"))
        if getattr(self, "_security_alerts", None) is None:
            return Err(SdkError("安全告警服务尚未启动"))
        result = self._security_alerts.acknowledge(
            alert_id, expected_version=version)
        if result != "acknowledged":
            return Err(SdkError("这条安全告警已失效、版本已变化或审计不可用"))
        await self._sync_waiting_view(time.time(), lanlan=_lanlan_of(_ctx))
        return Ok({"message": "已确认知晓；告警不代表操作已停止或已修复"})

    @ui.action(id=HUB_TOGGLE_ENTRY, label=tr(
        "entry.hub_toggle_card.name", default="展开或收起任务卡"))
    @plugin_entry(
        id=HUB_TOGGLE_ENTRY,
        name=tr("entry.hub_toggle_card.name", default="展开或收起任务卡"),
        description=tr(
            "entry.hub_toggle_card.description",
            default="切换 Hub 卡片展开状态并立即刷新；不改变会话或通知状态。",
        ),
    )
    async def hub_toggle_card(self, agent: str, session: str,
                              expanded: bool, _ctx: dict):
        if not isinstance(expanded, bool):
            return Err(SdkError("任务卡展开状态无效"))
        if (not isinstance(agent, str) or not isinstance(session, str)
                or not agent or not session or len(agent) > 256 or len(session) > 256):
            return Err(SdkError("任务卡会话标识无效"))
        card_open = getattr(self, "_hub_card_open", None)
        if card_open is None:
            card_open = self._hub_card_open = {}
        key = (agent, session)
        card_open[key] = not expanded
        if len(card_open) > 256:
            card_open.pop(next(iter(card_open)))
        await self._sync_waiting_view(time.time(), lanlan=_lanlan_of(_ctx))
        return Ok({"message": "已展开任务卡" if not expanded else "已收起任务卡"})

    @ui.action(id=HUB_DISMISS_ENTRY, label=tr(
        "entry.hub_dismiss_card.name", default="关闭或忽视任务卡"))
    @plugin_entry(
        id=HUB_DISMISS_ENTRY,
        name=tr("entry.hub_dismiss_card.name", default="关闭或忽视任务卡"),
        description=tr(
            "entry.hub_dismiss_card.description",
            default="只隐藏 Hub 卡片，不终止会话、不抑制通知；待决审批与错误卡不可隐藏。",
        ),
    )
    async def hub_dismiss_card(self, agent: str, session: str, mode: str,
                               _ctx: dict):
        """关闭当前卡片，或限时忽视；必须来自当前 Hub 视图。"""
        if not isinstance(mode, str) or mode not in {"close", "snooze"}:
            return Err(SdkError("未知的任务卡操作"))
        if (not isinstance(_ctx, dict) or not self._waiting_view_id
                or _ctx.get("view_id") != self._waiting_view_id):
            return Err(SdkError("任务卡操作必须来自当前 Hub 视图"))
        if (not isinstance(agent, str) or not isinstance(session, str)
                or not agent or not session or len(agent) > 256 or len(session) > 256):
            return Err(SdkError("任务卡会话标识无效"))
        tracker_sessions = list(self._tracker.sessions()) if self._tracker else []
        cards = session_cards(
            approvals=self._approval.snapshot() if self._approval else [],
            sessions=tracker_sessions, now=time.time(), max_sessions=None,
            stopped_retention=_hub_card_retention(
                getattr(self, "_last_config", {}) or {}),
            background_silence_seconds=_background_silence_seconds(
                getattr(self, "_last_config", {}) or {}))
        card = next((item for item in cards
                     if item.agent == agent and item.session == session), None)
        if card is None:
            return Ok({"message": "这张卡片已经不在 Hub 中"})
        if not card.manageable:
            return Err(SdkError("待决审批与错误卡必须保持可见，不能隐藏"))
        dismissals = getattr(self, "_hub_dismissals", None)
        if dismissals is None:
            dismissals = self._hub_dismissals = {}
        # 有界保存展示状态；关闭卡在新活动出现时恢复，忽视卡到期恢复。
        if len(dismissals) >= 256 and (agent, session) not in dismissals:
            dismissals.pop(next(iter(dismissals)))
        dismissals[(agent, session)] = HubDismissal(
            mode=mode, activity=card.activity_signature(),
            until=time.time() + HUB_SNOOZE_SECONDS if mode == "snooze" else 0.0)
        self.logger.info("Hub 卡片已{}（agent={}，session={}）",
                         "关闭" if mode == "close" else "忽视 15 分钟", agent, session)
        await self._sync_waiting_view(time.time(), lanlan=_lanlan_of(_ctx))
        return Ok({"message": "已隐藏卡片；可点“撤销并恢复”恢复"})

    @ui.action(id=HUB_CONFIRM_BACKGROUND_END_ENTRY, label=tr(
        "entry.hub_confirm_background_end.name", default="确认后台已结束"))
    @plugin_entry(
        id=HUB_CONFIRM_BACKGROUND_END_ENTRY,
        name=tr("entry.hub_confirm_background_end.name", default="确认后台已结束"),
        description=tr(
            "entry.hub_confirm_background_end.description",
            default="仅确认已超时的后台状态已结束；不终止 Agent，之后按正常完成确认规则收尾。",
        ),
    )
    async def hub_confirm_background_end(self, agent: str, session: str,
                                         _ctx: dict):
        """用户确认静默超时的后台状态；只解除完成闸门，不终止会话。"""
        if (not isinstance(_ctx, dict) or not self._waiting_view_id
                or _ctx.get("view_id") != self._waiting_view_id):
            return Err(SdkError("任务卡操作必须来自当前 Hub 视图"))
        if (not isinstance(agent, str) or not isinstance(session, str)
                or not agent or not session or len(agent) > 256 or len(session) > 256):
            return Err(SdkError("任务卡会话标识无效"))
        if self._tracker is None:
            return Err(SdkError("进度状态机还没启动"))
        config = getattr(self, "_last_config", {}) or {}
        now = time.time()
        cards = session_cards(
            approvals=self._approval.snapshot() if self._approval else [],
            sessions=list(self._tracker.sessions()), now=now, max_sessions=None,
            stopped_retention=_hub_card_retention(config),
            background_silence_seconds=_background_silence_seconds(config))
        card = next((item for item in cards
                     if item.agent == agent and item.session == session), None)
        if card is None or not card.manageable or not card.background_stale:
            return Err(SdkError("这张卡片没有超时的后台状态可确认"))
        if not self._tracker.confirm_background_clear(
                agent, session, now, _background_silence_seconds(config)):
            return Err(SdkError("后台状态已更新，请以当前卡片为准"))
        self.logger.info("用户确认后台状态已结束（agent={}，session={}）",
                         agent, session)
        await self._sync_waiting_view(now, lanlan=_lanlan_of(_ctx))
        return Ok({"message": "已确认后台结束；若有未完成的回合，将按正常完成确认规则收尾"})

    @ui.action(id=HUB_RESTORE_CARD_ENTRY, label=tr(
        "entry.hub_restore_card.name", default="恢复这张任务卡"))
    @plugin_entry(
        id=HUB_RESTORE_CARD_ENTRY,
        name=tr("entry.hub_restore_card.name", default="恢复这张任务卡"),
        description=tr(
            "entry.hub_restore_card.description",
            default="从已忽视卡片区恢复一张卡，不改变会话或通知状态。",
        ),
    )
    async def hub_restore_card(self, agent: str, session: str, _ctx: dict):
        # 恢复只改本地隐藏状态，不终止会话、不抑制通知。Hub 刷新或插件重载后，
        # 旧卡片可能仍携带上一轮 view_id；不能用它否决用户的恢复意图。
        if (not isinstance(agent, str) or not isinstance(session, str)
                or not agent or not session or len(agent) > 256 or len(session) > 256):
            return Err(SdkError("任务卡会话标识无效"))
        dismissals = getattr(self, "_hub_dismissals", None)
        restored = bool(dismissals and dismissals.pop((agent, session), None))
        await self._sync_waiting_view(time.time(), lanlan=_lanlan_of(_ctx))
        return Ok({"message": "已恢复这张卡片" if restored else "这张卡片已经恢复"})

    @ui.action(id=HUB_RESTORE_ACTION, label=tr(
        "entry.hub_restore_cards.name", default="恢复隐藏的任务卡"))
    @plugin_entry(
        id=HUB_RESTORE_ACTION,
        name=tr("entry.hub_restore_cards.name", default="恢复隐藏的任务卡"),
        description=tr(
            "entry.hub_restore_cards.description",
            default="撤销 Hub 卡片的关闭与限时忽视，不改变会话或通知状态。",
        ),
    )
    async def hub_restore_cards(self, _ctx: dict):
        # 与单张恢复相同：允许重载 / 刷新前的旧 Hub 卡片完成恢复。
        dismissals = getattr(self, "_hub_dismissals", None)
        restored = len(dismissals) if dismissals else 0
        if dismissals is not None:
            dismissals.clear()
        await self._sync_waiting_view(time.time(), lanlan=_lanlan_of(_ctx))
        return Ok({"message": f"已恢复 {restored} 张隐藏卡片"})

    @ui.action(id="approval_decide", label=tr("entry.approval_decide.name", default="审批决定"))
    @plugin_entry(
        id="approval_decide",
        name=tr("entry.approval_decide.name", default="审批决定"),
        description=tr(
            "entry.approval_decide.description",
            default="审批卡片的按钮落点：把用户点的「允许 / 拒绝」回填给正在等待的 "
                    "Agent。正常不会手动调用它。",
        ),
    )
    async def approval_decide(self, request_id: str, decision: str, _ctx: dict,
                              *, scope: str = "once", option: str = ""):
        """卡片按钮的落点。幂等：重复点击只有第一次算数。

        ``scope`` 是 AgentHUD 任务卡那四个按钮带来的（0.6.26）：

        - ``once`` —— 只这一次（默认，聊天里那张卡一直是这个）
        - ``session`` —— 这件事里都允许：同会话同形状的下次不问了
        - ``always`` —— 始终允许：同形状的以后不问了

        **规则在 resolve 之后写**：请求已经解决才记"下次别再问"。
        顺序反了会出现"卡片点了没用、规则却记上了"。

        规则表只收可恢复类——`~` / 盘根 / 系统目录 / 工作区外 / 无界通配符 /
        `.git` 一律不进（`allowrules.rule_key` 里那道墙）。所以对那些点
        「始终允许」，这一次照旧放行，下一次照旧问。
        """
        if self._approval is None:
            return Err(SdkError("审批服务未运行"))
        if not isinstance(_ctx, dict) or not str(_ctx.get("card_id") or "").strip():
            return Err(SdkError("审批决定必须来自卡片（缺少 card_id），已拒绝执行"))
        outcome = self._approval.resolve(request_id, decision, decided_by=DECIDED_BY_USER,
                                         option=option)
        if outcome == "resolved" and decision == APPROVE_ALLOW:
            # 只在真的解决了之后记。``grant_rule`` 自己还会再判一次类别，
            # 不够格的它会原样返回 resolved——那正是"放行但不记"。
            self._approval.grant_rule(request_id, scope)
        if outcome == "unknown":
            return Err(SdkError("找不到这个审批请求（可能已过期并被清理）"))
        if outcome == "expired":
            # 过期卡片：不回填，明确告诉用户这条已经不算数了。
            return Ok({"message": "这条已过期（宿主已自行处理），不再回填"})
        if outcome == "already-resolved":
            return Ok({"message": "这个请求已经决定过了"})
        return Ok({"message": "已允许" if decision == APPROVE_ALLOW else "已拒绝"})

    @ui.action(id="approval_explain", label=tr("entry.approval_explain.name", default="这是什么"))
    @plugin_entry(
        id="approval_explain",
        name=tr("entry.approval_explain.name", default="这是什么"),
        description=tr(
            "entry.approval_explain.description",
            default="在审批卡旁边追加一张说明卡：讲清这次请求是什么、后果与影响"
                    "范围、会话与工作目录、超时后会怎样。已配 key 并授权时，点按会"
                    "做一次语义复核，给出具体结论、任务依据、必要性、建议、理由与"
                    "替代做法，但不代你决定。Claude Code 与 Codex 均支持默认关闭的"
                    "任务上下文；无上下文时隐藏任务相关字段。原审批卡不会被替换，三个按钮始终可点。",
        ),
    )
    async def approval_explain(self, request_id: str, _ctx: dict):
        """「这是什么」按钮的落点：**追加**一条说明卡，原审批卡原地不动。

        2026-11-22 真机反馈（两轮）：

        * 第一轮：解释卡*替换*审批卡，按钮全被抢走，用户看完只能干等到期。
          修法是给解释卡补上按钮 + 「返回审批」。
        * 第二轮：补上去的「返回审批」在宿主侧直接报
          ``UI action 'approval_show' is not exposed by surface 'chat_card:…'``，
          用户卡在中间出不去；而且解释卡正文里还漏着 ``L0`` / ``critical`` /
          ``L2`` / ``onFailure`` 这些内部词（C5 同类缺陷）。

        所以这次不替换、不切换：**另发一条消息**。原审批卡的三个按钮
        始终可点，也就不需要「返回审批」和 ``approval_show`` 入口了——
        「切换」这个动作整个消失，比把它修靠谱。
        """
        if self._approval is None:
            return Err(SdkError("审批服务未运行"))
        pending = self._approval.find(request_id)
        if pending is None:
            return Err(SdkError("找不到这个审批请求（可能已过期并被清理）"))
        if pending.request.tool_name == PLAN_REVIEW_TOOL:
            # 计划审核有自己的语义：正文就是上下文，不需要转录定位，也不能
            # 回退成“未识别命令”。本地摘要零 API，避免模型把 Markdown 当 shell。
            explanation = plan_review_explanation(
                plan=pending.request.plan,
                agent=pending.request.agent,
                working_directory=pending.request.working_directory,
                session_id=pending.request.session_id,
                timeout_seconds=self._approval.timeout_seconds,
            )
            await self._show_explain_card(pending, explanation)
            return Ok(explanation)
        if not request_has_command(pending.request):
            # 文件路径、文件内容、搜索关键词都不是 shell 命令；用工具自身的
            # 语义解释，不再回退到“未识别命令”。
            explanation = tool_action_explanation(
                tool_name=pending.request.tool_name,
                tool_input=pending.request.tool_input,
                agent=pending.request.agent,
                working_directory=pending.request.working_directory,
                session_id=pending.request.session_id,
                timeout_seconds=self._approval.timeout_seconds,
            )
            await self._show_explain_card(pending, explanation)
            return Ok(explanation)
        advice = getattr(pending, "advice", None) or {}
        explanation = await asyncio.to_thread(
            explain_request,
            tool_name=pending.request.tool_name,
            tool_summary=pending.request.tool_summary,
            working_directory=pending.request.working_directory,
            rule=pending.rule,
            severity=pending.severity,
            command=_command_of(pending.request),
            # 完整命令原文（A 批 A1）：主卡只显示前 80 字，全文在这里。
            full_command=_command_of(pending.request),
            model_reason=advice.get("reason", ""),
            basis=advice.get("basis", ""),
            # 没接入模型/没签字时那句陈述。主卡不放它（正文四行），
            # 但用户点「这是什么」时该看到。
            model_note=(advice_text(advice.get("state", ADVICE_STATE_FALLBACK))
                        if advice.get("state") != ADVICE_STATE_READY else ""),
            # 2026-11-24 真机验收 §5.4：模型的结论从主卡撤到这里。
            # 主卡正文只留「删哪个文件 + 允许/拒绝分别会怎样」。
            # advice_state 一并传过来：结论的三道闸门（只有真拿到建议才可能是
            # "建议允许" / 命令超长时为空 / 第三态不显示）现在守在这个函数里。
            conclusion=advice.get("conclusion", ""),
            advice_state=advice.get("state", ADVICE_STATE_FALLBACK),
            session_id=pending.request.session_id,
            # E 批：卡片上「谁请求执行」「到期后由谁接手」按来源写。
            # 接 Codex 的 hooks 之后同一张卡会替 Codex 出现，那时还写着
            # Claude Code 就是错归因。
            agent=pending.request.agent,
            timeout_seconds=self._approval.timeout_seconds,
            verbosity=_verbosity_of(getattr(self, "_last_config", {}) or {}),
            # B7：执行者与上游从主卡搬进「这是什么」。
            subject=describe_actor(
                executor=pending.request.agent or "claude-code",
                requester_evidence="", requester=None,
            ),
            upstream=pending.request.upstream,
            uncertainty_reasons=pending.uncertainty_reasons,
            analysis=pending.analysis,
            target_missing=pending.target_missing,
        )
        # 目标不存在时本地事实已经足够，停止调用模型：让模型去解释一条
        # 空操作，只会生成“可能用于探针”这类没有证据的废话。
        if explanation.get("target_missing") == "yes":
            review: dict[str, str] = {}
        else:
            review = await self._explanation_review(pending)
        explanation["review_state"] = review.get("state", "")
        explanation["review_detail"] = review.get("detail", "")
        explanation["review_summary"] = review.get("summary", "")
        explanation["context_used"] = review.get("context_used", "no")
        explanation["review_task_evidence"] = review.get("task_evidence", "")
        explanation["review_necessity"] = review.get("necessity", "")
        explanation["review_alternative"] = review.get("alternative", "")
        explanation["review_evidence_rejected"] = review.get("evidence_rejected", "")
        if review.get("context_used") == "yes":
            alignment = review.get("alignment")
            if alignment:
                explanation["prompt_alignment"] = alignment
        else:
            # 没有对话上下文时，这两行不再用“无法核对 / 无法判断”占位。
            explanation["review_necessity"] = ""
            explanation.pop("prompt_alignment", None)
        explanation["review_origin"] = review.get("origin", "")
        explanation["review_retention"] = review.get("retention", "")
        explanation["review_reason"] = review.get("reason", "")
        recommendation = review.get("recommendation", "")
        explanation["review_model_recommendation"] = recommendation
        if recommendation in {"allow", "deny", "unsure"}:
            safe, conflict = safe_conclusion(
                recommendation, risk=pending.severity,
                action_class=pending.action_class, rule=pending.rule,
            )
            explanation["review_recommendation"] = (
                "unsure" if conflict or getattr(pending, "uncertain", False)
                else recommendation
            )
            rule_reasons: list[str] = []
            if conflict:
                rule_reasons.append("本地规则为高风险，未采纳模型的允许建议。")
            if getattr(pending, "uncertain", False):
                rule_reasons.append(
                    "命令解析不确定，未采纳模型的允许建议。"
                    if recommendation == "allow"
                    else "命令解析不确定，模型建议仅供复核。"
                )
            if rule_reasons:
                explanation["review_rule_reason"] = "；".join(rule_reasons)
        explanation["review_note"] = review.get("note") or (
            "仅基于命令与本地事实；是否还要保留，只有你能判断。"
        )
        explanation["rule_conclusion"] = _rule_conclusion(
            pending.rule, pending.severity, pending.action_class,
            unknown=explanation.get("unknown_commands") == "yes",
            uncertain=explanation.get("uncertain") == "yes",
        )
        await self._show_explain_card(pending, explanation)
        return Ok(explanation)

    async def _show_explain_card(self, pending: Any,
                                 explanation: dict[str, str]) -> None:
        """把说明卡发出去。**发不出去只记日志，界面给人话，不给人啃的错误。**

        同一个请求重复点「这是什么」时更新同一张卡，而不是越点越多。
        更新失败（卡被宿主收起了）就新开一张——用户点这个按钮必须看得到东西。

        **刻意不传 ``target_lanlan``**：审批卡是网关线程建的，那边也没有
        lanlan 可传，两边都用宿主的 current_lanlan 才不会指向不同的人。
        """
        html = build_explain_html(explanation)
        card_id = getattr(pending, "explain_card_id", None)
        try:
            if card_id:
                card = self.ctx.get_card(card_id)
                await card.update(html=html, summary=explanation["title"])
            else:
                card = await self.ctx.create_card(
                    html=html, css=CARD_CSS, summary=explanation["title"],
                )
                pending.explain_card_id = card.id
            return
        except Exception as exc:  # noqa: BLE001  见 docstring：绝不外泄内部报错
            # 日志里**连异常消息一起写**：``UI action ... is not exposed``
            # 这类信息只写类型名（RuntimeError）等于没写，排查时还是要去猜。
            self.logger.warning(
                "说明卡片{}失败（{}）：{}，尝试新开一张",
                "更新" if card_id else "创建", type(exc).__name__, exc,
            )
        if not card_id:
            # 第一次就失败：没有旧卡可更新，只能告诉用户"这个按钮暂时不可用"。
            await self._note_button_unavailable()
            return
        try:
            card = await self.ctx.create_card(
                html=html, css=CARD_CSS, summary=explanation["title"],
            )
            pending.explain_card_id = card.id
        except Exception as exc:  # noqa: BLE001  宿主层面的事，我们只能记
            self.logger.warning("说明卡片创建失败（{}）：{}",
                                type(exc).__name__, exc)
            await self._note_button_unavailable()

    async def _note_button_unavailable(self) -> None:
        """按钮点不动时，界面上只出现一句人话。

        宿主/内部异常（``UI action ... is not exposed by surface ...`` 这类）
        **不许直接显示给用户**：那是给我们排查用的，甩到界面上只会让人慌，
        而且什么都做不了。所以这里另发一张只有一句话的卡，真实原因进日志。
        """
        try:
            await self.ctx.create_card(
                html=build_result_html("这个按钮暂时不可用，请稍后再试。"),
                css=CARD_CSS, summary="同桌猫",
            )
        except Exception as exc:  # noqa: BLE001  连这句话都发不出去就只能记日志
            self.logger.warning("连「按钮不可用」提示都发不出去（{}）：{}",
                                type(exc).__name__, exc)

    # ── hook 装配（5a 实测：没人装 hook，卡片永远不来） ────────────────────

    # ── 设置面板 ───────────────────────────────────────────────────────────

    @ui.action(id="onboarding_test_card", label=tr(
        "entry.onboarding_test_card.name", default="弹一张测试卡"))
    @plugin_entry(
        id="onboarding_test_card",
        name=tr("entry.onboarding_test_card.name", default="弹一张测试卡"),
        description=tr(
            "entry.onboarding_test_card.description",
            default="在聊天里弹一张同桌猫测试卡，只验证 N.E.K.O 卡片显示；"
                    "不会执行命令、创建待审批、写审计或测试 Agent 审批连接。",
        ),
    )
    async def onboarding_test_card(self, **_):
        """发一张无副作用的展示卡；不进入审批状态机。"""
        if self._approval is None or not self._approval.running():
            return Err(SdkError("同桌猫没在运行，先启动插件再发测试卡。"))
        banner = (
            '<div style="margin-bottom:8px;padding:8px 10px;border-radius:8px;'
            'background:var(--neko-hud-subtle-bg,rgba(0,0,0,.06));'
            'border:1px solid var(--neko-popup-border-color,#e5e7eb);'
            'font-size:12px;line-height:1.5;overflow-wrap:anywhere">'
            '<strong>测试卡：不会执行命令，也不会创建待审批。</strong><br>'
            '只验证 N.E.K.O 卡片显示；下面的审批按钮不可用。'
            '</div>'
        )
        html = banner + build_card_html(
            subject="测试", tool_summary="Bash: npm test",
            session_id="onboarding-preview", working_directory=None,
            command="npm test", risk="notice", interactive=False,
        )
        try:
            card = await self.ctx.create_card(
                html=html, css=CARD_CSS, summary="同桌猫 · 测试卡",
            )
        except CardSubmissionError as exc:
            self.logger.warning("测试卡提交失败（{}）：{}",
                                type(exc).__name__, exc)
            return Err(SdkError(f"测试卡没提交成功：{exc}"))
        self.logger.info("测试卡已弹出 {}", card.id)
        return Ok({"message": "测试卡已发送；不会执行命令或创建待审批。",
                   "card_id": card.id})

    def _panel_hook_health(self) -> dict[str, object]:
        """同步读取 hook 配置；由 panel_context 丢到线程，避免慢盘卡住事件循环。"""
        approval = self._approval
        installed = installed_hook(settings_path(), self.data_path())
        health = classify_hook(installed, target=settings_path(),
                               expected_port=approval.port)
        health = refine_with_relay(
            health,
            script=installed.get("script") if installed else None,
            plugin_dir=self.plugin_dir,
        )
        hook_health = health.as_dict()
        end_installed = installed_hook(
            settings_path(), self.data_path(), event=SESSION_END_EVENT_NAME)
        end_health = classify_session_end_hook(
            end_installed, target=settings_path(),
            expected_port=approval.port)
        end_health = refine_with_relay(
            end_health,
            script=end_installed.get("script") if end_installed else None,
            plugin_dir=self.plugin_dir, feature="会话关闭",
        )
        hook_health["session_end"] = end_health.as_dict()
        stop_installed = installed_hook(
            settings_path(), self.data_path(), event=STOP_EVENT_NAME)
        stop_health = hookhealth.classify_stop_hook(
            stop_installed, target=settings_path(),
            expected_port=approval.port)
        stop_health = refine_with_relay(
            stop_health,
            script=stop_installed.get("script") if stop_installed else None,
            plugin_dir=self.plugin_dir, feature="后台任务",
        )
        hook_health["stop"] = stop_health.as_dict()
        guard_installed = installed_hook(
            settings_path(), self.data_path(), event=PRE_TOOL_EVENT_NAME)
        skill_installed = installed_hook(
            settings_path(), self.data_path(), event=PRE_SKILL_EVENT_NAME)
        guard_script = (guard_installed or {}).get("script")
        guard_current: bool | None = None
        if guard_script:
            guard_current = (
                relay_matches(
                    self.plugin_dir / INPUT_GUARD_SCRIPT_NAME, guard_script)
                and relay_matches(
                    self.plugin_dir / INPUT_GUARD_POLICY_NAME,
                    Path(guard_script).with_name(INPUT_GUARD_POLICY_NAME))
                and relay_matches(
                    self.plugin_dir / SECURITY_ALERT_SCRIPT_NAME,
                    Path(guard_script).with_name(SECURITY_ALERT_SCRIPT_NAME))
            )
        guard_health = classify_input_guard_hook(
            guard_installed,
            target=str(settings_path()),
            expected_port=approval.port,
            version_supported=input_guard_version_supported(claude_code_version()),
            script_current=guard_current,
            skill_installed=skill_installed,
            require_skill=True,
        )
        hook_health["input_guard"] = guard_health.as_dict()
        return hook_health

    def _panel_agent_snapshot(self, config: dict[str, Any]) -> tuple[list[dict[str, object]], dict[str, list[dict[str, object]]]]:
        """同步扫描本机 Agent 与会话元数据；只读，但可能碰慢盘/SQLite 锁。"""
        agents: list[dict[str, object]] = []
        agent_sessions: dict[str, list[dict[str, object]]] = {}
        try:
            home = Path(os.path.expanduser("~"))
            watch_cfg = _watch_section(config)
            # 网关库路径与观测循环**读同一份配置**，不另猜默认值——
            # 两边路径不一致时，面板会盘出一个观测循环根本没在读的库。
            gateway_db = _expand(watch_cfg.get("cc_switch_db"))
            projects_dir = _expand(watch_cfg.get("claude_projects_dir")) or (
                home / ".claude" / "projects")

            # 网关索引：给了它，网关侧 Agent 的状态才由事实决定
            # （dsh/opencode/copilot 都在网关里有账，不给就一律降成 conditional）。
            gateway_index: dict[str, int] = {}
            if gateway_db is not None:
                try:
                    gateway_index = gateway_app_types(gateway_db)
                except Exception as exc:
                    self.logger.warning(
                        "面板读网关 app_type 失败：{}", type(exc).__name__)
                    gateway_index = {}

            probes = discover_agents(home, gateway=gateway_index)
            agents = [probe.as_dict() for probe in probes if probe.reported]

            # 按 agent 盘会话。网关是共表，**必须按 app_type 过滤**，
            # 否则给 Codex 盘出来排第一的是 Claude Code 的会话
            # （实测本机：Claude 706 次 vs Codex 3 次）。
            for probe in probes:
                if not probe.reported:
                    continue
                try:
                    if probe.id == "claude":
                        rows = glance_transcript_sessions(
                            projects_dir, agent="claude")
                    elif probe.gateway_app_type and gateway_db is not None:
                        rows = glance_gateway_sessions(
                            gateway_db, agent=probe.id,
                            app_type=probe.gateway_app_type)
                    else:
                        rows = []
                except Exception as exc:
                    self.logger.warning(
                        "面板盘 {} 的会话失败：{}", probe.id, type(exc).__name__)
                    rows = []
                agent_sessions[probe.id] = [r.as_dict() for r in rows]
        except Exception as exc:  # 面板不该因为发现失败就整个打不开
            self.logger.warning("面板取本机 Agent 清单失败：{}", type(exc).__name__)
            agents = []
            agent_sessions = {}
        return agents, agent_sessions

    @ui.context(id="deskmate", title=tr("panel.title", default="同桌猫"))
    async def panel_context(self) -> dict[str, object]:
        """设置面板要的那份状态。

        **判定不在这里**：hook 健康度走 ``hookhealth``（与启动自检同一套），
        汇总走 ``panel_state.build_panel_state``（纯函数）。这里只负责
        把插件的内部对象翻译成那两个函数的输入。

        取不到的值**不猜**：塞一个看起来像数据的占位符，比显示"未知"更坏。
        """
        config = await self._plugin_config()
        approval_cfg = (config.get("approval")
                        if isinstance(config.get("approval"), dict) else {})
        review_cfg = (config.get("auto_review")
                      if isinstance(config.get("auto_review"), dict) else {})
        progress_cfg = (config.get("progress")
                        if isinstance(config.get("progress"), dict) else {})
        card_retention = _hub_card_retention(config)

        roots = _mine_roots(config)
        api_key_set = _has_model_key(config)
        scopes = (list(self._approval.authorized_scopes())
                  if self._approval is not None else [])

        sessions = []
        if self._tracker is not None:
            sessions = [
                {
                    "agent": s.agent,
                    "session": s.session,
                    "workspace": s.workspace,
                    "light": str(getattr(s.light, "value", s.light)),
                    "rounds": s.rounds,
                    "last_event_at": s.last_event_at,
                    # fingerprint → 上次播报时间。取不到就 0，面板显示「—」——
                    # 不拿 last_event_at（最近事件）冒充"最近播报"。
                    "last_broadcast_at": max(s.fingerprints.values(), default=0.0),
                }
                for s in self._tracker.sessions()
            ]

        approvals = []
        approval_stats: dict[str, int] = {}
        if self._approval is not None:
            try:
                approvals = self._approval.snapshot()
                approval_stats = self._approval.stats()
            except Exception as exc:  # 面板不该因为取不到快照就整个打不开
                self.logger.warning("面板取审批快照失败：{}", type(exc).__name__)
                approvals = []

        # 审批服务没起来时**不猜 hook 的状态**（2026-11-29 修）。
        # 原来是硬编码 {"state": "ok"}，面板于是渲染绿色「已装配」——
        # 而同一份 panel_context 里 ``running=False`` 又显示「插件已停止」，
        # 两个陈述互相矛盾，用户不知道该信哪个。
        # 「假状态比没有状态更糟」：没有状态用户会去查，假状态用户会以为装好了。
        # 服务起不来的常见原因是端口被占，那时既判不了 hook 装没装，
        # 也根本收不到审批请求——说"查不了"才是事实。
        hook_health = {
            "state": SERVICE_DOWN,
            "tone": "danger",
            "title": "审批服务没起来，hook 状态查不了",
            "detail": ("审批 HTTP 服务没启动（最常见是端口被别的程序占了）。"
                       "这时候既判不了 hook 装没装，也收不到任何审批请求。"
                       "先看插件日志里「审批服务」那几行。"),
            "action": None,
        }
        if self._approval is not None:
            hook_health = await asyncio.to_thread(self._panel_hook_health)

        # 本机 Agent 发现 + 会话清单可能扫目录、读 SQLite；整体移入线程。
        agents, agent_sessions = await asyncio.to_thread(
            self._panel_agent_snapshot, config)

        return build_panel_state(
            running=self._approval is not None and self._approval.running(),
            hook=hook_health,
            roots=roots,
            api_key_set=api_key_set,
            model_status=self._model_status(),
            notifications={
                "boundary_notify": _to_bool(progress_cfg.get("boundary_notify"), True),
                "failure_profile": str(progress_cfg.get("failure_profile") or "light"),
                "final_reply_mode": final_reply_mode(
                    progress_cfg.get("final_reply_mode")),
                "final_reply_completion": _to_bool(
                    progress_cfg.get("final_reply_completion"), False),
                "voice": _to_bool(progress_cfg.get("voice"), True),
                "closed_user_exit_seconds": card_retention["user_exit"],
                "closed_session_clear_seconds": card_retention["session_clear"],
                "closed_unknown_seconds": card_retention["unknown"],
                "background_silence_seconds": _background_silence_seconds(config),
                "input_guard_enabled": _to_bool(
                    progress_cfg.get("input_guard_enabled"), True),
                "input_guard_timeout_seconds": int(_input_guard_settings(config)[1]),
                "input_guard_active_lease_seconds": int(_input_guard_settings(config)[2]),
                "input_guard_emergency_backend": str(
                    progress_cfg.get("input_guard_emergency_backend") or "off"),
            },
            auto_review_enabled=_to_bool(review_cfg.get("enabled"), False),
            broadcast_review_stats={
                "submitted": self._review_submitted,
                "suppressed": self._review_suppressed,
                "failed": self._review_failed,
                "attempts": self._review_attempts,
            },
            authorized_scopes=scopes,
            explain_verbosity=str(approval_cfg.get("explain_verbosity") or "brief"),
            explain_include_context=_explain_context_enabled(
                getattr(self, "_last_config", {}) or {}),
            warning_emphasis=str(approval_cfg.get("warning_emphasis") or "first_n"),
            warning_first_n=int(approval_cfg.get("warning_first_n") or 3),
            speak=_to_bool(approval_cfg.get("broadcast_speak"), False),
            sessions=sessions,
            approvals=approvals,
            approval_stats=approval_stats,
            review_log=list(self._review_log),
            now=time.time(),
            agents=agents,
            agent_sessions=agent_sessions,
            input_guard=(
                self._input_guard.snapshot(unresolved_only=True)
                if getattr(self, "_input_guard", None) is not None else []
            ),
            security_alerts=(
                self._security_alerts.snapshot(open_only=True)
                if getattr(self, "_security_alerts", None) is not None else []
            ),
        )

    @ui.action(id="settings_set_model_connection",
               label=tr("entry.settings_set_model_connection.name", default="保存 AI 连接"))
    @plugin_entry(
        id="settings_set_model_connection",
        name=tr("entry.settings_set_model_connection.name", default="保存 AI 连接"),
        description=tr(
            "entry.settings_set_model_connection.description",
            default="只配置一次模型地址、模型名与接口密钥；建议、解释和审查共用。",
        ),
        params=ModelConnectionUpdate,
    )
    async def settings_set_model_connection(
            self, params: ModelConnectionUpdate, _ctx: dict | None = None):
        """保存唯一模型连接；密钥不回显、不记日志。"""
        protocol = str(params.protocol or "openai").strip().lower()
        if protocol not in {"openai", "anthropic"}:
            return Err(SdkError("接口类型只能是 openai 或 anthropic"))
        try:
            base_url = validate_http_url(str(params.base_url or "").strip())
        except ValueError as exc:
            return Err(SdkError(str(exc)))
        model = str(params.model or "").strip() or "deepseek-chat"
        key = str(params.api_key or "").strip()
        if params.clear_api_key and key:
            return Err(SdkError("不能同时填写新密钥和清除密钥"))
        if len(key) > 4096:
            return Err(SdkError("接口密钥过长"))

        try:
            await self.config.set("agent_deskmate.model.protocol", protocol, timeout=5.0)
            await self.config.set("agent_deskmate.model.base_url", base_url, timeout=5.0)
            await self.config.set("agent_deskmate.model.model", model, timeout=5.0)
            if params.clear_api_key:
                for path in (
                    "agent_deskmate.model.api_key",
                    "agent_deskmate.approval.api_key",
                    "agent_deskmate.auto_review.api_key",
                ):
                    await self.config.set(path, "", timeout=5.0)
            elif key:
                await self.config.set("agent_deskmate.model.api_key", key, timeout=5.0)
        except Exception as exc:
            self.logger.error("写模型连接失败：{}", type(exc).__name__)
            return Err(SdkError("保存失败：{}".format(type(exc).__name__)))

        config = getattr(self, "_last_config", {}) or {}
        model_cfg = config.get("model")
        if not isinstance(model_cfg, dict):
            model_cfg = {}
            config["model"] = model_cfg
        model_cfg.update({"protocol": protocol, "base_url": base_url, "model": model})
        if params.clear_api_key:
            model_cfg["api_key"] = ""
            for section_name in ("approval", "auto_review"):
                section = config.get(section_name)
                if isinstance(section, dict):
                    section["api_key"] = ""
        elif key:
            model_cfg["api_key"] = key
        self._last_config = config
        self._advisor = _advisor_from_config(config)
        if self._approval is not None:
            self._approval.set_reviewer(_reviewer_from_config(config))
        configured = self._advisor.configured()
        self.logger.info("模型连接已保存：configured={} model={}",
                         configured, self._advisor.model)
        return Ok({
            "configured": configured,
            "message": ("已保存。建议、解释与审查共用这一份连接。"
                        if configured else "已保存地址与模型名；填写接口密钥后即可使用 AI 功能。"),
        })

    @ui.action(id="settings_set_roots",
               label=tr("entry.settings_set_roots.name", default="保存目录声明"))
    @plugin_entry(
        id="settings_set_roots",
        name=tr("entry.settings_set_roots.name", default="保存目录声明"),
        description=tr(
            "entry.settings_set_roots.description",
            default="把「这些目录里的会话是我自己开的」写进配置。"
                    "声明后，高危通知的主语会显示「你自己开的 Agent 会话」，"
                    "而不是「发起者未知」。空列表等于撤销声明。",
        ),
    )
    async def settings_set_roots(self, roots: list | None = None, _ctx: dict | None = None):
        """写 ``[agent_deskmate.mine].roots``。

        为什么走入口而不是让面板直接写配置：**面板没有写配置的能力**
        （``config:write`` 在 SDK 里是个没有实现的权限，宿主侧也没有对应通道）。
        而且校验该留在 Python——项目纪律是"真正的兜底全在代码里"，
        手改配置文件的用户根本不过面板这张表单。

        顺手把 ``/`` 归一成 ``\\``：Windows 上手敲两种都认，
        但存成一种，用户回来看配置时不用猜。

        ⚠️ **盘根的尾巴不能去**（2026-11-29 修）。原来写成
        ``text.replace("/", "\\").rstrip("\\")``，于是用户声明的 ``C:\\``
        被静默存成 ``C:``——而 ``os.path.abspath("C:")`` 的含义是
        "**进程当前所在驱动器上**的当前目录"，不是 C 盘根。
        `events._under_any` 走的就是这条，结果同一份配置换个启动目录
        就归到不同的盘里去（可能只匹配一个子目录，也可能匹配整个 C:）。
        顺带 ``"/"`` 也因为后面的 ``or text`` 逃过归一化，原样存成 ``/``。
        """
        if roots is None:
            raw: list[Any] = []
        elif isinstance(roots, list):
            raw = roots
        else:
            return Err(SdkError("目录声明必须是列表；空列表等于撤销声明。"))
        cleaned: list[str] = []
        for item in raw:
            if not isinstance(item, str):
                return Err(SdkError("目录声明里的每一项都必须是路径字符串。"))
            text = item.strip()
            if not text:
                continue
            if len(text) > MINE_ROOT_MAX_CHARS:
                return Err(SdkError(
                    f"单个目录路径过长（上限 {MINE_ROOT_MAX_CHARS} 字）。"))
            if "\x00" in text:
                return Err(SdkError("目录路径不能包含 NUL 字符。"))
            if not Path(text).is_absolute():
                return Err(SdkError(f"目录必须是绝对路径：{text}"))
            path = _normalize_root(text)
            if path not in cleaned:
                cleaned.append(path)
        if len(cleaned) > MINE_ROOTS_MAX:
            return Err(SdkError(f"目录声明最多 {MINE_ROOTS_MAX} 条。"))
        # 不存在的目录也收：用户可能先声明、后建目录。
        # 但**不**帮它 expanduser/expandvars——那会让配置里出现
        # 一个用户没写过的路径，回来看时不认得。
        try:
            await self.config.set("agent_deskmate.mine.roots", cleaned, timeout=5.0)
        except Exception as exc:
            self.logger.error("写 roots 失败：{}", type(exc).__name__)
            return Err(SdkError("保存失败：{}".format(type(exc).__name__)))
        self.logger.info("已声明 {} 个目录为「我自己开的会话」所在处", len(cleaned))
        return Ok({
            "roots": cleaned,
            "count": len(cleaned),
            "message": ("已保存 {} 个目录。下一次播报就用新声明；"
                        "不声明时高危通知显示「发起者未知」。".format(len(cleaned))),
        })

    @ui.action(id="settings_set_speak",
               label=tr("entry.settings_set_speak.name", default="保存播报方式"))
    @plugin_entry(
        id="settings_set_speak",
        name=tr("entry.settings_set_speak.name", default="保存播报方式"),
        description=tr(
            "entry.settings_set_speak.description",
            default="切换播报是只出文字，还是让猫娘用她自己的话复述一遍。",
        ),
    )
    async def settings_set_speak(self, speak: bool = False,
                                 _ctx: dict | None = None):
        """写 ``[agent_deskmate.approval].broadcast_speak``。

        为什么叫 ``broadcast_speak`` 而不叫 ``broadcast_voice``：
        **它不保证语音**。它只决定 ``ai_behavior`` 是 ``blind``（只出文字）
        还是 ``respond``（主模型接一轮、角色开口）。那一轮话会不会被念出来，
        取决于用户在 N.E.K.O 里有没有开角色语音——宿主侧的设置，插件管不着。
        配置名写成 voice 就是在骗人，只不过骗得深一层。

        **没配 api_key 时不许开**：``respond`` 要主模型接一轮，
        而红线 3 是零 key 只跑 L0。这时返回 Err 让面板说明原因，
        而不是假装保存成功、下次播报静默失效。
        """
        want = bool(speak)
        if want:
            config = await self._plugin_config()
            if not _has_model_key(config):
                return Err(SdkError(
                    "没配 API key，不能让猫娘复述——那需要主模型接一轮。"
                    "先在「AI 解释（可选）」里填 key，再来开这个。"))
        try:
            await self.config.set("agent_deskmate.approval.broadcast_speak",
                                  want, timeout=5.0)
        except Exception as exc:
            self.logger.error("写播报方式失败：{}", type(exc).__name__)
            return Err(SdkError("保存失败：{}".format(type(exc).__name__)))

        # **必须当场改生效的那个对象**。``broadcast_speak`` 是建 Broadcaster
        # 时读一次的，而 ``self.config.set()`` 从插件内部写配置**不会触发
        # 宿主的 config_change 生命周期**（实测 2026-11-26：日志里
        # "配置已变更" 一次都没出现）。于是配置写进去了、入口返回 Ok、
        # 面板弹"已保存"，而下一轮播报照旧用旧值——**按钮在说谎**。
        #
        # 刻意不调 ``_reset_watch_state()``：那会重建适配器，而新适配器
        # 把现有转录文件全当成"运行期新出现"从 0 开始读，等于把几个月历史
        # 倒进来播一遍（B4 的 ``_seen_at_startup`` 是每实例一份）。
        # 只翻这一个旗标：``Broadcaster.ai_behavior`` 是 property，
        # 每条播报现读，下一次就生效；通知路也现读（``getattr(broadcaster,
        # "speak")``）。不丢合并窗口里的通知，不重放历史。
        if self._broadcaster is not None:
            self._broadcaster.speak = want

        self.logger.info("播报方式已改为：{}",
                         "猫娘复述（respond）" if want else "只出文字（blind）")
        return Ok({
            "speak": want,
            "message": ("已保存。下一次播报生效；"
                        + ("猫娘会用她自己的话复述一遍，原文照旧上屏。"
                           if want else "只出文字，角色不开口。")),
        })

    @ui.action(id="settings_set_voice",
               label=tr("entry.settings_set_voice.name", default="保存语音提醒"))
    @plugin_entry(
        id="settings_set_voice",
        name=tr("entry.settings_set_voice.name", default="保存语音提醒"),
        description=tr(
            "entry.settings_set_voice.description",
            default="跑完 / 出事 / 在等这三类通知要不要让猫娘念出来。"),
    )
    async def settings_set_voice(self, voice: bool = True,
                                 _ctx: dict | None = None):
        """写 ``[agent_deskmate.progress].voice``。

        2026-11-28 新增。这一票**以前只在 toml 里**，用户根本够不着——
        而它管的正是整套里最侵入的那种输出（她开口念）。
        **够不着的 veto 不算 veto。**

        它是**功能开关，不是总开关**：总开关是
        ``[agent_deskmate.approval].broadcast_speak``，两个都要开才真的会念。
        （2026-11-28 之前这里是用 ``resolve_ai_behavior(force=…)`` 绕过
        总开关的，那个参数已删。）

        **没配 api_key 时不许开**：``respond`` 要主模型接一轮，
        红线 3 是零 key 只跑 L0。返回 Err 让面板说明原因，
        而不是假装保存成功、下次静默失效。
        """
        want = bool(voice)
        if want:
            config = await self._plugin_config()
            if not _has_model_key(config):
                return Err(SdkError(
                    "没配 API key，不能让猫娘念——那需要主模型接一轮。"
                    "先在「AI 解释（可选）」里填 key，再来开这个。"))
        try:
            await self.config.set("agent_deskmate.progress.voice",
                                  want, timeout=5.0)
        except Exception as exc:
            self.logger.error("写语音提醒失败：{}", type(exc).__name__)
            return Err(SdkError("保存失败：{}".format(type(exc).__name__)))

        # 同 ``settings_set_speak``：``config.set`` 不触发宿主的
        # config_change，必须当场改生效的那个值，否则按钮在说谎。
        # ``voice_on`` 是 ``_poll_once`` 每轮现读的局部变量，
        # 写进配置就够了；这里只留一条日志。
        self.logger.info("跑完/出事/在等的语音提醒已改为：{}",
                         "让猫娘念" if want else "只出文字")
        return Ok({
            "voice": want,
            "message": ("已保存。下一次这类通知生效；"
                        + ("跑完 / 出事 / 在等会让猫娘念出来。"
                           if want else "这三类只出文字，角色不开口。"
                                        "（普通播报的复述另有一个开关。）")),
        })

    @ui.action(id="settings_set_notifications",
               label=tr("entry.settings_set_notifications.name", default="保存通知设置"))
    @plugin_entry(
        id="settings_set_notifications",
        name=tr("entry.settings_set_notifications.name", default="保存通知设置"),
        description=tr(
            "entry.settings_set_notifications.description",
            default="完成播报、失败档位、最终回复解读、完成摘要与语音提醒。",
        ),
        params=NotificationSettingsUpdate,
    )
    async def settings_set_notifications(
            self, params: NotificationSettingsUpdate, _ctx: dict | None = None):
        """一次保存首屏通知设置；未提供的字段保持不变。"""
        if params.failure_profile is not None:
            profile = str(params.failure_profile).strip().lower()
            if profile not in {"light", "medium", "heavy"}:
                return Err(SdkError("失败档位只能是 light / medium / heavy"))
        if params.final_reply_mode is not None:
            mode = final_reply_mode(params.final_reply_mode)
            if mode != str(params.final_reply_mode).strip().lower():
                return Err(SdkError("最终回复解读只能是 off / privacy / info"))
        config = None
        if params.voice is True or params.final_reply_completion is True:
            config = await self._plugin_config()
        if params.voice is True:
            if not _has_model_key(config):
                return Err(SdkError("没配 API key，不能让猫娘念——那需要主模型接一轮。"
                                    "先在「AI 解释（可选）」里填 key。"))
        if params.final_reply_completion is True:
            progress = _tracker_section(config)
            effective_mode = final_reply_mode(
                params.final_reply_mode
                if params.final_reply_mode is not None
                else progress.get("final_reply_mode"))
            if effective_mode != MODE_INFO:
                return Err(SdkError(
                    "请先把「最终回复解读」切到「信息优先」，再开启完成播报摘要。"))
            if not _has_model_key(config):
                return Err(SdkError(
                    "请先在「AI 解释（可选）」里配置模型 key，再开启完成播报摘要。"))
            approval = getattr(self, "_approval", None)
            if (approval is None
                    or AUTH_SCOPE_FINAL_REPLY_CLOUD not in approval.authorized_scopes()):
                return Err(SdkError(
                    "尚未确认最终回复云端授权，请先点击「授权最终回复云端处理」并完成授权。"))
            effective_boundary = _to_bool(
                params.boundary_notify
                if params.boundary_notify is not None
                else progress.get("boundary_notify"), True)
            if not effective_boundary:
                return Err(SdkError("请先开启「完成播报」，再开启完成播报摘要。"))
        updates = {
            "boundary_notify": params.boundary_notify,
            "failure_profile": (str(params.failure_profile).strip().lower()
                                if params.failure_profile is not None else None),
            "final_reply_mode": (final_reply_mode(params.final_reply_mode)
                                 if params.final_reply_mode is not None else None),
            "final_reply_completion": params.final_reply_completion,
            "voice": params.voice,
        }
        try:
            for name, value in updates.items():
                if value is not None:
                    await self.config.set(f"agent_deskmate.progress.{name}",
                                          value, timeout=5.0)
        except Exception as exc:
            self.logger.error("写通知设置失败：{}", type(exc).__name__)
            return Err(SdkError("保存失败：{}".format(type(exc).__name__)))
        config = getattr(self, "_last_config", {}) or {}
        progress = config.get("progress")
        if not isinstance(progress, dict):
            progress = {}
            config["progress"] = progress
        for name, value in updates.items():
            if value is not None:
                progress[name] = value
        self._last_config = config
        if final_reply_mode(progress.get("final_reply_mode")) != MODE_INFO:
            self._final_reply_manager.clear(getattr(self, "_tracker", None))
        elif (not _to_bool(progress.get("final_reply_completion"), False)
              or not _to_bool(progress.get("boundary_notify"), True)):
            self._final_reply_manager.clear_completion(getattr(self, "_tracker", None))
        self._sync_tracker_config(config)
        self.logger.info("通知设置已保存")
        return Ok({"message": "已保存，下一次播报生效。"})

    @ui.action(id="settings_set_hub_cards",
               label=tr("entry.settings_set_hub_cards.name", default="保存任务卡设置"))
    @plugin_entry(
        id="settings_set_hub_cards",
        name=tr("entry.settings_set_hub_cards.name", default="保存任务卡设置"),
        description=tr(
            "entry.settings_set_hub_cards.description",
            default="调整已关闭卡片保留时长、后台状态静默上限与键鼠接管防护。",
        ),
        params=HubCardSettingsUpdate,
    )
    async def settings_set_hub_cards(
            self, params: HubCardSettingsUpdate, _ctx: dict | None = None):
        """保存关闭卡片保留时长与输入防护；不重建 tracker，不丢已有会话状态。"""
        if params.input_guard_emergency_backend not in (None, "off"):
            return Err(SdkError("可信急停后端尚未获政策批准，只能保持 off"))
        updates = {
            "closed_user_exit_seconds": params.closed_user_exit_seconds,
            "closed_session_clear_seconds": params.closed_session_clear_seconds,
            "closed_unknown_seconds": params.closed_unknown_seconds,
            "background_silence_seconds": params.background_silence_seconds,
            "input_guard_enabled": params.input_guard_enabled,
            "input_guard_timeout_seconds": params.input_guard_timeout_seconds,
            "input_guard_active_lease_seconds": params.input_guard_active_lease_seconds,
            "input_guard_emergency_backend": params.input_guard_emergency_backend,
        }
        try:
            for name, value in updates.items():
                if value is not None:
                    await self.config.set(f"agent_deskmate.progress.{name}",
                                          value, timeout=5.0)
        except Exception as exc:
            self.logger.error("写任务卡设置失败：{}", type(exc).__name__)
            return Err(SdkError("保存失败：{}".format(type(exc).__name__)))

        # config.set 不触发宿主的 config_change；保留设置由下一次
        # _sync_waiting_view 现读 _last_config，因此只同步这份内存配置。
        config = getattr(self, "_last_config", {}) or {}
        progress = config.get("progress")
        if not isinstance(progress, dict):
            progress = {}
            config["progress"] = progress
        for name, value in updates.items():
            if value is not None:
                progress[name] = value
        self._last_config = config
        if getattr(self, "_input_guard", None) is not None:
            enabled, timeout_seconds, lease_seconds = _input_guard_settings(config)
            self._input_guard.enabled = enabled
            self._input_guard.timeout_seconds = timeout_seconds
            self._input_guard.active_lease_seconds = lease_seconds
        self.logger.info("任务卡保留时长与输入防护设置已保存")
        return Ok({"message": "已保存，下一次任务卡刷新生效。"})

    @ui.action(id="settings_set_explain_context",
               label=tr("entry.settings_set_explain_context.name",
                        default="保存复核上下文设置"))
    @plugin_entry(
        id="settings_set_explain_context",
        name=tr("entry.settings_set_explain_context.name",
                default="保存复核上下文设置"),
        description=tr(
            "entry.settings_set_explain_context.description",
            default="支持 Claude Code 与 Codex：开启后只读 hook 指定转录尾部并定位"
                    "当前调用，把你最近一条真实消息和 agent 调用前说明（各至多 500 字）"
                    "发给复核模型；不保存、不缓存、不写盘。关闭时完全不读转录文件。",
        ),
        params=ExplainContextUpdate,
    )
    async def settings_set_explain_context(
            self, params: ExplainContextUpdate | bool = False,
            _ctx: dict | None = None):
        """写 ``[agent_deskmate.approval].explain_include_context``。"""
        want = params.enabled if isinstance(params, ExplainContextUpdate) \
            else _to_bool(params, False)
        try:
            await self.config.set("agent_deskmate.approval.explain_include_context",
                                  want, timeout=5.0)
        except Exception as exc:
            self.logger.error("写复核上下文开关失败：{}", type(exc).__name__)
            return Err(SdkError("保存失败：{}".format(type(exc).__name__)))
        # config.set 不触发宿 config_change；复核现读 self._last_config，必须当场同步。
        config = getattr(self, "_last_config", {}) or {}
        approval = config.get("approval")
        if not isinstance(approval, dict):
            approval = {}
            config["approval"] = approval
        approval["explain_include_context"] = want
        self._last_config = config
        self.logger.info("复核附带对话上下文已改为：{}", "开启" if want else "关闭")
        return Ok({
            "enabled": want,
            "message": tr(
                "entry.settings_set_explain_context.saved_on" if want
                else "entry.settings_set_explain_context.saved_off",
                default="已保存。下一次点「这是什么」生效；开启时会发送最近消息与"
                        "agent 调用前说明，不保存。" if want else
                        "已保存。插件完全不读 Claude Code / Codex 转录文件。",
            ),
        })

    @ui.action(id="settings_set_broadcast_review",
               label=tr("entry.settings_set_broadcast_review.name",
                        default="保存审查设置"))
    @plugin_entry(
        id="settings_set_broadcast_review",
        name=tr("entry.settings_set_broadcast_review.name",
                default="保存审查设置"),
        description=tr(
            "entry.settings_set_broadcast_review.description",
            default="开着之后，【警告】和【提示】两档会先送你自己的模型问一句"
                    "「这事值不值得说」，它认为不值一提的就不再播——日常那些"
                    " agent 在自己项目里清理的消息大部分可以不用你一条条点过去。"
                    "【严重】永远不送审，任何岔子一律照旧播。要填 API key 才能用。",
        ),
    )
    async def settings_set_broadcast_review(self, enabled: bool = False,
                                            _ctx: dict | None = None):
        """写 ``[agent_deskmate.auto_review].enabled``（B11 的开关）。

        **复用 auto_review 那一节，不另起一节**：两个功能共用同一个模型端点、
        同一份 key。分成两节的后果是用户开了 B9 以为 B11 也跟着开
        （或反过来），而面板要多解释一遍"这两个开关的关系"。

        **没配 api_key 时不许开**：红线 3，零 key 只跑 L0。这时返回 Err
        让面板说明原因，而不是保存成功、下一次静默不生效。

        **这里不热改任何对象**：``_broadcast_reviewer`` 是每一轮
        ``_poll_once`` 现读配置造的，所以写进配置就生效，没有
        "配置写进去了、对象还是旧的"那种断层。
        """
        want = bool(enabled)
        if want:
            config = await self._plugin_config()
            connection = resolve_model_config(config, purpose="review")
            reviewer = AutoReviewer(enabled=True, **connection)
            gap = reviewer.missing()
            if gap:
                return Err(SdkError(
                    f"审查配置不完整：{gap}。先在「AI 解释（可选）」里补完整连接，再来开这个。"))
        try:
            await self.config.set("agent_deskmate.auto_review.enabled",
                                  want, timeout=5.0)
        except Exception as exc:
            self.logger.error("写审查开关失败：{}", type(exc).__name__)
            return Err(SdkError("保存失败：{}".format(type(exc).__name__)))

        self.logger.info("播报审查已{}：{}", "开启" if want else "关闭",
                         "【警告】与【提示】先送审" if want else "全部照旧播")
        return Ok({
            "enabled": want,
            "message": ("已保存。下一次播报生效；"
                        + ("【警告】与【提示】会先送模型审一句，"
                           "它说不值一提的就不再播。【严重】永远不送审。"
                           if want else "所有档位照旧播，不花 key。")),
        })

    @ui.action(id="speak_test",
               label=tr("entry.speak_test.name", default="让她念一句"))
    @plugin_entry(
        id="speak_test",
        name=tr("entry.speak_test.name", default="让她念一句"),
        description=tr(
            "entry.speak_test.description",
            default="把一段文字用她的声音念出来，同时发一条精确文字留底。"
                    "用来验证语音链，也是唯一能推任意文本的入口。",
        ),
    )
    async def speak_test(self, text: str = "", _ctx: dict | None = None):
        """让她把 ``text`` 原样念出来（语音链调试入口）。

        **为什么需要这个入口**：插件能自主触发的播报只有规则命中那条路，
        而那条路的文本永远是「事件报告：<命令>」形状——指示会被包在里面、
        处在 shell 命令的语法位置上，她合理地当成命令文本而非对她的指示。
        所以「让她按预先的脚本说话」在这条路上做不到，必须有一个人能推
        任意文本的口子。这就是那个口子。

        走 ``broadcast.speak`` 的双通道（念 + 留底），不自己拼 push——
        红线 1 的"推送只有一处出口"照样成立。

        **冷却照算**：宿主前端有个连发 respond 会弄坏音频的 bug
        （见 ``broadcast.RESPOND_COOLDOWN``），调试入口不例外。
        被挡了就明说还差几秒，不假装发了。
        """
        body = str(text or "").strip()
        if not body:
            return Err(SdkError("要给一句让她念的话。"))
        if len(body) > SPEAK_TEST_MAX:
            return Err(SdkError(
                "太长了（{} 字，上限 {}）。句子越长她越容易跑偏，"
                "这不是保守，是实测出来的。".format(len(body), SPEAK_TEST_MAX)))

        config = await self._plugin_config()
        if not _has_model_key(config):
            return Err(SdkError(
                "没配 API key——让她念需要主模型接一轮。"
                "先在「AI 解释（可选）」里填 key。"))

        # 只解析一次，念和留底都用这个结果：拆成两次调用会让第二次
        # 看到的是第一次刚刷新的时间戳，凭空多出一段冷却。
        # **手动入口也照算**——用户 2026-11-26 明确要求保留这 30 秒限制，
        # 前提是它必须写在 UI 上（见面板那段文案），不能静默挡人。
        speak_on = bool(getattr(self._broadcaster, "speak", False))
        behavior = "respond" if speak_on else "blind"
        reservation = previous = 0.0
        if self._broadcaster is not None and speak_on:
            reserve = getattr(self._broadcaster, "reserve_ai_behavior", None)
            if reserve is not None:
                behavior, reservation, previous = reserve()
            else:
                behavior = self._broadcaster.resolve_ai_behavior()

        spoken, precise = speak(
            self.push_message, body, source=SOURCE, logger=self.logger,
            tag="speak_test", ai_behavior=behavior,
        )
        if behavior == "respond":
            if spoken == "sent":
                self._broadcaster.mark_respond_sent()
            else:
                refund = getattr(self._broadcaster, "refund_respond_reservation", None)
                if refund is not None:
                    refund(reservation, previous)
        if not speak_on:
            spoken = "skipped"
            message = "精确文字已提交；总开关关闭，这一轮没让她念。"
        elif behavior != "respond":
            message = ("精确文字已提交，但这一轮没让她念——"
                       "30 秒内不重复发，上一条还没过冷却。再等一会儿。")
        else:
            message = "语音与精确文字均已提交。"
        if precise != "sent":
            return Err(SdkError(
                "精确文字留底失败（{}）；{}".format(
                    precise, "语音已提交" if spoken == "sent" else "语音未提交")))
        if behavior == "respond" and spoken != "sent":
            return Err(SdkError("语音提交失败（{}）；精确文字已提交。".format(spoken)))
        return Ok({
            "spoken": spoken,
            "precise": precise,
            "message": message,
        })

    # 暴露成 ui.action 是为了设置面板能一键调用（API 规定「A surface cannot
    # call arbitrary entries」）。入口点 tab 仍可用——两个装饰器叠加，
    # 不是替换。
    @ui.action(id="hook_install", label=tr("entry.hook_install.name", default="连接 Claude Code"))
    @plugin_entry(
        id="hook_install",
        name=tr("entry.hook_install.name", default="连接 Claude Code"),
        description=tr(
            "entry.hook_install.description",
            default="把同桌猫接到 Claude Code 的审批请求、会话关闭状态、后台任务状态与键鼠接管防护上。"
                    "审批失联时交还原生弹窗；键鼠操作命中防护后失联会拒绝执行。",
        ),
    )
    async def hook_install(self, **_):
        """装配审批 hook。幂等：重复调用是替换，不会多出一条。

        **只动 ``~/.claude/settings.json``**，写之前先备份到
        ``<用户数据>/plugins/agent_deskmate/hook-backups/``，备份路径在返回值里。
        别人的 hook 一概不碰。

        自检不过就不写文件：装一条跑不起来的 command hook，等于让用户每次
        权限请求都看一次报错，比不装更糟。
        """
        if self._approval is None:
            return Err(SdkError("审批服务没启动，先启动同桌猫再连接 Claude Code。"))
        version_supported = input_guard_version_supported(
            await asyncio.to_thread(claude_code_version))
        if version_supported is False:
            return Err(SdkError("当前 Claude Code 版本过低；请升级到 2.1.332 或更高版本后重新连接输入防护。"))
        port = self._approval.port
        result = await asyncio.to_thread(
            install_hook, self.plugin_dir, port,
            settings=settings_path(),
            backup_dir=self.data_path("hook-backups"),
            data_dir=self.data_path(),
        )
        if not result.get("ok"):
            self.logger.error("hook 装配失败：{}", result.get("reason"))
            return Err(SdkError(str(result.get("reason") or "连接失败")))
        self.logger.info(
            "hook 已装配到 {}（端口 {}，备份 {}）。重启 Claude Code 后生效",
            result["settings_file"], port, result.get("backup") or "无（原本没有该文件）",
        )
        return Ok({
            "installed": True,
            "settings_file": result["settings_file"],
            "backup": result.get("backup"),
            "port": port,
            "command": result["command"],
            "relay_file": result.get("relay_file"),
            "input_guard_version_confirmed": version_supported is True,
            "message": ("已写入审批、关闭状态、后台任务状态与键鼠接管防护 Hook。重启 Claude Code 后生效；"
                        "审批失联会交还原生弹窗，键鼠防护失联会拒绝执行。"
                        + ("当前无法确认 Claude Code 版本，请在设置页确认输入防护状态。"
                           if version_supported is None else "")),
        })

    @plugin_entry(
        id="hook_uninstall",
        name=tr("entry.hook_uninstall.name", default="断开 Claude Code"),
        description=tr(
            "entry.hook_uninstall.description",
            default="只移除同桌猫接到 Claude Code 的审批、关闭状态、后台任务与键鼠防护连接，不改其他配置。",
        ),
    )
    async def hook_uninstall(self, **_):
        """卸载。同样只动 settings.json，先备份再写。"""
        result = await asyncio.to_thread(
            uninstall_hook,
            settings=settings_path(),
            backup_dir=self.data_path("hook-backups"),
        )
        if not result.get("ok"):
            self.logger.error("hook 卸载失败：{}", result.get("reason"))
            return Err(SdkError(str(result.get("reason") or "断开失败")))
        self.logger.info("hook 已卸载（{}，移除 {} 条）",
                         result["settings_file"], result.get("removed", 0))
        return Ok({
            "installed": False,
            "settings_file": result["settings_file"],
            "backup": result.get("backup"),
            "removed": result.get("removed", 0),
            "message": "已断开。Claude Code 恢复原生权限流程。",
        })

    # ── 5a-2：Codex 的审批 hook ──────────────────────────────────────────
    #
    # **为什么单独一对入口而不并进 hook_install**：CC 那边写的是
    # `~/.claude/settings.json`（TOML/JSON 混着、按事件分组），Codex 这边写的是
    # `~/.codex/hooks.json`（纯 JSON、handler 带 command + commandWindows 两个字段），
    # 判据、备份、自检全都不同。合成一个入口就是两套判据共用一个名字。
    #
    # **装配并授信是一个动作**：Codex 对非 managed hook 要求授信（信任绑内容哈希），
    # 但算法已从源码查明并在本机记录上验中。面板的确认框明确说会写
    # `config.toml` 的授信记录，用户点确认就是把那次 `t` 的同意搬到产品里。
    # 不使用 `--dangerously-bypass-hook-trust`——那是全局跳过，不是授信。

    @ui.action(id="codex_hook_install",
               label=tr("entry.codex_hook_install.name", default="装配并授信 Codex 审批 hook"))
    @plugin_entry(
        id="codex_hook_install",
        name=tr("entry.codex_hook_install.name", default="装配并授信 Codex 审批 hook"),
        description=tr(
            "entry.codex_hook_install.description",
            default="把审批中继合并进 Codex 的 ~/.codex/hooks.json（保留其他 hook，写之前先备份），"
                    "同步中继脚本，并把这条 hook 写入 ~/.codex/config.toml 的授信记录。"
                    "用户点一次「装配并授信」即可，不需要去 Codex 里按 t。",
        ),
    )
    async def codex_hook_install(self, **kwargs):
        """写 hooks.json + 同步中继 + 自检 +（用户明确请求时）写授信记录。

        **自检不过就不写文件**：装一条跑不起来的 command hook，等于让用户每次
        审批都看一次报错，比不装更糟（`hooksetup.install_hook` 同一条理由）。

        ``trust=True`` 只在用户点击「装配并授信」时由面板传入。这不是后台
        偷偷改信任：确认框明确说会写 config.toml 的授信记录，用户点确认
        就是把 Codex 那次 `t` 的同意搬到产品里做一次。
        """
        if self._approval is None:
            return Err(SdkError("审批服务没启动，先启动同桌猫再连接 Codex。"))
        port = self._approval.port
        # **两份都要同步**：`codex_hook_relay.py` 是个壳，它
        # `import hook_relay` 拿探活/转发/形状校验/纯 ASCII 输出那一套。
        # 只同步壳的话，从没装过 Claude Code hook 的用户（数据目录里没有
        # `hook_relay.py`）一跑就 ImportError——真机 2026-11-30 抓到：
        # 面板上永远出不了 `ready`，而原因藏在一条没人看的日志里。
        target = installed_codex_relay_path(self.data_path())
        for name in (CODEX_RELAY_SCRIPT_NAME, CC_RELAY_SCRIPT_NAME):
            source = self.plugin_dir / name
            if not source.is_file():
                return Err(SdkError(f"插件目录里没有中继脚本：{source}"))
            ok, why = await asyncio.to_thread(sync_relay, source, target.with_name(name))
            if not ok:
                self.logger.error("中继副本同步失败（{}）：{}", name, why)
                return Err(SdkError(str(why or f"中继脚本 {name} 同步失败")))
        ok, why = await asyncio.to_thread(relay_selfcheck, target)
        if not ok:
            self.logger.error("Codex 中继自检不过：{}", why)
            return Err(SdkError(str(why or "中继脚本自检失败")))
        config = codex_hooks_path()
        result = await asyncio.to_thread(
            write_config, config, build_config(script=target, port=port),
            backup_dir=self.data_path("hook-backups"),
        )
        if not result.get("ok"):
            self.logger.error("Codex hook 装配失败：{}", result.get("reason"))
            return Err(SdkError(str(result.get("reason") or "连接失败")))
        self.logger.info("Codex hook 已装配到 {}（端口 {}，备份 {}）",
                         result["config_file"], port,
                         result.get("backup") or "无（原本没有该文件）")

        trust_result = None
        if kwargs.get("trust") is True:
            toml = config.parent / "config.toml"
            if await asyncio.to_thread(trust_state, result["config_file"], toml_path=toml) == "trusted":
                # 已经授信且内容没变：别重写用户的全局配置，也别骗人说
                # "需要重启"——当前进程早就拿着有效授信。
                trust_result = {"ok": True, "config_file": str(toml),
                                "backup": None, "requires_restart": False}
            else:
                trust_result = await asyncio.to_thread(
                    grant_trust,
                    result["config_file"],
                    toml_path=toml,
                    backup_dir=self.data_path("hook-backups"),
                )
                if not trust_result.get("ok"):
                    self.logger.error("Codex hook 授信失败：{}", trust_result.get("reason"))
                    return Err(SdkError(str(trust_result.get("reason") or "授信失败")))
                self.logger.info("Codex hook 已授信（{}，备份 {}；运行中的 Codex 下次启动加载）",
                                 trust_result["key"],
                                 trust_result.get("backup") or "无（原本没有该文件）")

        trust = await asyncio.to_thread(
            trust_state, result["config_file"], toml_path=config.parent / "config.toml",
        )
        if trust == "trusted":
            message = "已装配并授信。Codex 需要审批的动作会先来问你。"
            if (trust_result or {}).get("requires_restart"):
                message += "运行中的 Codex 下次启动加载这条授信。"
        else:
            message = ("已装配，但授信记录没生效。请在面板里再点一次"
                       "「装配并授信」；不需要去 Codex 里按 t。")
        return Ok({
            "installed": True,
            "config_file": result["config_file"],
            "backup": result.get("backup"),
            "relay_file": str(target),
            "port": port,
            "trust": trust,
            "trust_config_file": (trust_result or {}).get("config_file"),
            "trust_backup": (trust_result or {}).get("backup"),
            "requires_restart": bool((trust_result or {}).get("requires_restart")),
            "message": message,
        })

    @ui.action(id="codex_hook_status",
               label=tr("entry.codex_hook_status.name", default="Codex 审批 hook 状态"))
    @plugin_entry(
        id="codex_hook_status",
        name=tr("entry.codex_hook_status.name", default="Codex 审批 hook 状态"),
        description=tr(
            "entry.codex_hook_status.description",
            default="只看不写：Codex 的审批 hook 装没装、中继脚本在不在、"
                    "版本一致不一致。",
        ),
    )
    async def codex_hook_status(self, **_):
        """只读体检。面板是消费者，修的事归 `codex_hook_install`。"""
        if self._approval is None:
            return Err(SdkError("审批服务未运行"))
        result = await asyncio.to_thread(
            codex_hook_status_of,
            config_path=codex_hooks_path(),
            data_dir=self.data_path(),
            plugin_dir=self.plugin_dir,
        )
        return Ok(result)

    @ui.action(id="codex_hook_uninstall",
               label=tr("entry.codex_hook_uninstall.name", default="卸载 Codex 审批 hook"))
    @plugin_entry(
        id="codex_hook_uninstall",
        name=tr("entry.codex_hook_uninstall.name", default="卸载 Codex 审批 hook"),
        description=tr(
            "entry.codex_hook_uninstall.description",
            default="从 Codex 的 ~/.codex/hooks.json 摘掉同桌猫的审批中继，并清理"
                    "对应授信记录；其他 hook 与配置不动，写入前先备份。",
        ),
    )
    async def codex_hook_uninstall(self, **_):
        """卸载 Codex hook 与对应授信；只动我们自己的记录。"""
        config = codex_hooks_path()
        result = await asyncio.to_thread(
            uninstall_config,
            config,
            toml_path=config.parent / "config.toml",
            backup_dir=self.data_path("hook-backups"),
        )
        if not result.get("ok"):
            self.logger.error("Codex hook 卸载失败：{}", result.get("reason"))
            return Err(SdkError(str(result.get("reason") or "卸载失败")))
        self.logger.info("Codex hook 已卸载（{}，移除 {} 条，授信移除 {}）",
                         result["config_file"], result.get("removed", 0),
                         result.get("trust_removed", False))
        return Ok({
            "installed": False,
            "config_file": result["config_file"],
            "backup": result.get("backup"),
            "trust_backup": result.get("trust_backup"),
            "removed": result.get("removed", 0),
            "trust_removed": result.get("trust_removed", False),
            "message": "已摘掉同桌猫的 Codex hook 与对应授信记录。重启 Codex 后生效。",
        })

    # ── 5b：模型建议 + 测试连接 ────────────────────────────────────────────

    @ui.action(id="model_test", label=tr("entry.model_test.name", default="测试模型连接"))
    @plugin_entry(
        id="model_test",
        name=tr("entry.model_test.name", default="测试模型连接"),
        description=tr(
            "entry.model_test.description",
            default="向 [agent_deskmate.model] 配置的模型发一句最短的招呼，"
                    "回显模型名与耗时。不发送任何命令或上下文。",
        ),
    )
    async def model_test(self, **_):
        """「测试连接」。只验证连通性，不碰任何审批状态。

        刻意不发命令、不发上下文——连通性测试不需要那些，少发一点是一点。
        """
        advisor = self._advisor
        if advisor is None:
            advisor = _advisor_from_config(await self._plugin_config())
        result = await asyncio.get_running_loop().run_in_executor(
            self._advice_pool, advisor.ping)
        # api_key 一律不进返回值：日志、返回值、卡片都不该出现它。
        self.logger.info(
            "模型连接测试：ok={} state={} model={} 耗时={}ms",
            result.get("ok"), result.get("state"), result.get("model") or "-",
            result.get("elapsed_ms"),
        )
        if not result.get("ok"):
            # 只回原因，不把内部档位名（state）拼进去——那是调试用的，
            # 已经单独进日志。用户要看的是一句能照着做的话。
            return Err(SdkError(str(result.get("reason") or "调用失败")))
        return Ok({
            "connected": True,
            "model": result.get("model"),
            "elapsed_ms": result.get("elapsed_ms"),
            "reply": result.get("reply"),
            "message": "连通正常。模型只给建议，永不代你决定。",
        })

    @ui.action(id="approval_authorize", label=tr("entry.approval_authorize.name",
                                                 default="授权确认"))
    @plugin_entry(
        id="approval_authorize",
        name=tr("entry.approval_authorize.name", default="授权确认"),
        description=tr(
            "entry.approval_authorize.description",
            default="授权入口：弹出授权文案让用户确认（含「模型判断可能出错，"
                    "决定由你授权并承担后果」）。用户点「确认授权」后才写入授权记录并"
                    "审计。插件永不会自行调用它。",
        ),
    )
    async def approval_authorize(self, scopes: str = "", confirm: bool = False,
                                 _ctx: dict | None = None):
        """授权确认。``confirm=False`` 只弹卡片，``confirm=True`` 才签字。

        这是整个插件里**唯一**能打开 L1/L2 的路径。设计上它只能由用户在
        授权卡上点按钮触发（``data-neko-action`` → 本入口 →
        ``grant_authorization``），卡片的两个按钮都用
        ``build_authorize_actions`` 显式带上 ``scopes``。

        ⚠️ **2026-11-29：原来这里有两处与设计不符，都已修 / 已写明。**

        1. **空 ``scopes`` 原来等于"授全部三档"**（``wanted = AUTH_SCOPES``），
           而同一个函数几行之上就写着"不许默认放成全部，那是静默扩权"——
           那条只挡住了"传了但不合法"，没挡住"什么都没传"。
           现在空 ``scopes`` 一律报错：**要授权就得说清授什么**。
           卡片路不受影响，它的按钮总是带显式 ``scopes``。
        2. ``confirm=True`` 时**必须校验这次调用来自卡片**。``_ctx['card_id']``
           是 SDK 规定的"从卡片进来"的凭据；缺少它时直接拒绝签字，不能只
           打警告后继续授权。Hub 视图 ID 与聊天卡 ID 可以不同，因此只校验
           凭据存在，不做字符串相等比较。
        """
        if self._approval is None:
            return Err(SdkError("审批服务未运行"))
        requested = [s for s in (scopes or "").replace(" ", ",").split(",") if s]
        if not requested:
            # 什么都不授就等于全都授——那正是几行之上禁止的那件事。
            # 卡片路总是带显式 scopes（build_authorize_actions），
            # 会走到这里的只有"没说要授什么就点了确认"的调用方。
            return Err(SdkError(
                f"要授权就得说清授什么（可用：{'、'.join(AUTH_SCOPES)}）。"
                "不传范围不等于「全都授」。"))
        wanted = tuple(s for s in requested if s in AUTH_SCOPES)
        if not wanted:
            # 传了却不合法：报错，**不许默认放成全部**——那会把没要求授权的
            # 范围一起授出去，是静默扩权。
            return Err(SdkError(
                f"没有可授权的范围（可用：{'、'.join(AUTH_SCOPES)}）"))

        if not confirm:
            html = build_authorize_html(scopes=wanted)
            summary = f"授权确认：{'、'.join(wanted)}"
            try:
                card = await self.ctx.create_card(
                    html=html, css=CARD_CSS, actions=build_authorize_actions(wanted),
                    summary=summary[:80],
                )
                self.logger.info("授权确认卡片已弹出 {}", card.id)
            except CardSubmissionError as exc:
                # 卡片发不出去也要让用户看到文案本身——返回体里带全文。
                self.logger.warning("授权卡片提交失败（{}），仅在返回体里给出文案", exc)
            snapshot = self._approval.authorization_snapshot()
            return Ok({
                "granted": False,
                "message": ("请在卡片上点「确认授权」；未确认前，"
                            "模型建议与自动放行都不会生效。"),
                "text": snapshot["text"],
                "headline": snapshot["headline"],
                "scopes": list(wanted),
            })

        # 签字前的最后一道墙：必须来自卡片。``_ctx['card_id']`` 由宿主
        # 可信注入；只校验存在，不与 pending.card_id 比较（Hub 视图 ID 不同）。
        if not isinstance(_ctx, dict) or not str(_ctx.get("card_id") or "").strip():
            return Err(SdkError("授权签字必须来自卡片（缺少 card_id），已拒绝执行"))

        try:
            record = await asyncio.to_thread(
                self._approval.grant_authorization, wanted,
                preserve_existing=AUTH_SCOPE_FINAL_REPLY_CLOUD in wanted)
        except ValueError as exc:
            return Err(SdkError(str(exc)))
        note = (f"已确认授权：{'、'.join(record.scopes)}（版本 v{record.version}）。"
                f"{AUTHORIZATION_HEADLINE}")
        if _ctx and _ctx.get("card_id"):
            try:
                card = self.ctx.get_card(_ctx["card_id"],
                                         target_lanlan=_ctx.get("lanlan_name"))
                await card.update(html=build_result_html(note), summary=note[:60],
                                  actions={})
            except (CardSubmissionError, KeyError) as exc:
                self.logger.warning("授权结果卡片更新失败（{}）", exc)
        return Ok({
            "granted": True,
            "message": note,
            "scopes": list(record.scopes),
            "version": record.version,
        })

    # ── 入口 ───────────────────────────────────────────────────────────────

    @plugin_entry(
        id="status",
        name=tr("entry.status.name", default="插件状态"),
        description=tr(
            "entry.status.description",
            default="返回同桌猫自身状态（运行时长 / 阶段 / 适配器就绪情况）。"
                    "Agent 观测在后台每 3 秒轮询中进行，用 scan_now 可立即触发一次。",
        ),
        llm_result_fields=["status", "stage"],
    )
    async def status(self, **_) -> StatusReply:
        """返回插件自身状态；不观测任何 Agent。

        注意：这个入口本身不观测——观测在 ``watch_tick`` 的 3 秒 timer 里跑。
        这句话容易读反，所以 i18n 文案里刻意写清了"观测在后台轮询中"。
        """
        uptime = round(time.time() - self._started_at, 1) if self._started_at is not None else None
        build = await asyncio.to_thread(code_fingerprint, self.plugin_dir)
        hook = await asyncio.to_thread(self._hook_status)
        return StatusReply(
            status="running" if self._started_at is not None else "stopped",
            plugin_id=self.plugin_id,
            source=SOURCE,
            stage=STAGE,
            uptime_sec=uptime,
            adapters=self._adapter_status(),
            approval=self._approval.stats() if self._approval is not None else {"running": 0},
            authorization=(self._approval.authorization_snapshot()
                           if self._approval is not None else None),
            build=build,
            hook=hook,
            model=self._model_status(),
        )

    # 观测源的真实状态（B6）。老实现 status 里写死 "ready"，
    # 那是**假状态**：用户看到 ready 就以为删除播报一定在，
    # 而适配器可能压根没建起来（没配路径 / 路径不存在 / 库读不了）。
    # 排查时假状态比没有状态更糟——它让人从错的方向开始查。
    # 取值：not_started / unconfigured / path_missing / init_failed / ready，
    # 以及运行时降级值（codex 的 ``format_unreadable``、opencode 的
    # ``tool_calls_missing``）。
    # 第三个源 codex_rollout（D 批，2026-11-29）：不配就是 unconfigured，
    # 配了且目录存在才 ready。放在这里 status 入口才看得见它——不然用户在
    # 面板上根本无法区分"没开 codex"和"codex 源坏了"。
    # 第四个源 opencode_db（F 批，2026-11-29）：同上，另外它还有两个运行时
    # 取值——``format_unreadable`` 没有（那是 codex 的），它的是
    # ``tool_calls_missing``：opencode 低于 v2.4.0 时库里不落工具调用，
    # 那条路产出 ≈0。不标出来用户只会看到"有开始有结束，不知道它动了什么"。
    _ADAPTER_SOURCES = ("claude_code_transcript", "gateway_metadata",
                        "codex_rollout", "opencode_db")

    def _adapter_status(self) -> dict[str, str]:
        """各观测源的当前状态。``_ensure_watchers`` 每次重建时刷新。"""
        return {name: self._source_state.get(name, "not_started")
                for name in self._ADAPTER_SOURCES}

    def _hook_status(self) -> dict[str, Any]:
        """审批 hook 装没装、装的是哪个端口。只读，不发起任何请求。"""
        target = settings_path()
        found = installed_hook(target, self.data_path())
        script = (found or {}).get("script")
        return {
            "installed": found is not None,
            "kind": (found or {}).get("kind"),
            "settings_file": str(target),
            "port": (found or {}).get("port"),
            # 中继文件在不在也报出来：真机事故就是它被宿主清掉，
            # 而症状只是"卡片不来"，不报这个字段用户查不到这一步。
            "relay_file": script,
            "relay_present": bool(script) and Path(script).is_file(),
        }

    def _model_status(self) -> dict[str, Any]:
        """模型建议的状态。**刻意不含 api_key**——它不该出现在任何回显里。"""
        advisor = getattr(self, "_advisor", None)
        if advisor is None:
            return {"enabled": False, "configured": False, "model": "",
                    "protocol": "", "missing": "未初始化"}
        try:
            parts = urlsplit(advisor.base_url)
            safe_base_url = urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1],
                                        parts.path, parts.query, parts.fragment))
        except ValueError:
            safe_base_url = ""
        return {
            "enabled": advisor.enabled,
            "configured": advisor.configured(),
            "model": advisor.model,
            "protocol": advisor.protocol,
            "base_url": safe_base_url,
            "missing": advisor.missing(),
        }

    @plugin_entry(
        id="dump_events",
        name=tr("entry.dump_events.name", default="导出最近事件"),
        description=tr(
            "entry.dump_events.description",
            default="读一次观测源，返回最近 N 条统一事件，用于确认解析是否正确。",
        ),
        llm_result_fields=["count", "events"],
    )
    async def dump_events(self, count: int = 10, **_) -> DumpEventsReply:
        """一次性读两个观测源，返回最近 ``count`` 条统一事件。

        刻意不做增量：这是给人确认"解析对不对劲"的入口，不是常驻轮询。
        常驻轮询（M0-lite-4）用适配器的 offset / rowid 水位。
        """
        count = max(1, min(int(count), 100))
        config = await self._plugin_config()
        section = _watch_section(config)
        sources: dict[str, str] = {}
        events: list[UnifiedEvent] = []

        projects_dir = _expand(section.get("claude_projects_dir"))
        if projects_dir is not None and projects_dir.is_dir():
            events.extend(await asyncio.to_thread(
                self._recent_transcript_events, projects_dir, count))
            sources["claude_code_transcript"] = str(projects_dir)
        else:
            sources["claude_code_transcript"] = "未配置或目录不存在"

        db_path = _expand(section.get("cc_switch_db"))
        if db_path is not None and db_path.is_file():
            events.extend(await asyncio.to_thread(
                self._recent_gateway_events, db_path, count))
            sources["gateway_metadata"] = str(db_path)
        else:
            sources["gateway_metadata"] = "未配置或文件不存在"

        trimmed = events[-count:]
        self.logger.info(
            "dump_events：读到的源 transcript={} gateway={}，解析 {} 条，返回 {} 条",
            sources.get("claude_code_transcript", "?"),
            sources.get("gateway_metadata", "?"),
            len(events), len(trimmed),
        )
        return DumpEventsReply(
            count=len(trimmed),
            events=[e.model_dump() for e in trimmed],
            sources=sources,
        )

    @plugin_entry(
        id="scan_now",
        name=tr("entry.scan_now.name", default="立即扫描一次"),
        description=tr(
            "entry.scan_now.description",
            default="同步读一次观测源并跑规则判定，返回事件数 / 命中数 / 预计播报数与规则分布。"
                    "只读诊断，不发送任何播报。",
        ),
        llm_result_fields=["events_read", "hits", "broadcasts", "top_rules"],
    )
    async def scan_now(self, **_) -> ScanNowReply:
        """立即跑一次「观测 + 规则判定」，但**不播报**。

        常驻观测不在这里：它在 ``watch_tick`` 的 ``@timer_interval(3s)`` 里
        （入口只在被调用时跑，靠入口做常驻观测等于没人调就完全不观测）。
        这个入口是给真机调试用的——点一下就知道解析和规则对不对，
        不用等 3 秒，也不用真往聊天窗里发消息。

        读盘丢进线程：入口跑在 entry loop 里，阻塞它会拖慢同 loop 上的其它调用。
        """
        config = await self._plugin_config()
        return await asyncio.to_thread(diagnose, config, log=self.logger)

    @plugin_entry(
        id="pending_list",
        name=tr("entry.pending_list.name", default="审批待办"),
        description=tr(
            "entry.pending_list.description",
            default="返回未决与已了结（未清理）的审批：会话、命令、建立时间、状态、"
                    "decided_by。过期不删，保留一段时间供事后查。",
        ),
        llm_result_fields=["count", "pending"],
    )
    async def pending_list(self, limit: int = 50, **_) -> PendingListReply:
        """审批待办清单。过期条目也在里面——它们正是"当时到底问过什么"的证据。"""
        if self._approval is None:
            return PendingListReply(count=0, pending=0, items=[])
        items = self._approval.snapshot()[: max(1, min(int(limit), 200))]
        pending = self._approval.undecided_count()
        self.logger.info("pending_list：{} 条（其中未决 {}）", len(items), pending)
        return PendingListReply(count=len(items), pending=pending, items=items)

    @plugin_entry(
        id="audit_list",
        name=tr("entry.audit_list.name", default="审批审计"),
        description=tr(
            "entry.audit_list.description",
            default="返回每次审批决定的审计：时间、命令、决定、decided_by"
                    "（user/ai/expired）、模型、理由。附带纯文本便于导出。",
        ),
        llm_result_fields=["count"],
    )
    async def audit_list(self, limit: int = 100, **_) -> AuditListReply:
        """审批审计。每次决定都写一条；text 字段可直接复制走。"""
        if self._approval is None:
            return AuditListReply(count=0, items=[], text="# 同桌猫审批审计（共 0 条）")
        rows = self._approval.audit_rows()[: max(1, min(int(limit), 500))]
        self.logger.info("audit_list：{} 条", len(rows))
        return AuditListReply(count=len(rows), items=rows,
                              text=self._approval.audit_text())

    # ── 一次性读取（不走增量水位） ──────────────────────────────────────────

    def _recent_transcript_events(self, projects_dir: Path, count: int) -> list[UnifiedEvent]:
        """往回扫最近一个转录文件的末尾，解析出事件。"""
        files = iter_transcript_files(projects_dir)
        if not files:
            self.logger.info("转录目录下没有 jsonl：{}", projects_dir)
            return []
        newest = files[0]
        size = newest.stat().st_size
        self.logger.info("转录 tail：{} 末尾 {} 字节",
                         newest.name, min(size, TRANSCRIPT_TAIL_BYTES))
        return _scan_transcript_tail(projects_dir, count)

    def _recent_gateway_events(self, db_path: Path, count: int) -> list[UnifiedEvent]:
        """按 rowid 取最后 count 行（一次性，不动常驻水位）。"""
        events = _scan_gateway_tail(db_path, count)
        self.logger.info("网关账本：取回 {} 条", len(events))
        return events
