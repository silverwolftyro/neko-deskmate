"""Configuration parsing, model factories, and hosted UI schemas.

This module is intentionally independent of the plugin entry point.  The entry
point re-exports the public names so existing imports and runtime monkeypatch
seams keep working.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .approval import VERBOSITIES, VERBOSITY_STANDARD
from .auto_review import AutoReviewer
from .background import normalize_background_silence
from .input_control_guard import (
    DEFAULT_INPUT_GUARD_ACTIVE_LEASE_SECONDS,
    DEFAULT_INPUT_GUARD_TIMEOUT_SECONDS,
)
from .model_advice import ModelAdvisor
from .progress import ROLE_BOUNDARY
from .tracker import DEFAULT_CONFIG, TrackerConfig
from .waiting_view import (
    DEFAULT_HUB_DETAIL_OPTIONS,
    normalize_hub_card_mode,
    normalize_hub_intent_mode,
    normalize_hub_tool_name_mode,
    normalize_stopped_retention,
)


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
    hub_intent_mode: str | None = Field(
        default=None, strict=True, pattern=r"^(stage|expected|compare|both|goal|direction)$")
    hub_tool_name_mode: str | None = Field(
        default=None, strict=True, pattern=r"^(original|zh|both)$")
    hub_detail_natural: bool | None = Field(default=None, strict=True)
    hub_detail_stage: bool | None = Field(default=None, strict=True)
    hub_detail_concise: bool | None = Field(default=None, strict=True)
    hub_recent_behavior: bool | None = Field(default=None, strict=True)
    hub_task_card_mode: str | None = Field(
        default=None, strict=True, pattern=r"^(minimal|tree)$")


class StatusReply(BaseModel):
    """status 入口的输出契约。返回模型实例，不要返回 dict。"""

    status: str = Field(description="running / stopped")
    plugin_id: str = Field(description="插件 id，恒为 agent_deskmate")
    source: str = Field(description="播报来源标签，恒为 agent_deskmate")
    stage: str = Field(description="当前所处的 M0-lite 阶段")
    uptime_sec: float | None = Field(default=None, description="运行秒数；未启动为 null")
    adapters: dict[str, str] = Field(default_factory=dict, description="各观测适配器的就绪状态")
    external_events: dict[str, int] = Field(
        default_factory=dict,
        description="外部 Agent 事件入口：queued / capacity / received / dropped / last_received_at",
    )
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


def _hub_intent_mode(config: dict[str, Any]) -> str:
    """Read the user's preferred Hub intent layer without changing collection."""
    return normalize_hub_intent_mode(
        _tracker_section(config).get("hub_intent_mode"))


def _hub_tool_name_mode(config: dict[str, Any]) -> str:
    return normalize_hub_tool_name_mode(
        _tracker_section(config).get("hub_tool_name_mode"))


def _hub_recent_behavior(config: dict[str, Any]) -> bool:
    """第二行近期行为默认关闭，避免额外展示开销与信息噪声。"""
    return _to_bool(_tracker_section(config).get("hub_recent_behavior"), False)


def _hub_card_mode(config: dict[str, Any]) -> str:
    return normalize_hub_card_mode(
        _tracker_section(config).get("hub_task_card_mode"))


def _hub_detail_options(config: dict[str, Any]) -> tuple[str, ...]:
    section = _tracker_section(config)
    defaults = {"natural": True, "stage": True, "concise": False}
    return tuple(
        name for name in DEFAULT_HUB_DETAIL_OPTIONS + ("concise",)
        if _to_bool(section.get(f"hub_detail_{name}"), defaults[name])
    )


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


def _verbosity_of(config: dict[str, Any]) -> str:
    """「这是什么」讲多细。认不出的值按 standard——不猜用户想要多细。"""
    raw = str(_approval_section(config).get("explain_verbosity")
              or VERBOSITY_STANDARD).strip().lower()
    return raw if raw in VERBOSITIES else VERBOSITY_STANDARD


def _explain_context_enabled(config: dict[str, Any]) -> bool:
    """复核是否附带 Claude Code / Codex 对话上下文。默认关，关闭时完全不读文件。"""
    return _to_bool(_approval_section(config).get("explain_include_context"), False)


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


_REVIEWER_GAP: list[str] = [""]


def _broadcast_reviewer(config: dict[str, Any]) -> AutoReviewer | None:
    """按配置造 B11 的审查客户端。**没配 / 没开 / 缺东西都返回 None**。

    复用 ``[agent_deskmate.auto_review]`` 那一整节——同一个模型端点、
    同一份 key、同一个开关。不另起一节的理由：那是两个开关管同一件事，
    用户开了 B9 以为 B11 也跟着开（或反过来），而面板要多解释一遍。

    返回 None 时 B11 这条路整个不存在，播报照旧——**这就是 fail-open**。
    """
    return _reviewer_from_config(config)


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
