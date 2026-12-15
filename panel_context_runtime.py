"""Settings panel context aggregation.

The plugin entry point keeps the UI registration decorator and resolves all
configuration, probing, and rendering patch seams per call through
``PanelContextDeps``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class PanelContextDeps:
    """Entry-point globals resolved once per panel context load."""

    hub_card_retention: Callable[[dict[str, Any]], dict[str, float]]
    mine_roots: Callable[[dict[str, Any]], list[Any]]
    has_model_key: Callable[[dict[str, Any]], bool]
    service_down: str
    asyncio: Any
    build_panel_state: Callable[..., dict[str, object]]
    to_bool: Callable[[Any, bool], bool]
    final_reply_mode: Callable[[Any], Any]
    background_silence_seconds: Callable[[dict[str, Any]], float]
    hub_intent_mode: Callable[[dict[str, Any]], str]
    hub_tool_name_mode: Callable[[dict[str, Any]], str]
    hub_detail_options: Callable[[dict[str, Any]], tuple[str, ...]]
    hub_recent_behavior: Callable[[dict[str, Any]], bool]
    input_guard_settings: Callable[[dict[str, Any]], tuple[bool, float, float]]
    explain_context_enabled: Callable[[dict[str, Any]], bool]
    time: Any
    hub_card_mode: Callable[[dict[str, Any]], str] = lambda _config: "minimal"


async def load_panel_context(host: Any, deps: PanelContextDeps) -> dict[str, object]:
    """设置面板要的那份状态。

    **判定不在这里**：hook 健康度走 ``hookhealth``（与启动自检同一套），
    汇总走 ``panel_state.build_panel_state``（纯函数）。这里只负责
    把插件的内部对象翻译成那两个函数的输入。

    取不到的值**不猜**：塞一个看起来像数据的占位符，比显示"未知"更坏。
    """
    config = await host._plugin_config()
    approval_cfg = (config.get("approval")
                    if isinstance(config.get("approval"), dict) else {})
    review_cfg = (config.get("auto_review")
                  if isinstance(config.get("auto_review"), dict) else {})
    progress_cfg = (config.get("progress")
                    if isinstance(config.get("progress"), dict) else {})
    card_retention = deps.hub_card_retention(config)

    roots = deps.mine_roots(config)
    api_key_set = deps.has_model_key(config)
    scopes = (list(host._approval.authorized_scopes())
              if host._approval is not None else [])

    sessions = []
    if host._tracker is not None:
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
            for s in host._tracker.sessions()
        ]

    approvals = []
    approval_stats: dict[str, int] = {}
    if host._approval is not None:
        try:
            approvals = host._approval.snapshot()
            approval_stats = host._approval.stats()
        except Exception as exc:  # 面板不该因为取不到快照就整个打不开
            host.logger.warning("面板取审批快照失败：{}", type(exc).__name__)
            approvals = []

    # 审批服务没起来时**不猜 hook 的状态**（2026-11-29 修）。
    # 原来是硬编码 {"state": "ok"}，面板于是渲染绿色「已装配」——
    # 而同一份 panel_context 里 ``running=False`` 又显示「插件已停止」，
    # 两个陈述互相矛盾，用户不知道该信哪个。
    # 「假状态比没有状态更糟」：没有状态用户会去查，假状态用户会以为装好了。
    # 服务起不来的常见原因是端口被占，那时既判不了 hook 装没装，
    # 也根本收不到审批请求——说"查不了"才是事实。
    hook_health = {
        "state": deps.service_down,
        "tone": "danger",
        "title": "审批服务没起来，hook 状态查不了",
        "detail": ("审批 HTTP 服务没启动（最常见是端口被别的程序占了）。"
                   "这时候既判不了 hook 装没装，也收不到任何审批请求。"
                   "先看插件日志里「审批服务」那几行。"),
        "action": None,
    }
    if host._approval is not None:
        hook_health = await deps.asyncio.to_thread(host._panel_hook_health)

    # 本机 Agent 发现 + 会话清单可能扫目录、读 SQLite；整体移入线程。
    agents, agent_sessions = await deps.asyncio.to_thread(
        host._panel_agent_snapshot, config)

    return deps.build_panel_state(
        running=host._approval is not None and host._approval.running(),
        hook=hook_health,
        roots=roots,
        api_key_set=api_key_set,
        model_status=host._model_status(),
        notifications={
            "boundary_notify": deps.to_bool(progress_cfg.get("boundary_notify"), True),
            "failure_profile": str(progress_cfg.get("failure_profile") or "light"),
            "final_reply_mode": deps.final_reply_mode(
                progress_cfg.get("final_reply_mode")),
            "final_reply_completion": deps.to_bool(
                progress_cfg.get("final_reply_completion"), False),
            "voice": deps.to_bool(progress_cfg.get("voice"), True),
            "closed_user_exit_seconds": card_retention["user_exit"],
            "closed_session_clear_seconds": card_retention["session_clear"],
            "closed_unknown_seconds": card_retention["unknown"],
            "background_silence_seconds": deps.background_silence_seconds(config),
            "hub_intent_mode": deps.hub_intent_mode(config),
            "hub_tool_name_mode": deps.hub_tool_name_mode(config),
            "hub_detail_natural": "natural" in deps.hub_detail_options(config),
            "hub_detail_stage": "stage" in deps.hub_detail_options(config),
            "hub_detail_concise": "concise" in deps.hub_detail_options(config),
            "hub_recent_behavior": deps.hub_recent_behavior(config),
            "hub_task_card_mode": deps.hub_card_mode(config),
            "input_guard_enabled": deps.to_bool(
                progress_cfg.get("input_guard_enabled"), True),
            "input_guard_timeout_seconds": int(deps.input_guard_settings(config)[1]),
            "input_guard_active_lease_seconds": int(deps.input_guard_settings(config)[2]),
            "input_guard_emergency_backend": str(
                progress_cfg.get("input_guard_emergency_backend") or "off"),
        },
        auto_review_enabled=deps.to_bool(review_cfg.get("enabled"), False),
        broadcast_review_stats={
            "submitted": host._review_submitted,
            "suppressed": host._review_suppressed,
            "failed": host._review_failed,
            "attempts": host._review_attempts,
        },
        authorized_scopes=scopes,
        explain_verbosity=str(approval_cfg.get("explain_verbosity") or "brief"),
        explain_include_context=deps.explain_context_enabled(
            getattr(host, "_last_config", {}) or {}),
        warning_emphasis=str(approval_cfg.get("warning_emphasis") or "first_n"),
        warning_first_n=int(approval_cfg.get("warning_first_n") or 3),
        speak=deps.to_bool(approval_cfg.get("broadcast_speak"), False),
        sessions=sessions,
        approvals=approvals,
        approval_stats=approval_stats,
        review_log=list(host._review_log),
        now=deps.time.time(),
        agents=agents,
        agent_sessions=agent_sessions,
        external_events=host._external_event_status(),
        dsh_observer=await deps.asyncio.to_thread(host._dsh_observer_status),
        input_guard=(
            host._input_guard.snapshot(unresolved_only=True)
            if getattr(host, "_input_guard", None) is not None else []
        ),
        security_alerts=(
            host._security_alerts.snapshot(open_only=True)
            if getattr(host, "_security_alerts", None) is not None else []
        ),
    )
