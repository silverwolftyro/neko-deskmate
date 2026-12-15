"""Approval service startup assembly.

The plugin entry point resolves all patch seams per call and passes them through
``ApprovalServiceDeps``.  Gateway state and approval decisions stay in their own
modules; this module only preserves startup order and failure degradation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class ApprovalServiceDeps:
    """Entry-point globals resolved once per approval service startup."""

    thread_pool_executor: Callable[..., Any]
    advisor_from_config: Callable[[dict[str, Any]], Any]
    approval_section: Callable[[dict[str, Any]], dict[str, Any]]
    to_number: Callable[[Any, float], float]
    hooks_default_port: int
    default_timeout_seconds: float
    default_retention_seconds: float
    auto_off: str
    auto_low_risk_only: str
    input_guard_settings: Callable[[dict[str, Any]], tuple[bool, float, float]]
    input_control_store: Callable[[Any], Any]
    input_control_guard: Callable[..., Any]
    security_alert_store: Callable[[Any], Any]
    security_alert_manager: Callable[..., Any]
    approval_gateway: Callable[..., Any]
    ensure_relay_token: Callable[[Any], str]
    to_bool: Callable[[Any, bool], bool]
    counts_filename: str
    reviewer_gap: list[str]
    reviewer_from_config: Callable[[dict[str, Any]], Any]
    hook_timeout_seconds: float
    time: Any


def start_approval_service(host: Any, config: dict[str, Any], deps: ApprovalServiceDeps) -> None:
    """起审批 HTTP 服务（M0-lite-5 / 5a 门控）。

    刻意**不用 asyncio 任务**：AGENTS.md 说 startup 返回时它创建的任务会被
    取消，而审批要活到用户点按钮那一刻。守护线程不受影响。
    端口绑不上只让审批中继不可用，观测与播报照常跑。

    ``api_key`` 只用来判断"有没有 key"，**不落日志、不进卡片、不给模型**。
    """
    # 5b：模型建议客户端。零 key（默认）时它是配好的但 enabled=False，
    # 卡片建议块走降级文案，不会有人去调模型。
    host._advisor = deps.advisor_from_config(config)
    if host._advice_pool is None:
        # 有界并发：多张审批卡不能互相排到模型建议后面。
        # 放线程池是因为它是阻塞 IO，不能卡住审批 timer。
        host._advice_pool = deps.thread_pool_executor(
            max_workers=4, thread_name_prefix="deskmate-advice")
    if host._review_pool is None:
        host._review_pool = deps.thread_pool_executor(
            max_workers=1, thread_name_prefix="deskmate-review")
    section = deps.approval_section(config)
    port = int(deps.to_number(section.get("port"), deps.hooks_default_port))
    timeout = deps.to_number(section.get("timeout_mark_expired"), deps.default_timeout_seconds)
    retention = deps.to_number(section.get("retention_seconds"), deps.default_retention_seconds)
    auto_decide = str(section.get("auto_decide") or deps.auto_off).strip().lower()
    if auto_decide not in (deps.auto_off, deps.auto_low_risk_only):
        host.logger.warning(
            "approval.auto_decide 取值不明（{}），按 off 处理", auto_decide,
        )
        auto_decide = deps.auto_off
    input_enabled, input_timeout, input_lease = deps.input_guard_settings(config)
    host._input_guard_store = deps.input_control_store(
        host.data_path("input-control.json"))
    if host._input_guard_store.load_error:
        host.logger.warning("输入防护事件快照读取失败（{}），已保留损坏文件副本",
                            host._input_guard_store.load_error)
    host._input_guard = deps.input_control_guard(
        host._input_guard_store,
        enabled=input_enabled,
        timeout_seconds=input_timeout,
        active_lease_seconds=input_lease,
        audit_callback=lambda **fields: (
            host._approval._record_input_control_audit(**fields)  # noqa: SLF001
            if host._approval is not None else None
        ),
    )
    security_alert_store = deps.security_alert_store(
        host.data_path("security-alerts.json"))
    if security_alert_store.load_error:
        host.logger.warning(
            "安全告警快照读取失败（%s）", security_alert_store.load_error)
    host._security_alerts = deps.security_alert_manager(
        security_alert_store,
        audit_callback=lambda **fields: (
            host._approval._record_input_control_audit(**fields)  # noqa: SLF001
            if host._approval is not None else None
        ),
    )
    host._approval = deps.approval_gateway(
        host.logger,
        port=port,
        relay_token=deps.ensure_relay_token(host.data_path()),
        session_end_handler=host._on_agent_session_end,
        stop_handler=lambda agent, session, status, tasks, crons: host._stop_queue.put(
            (agent, session, status, tasks, crons, deps.time.time())),
        agent_event_handler=getattr(host, "_on_agent_observation_event", None),
        input_guard=host._input_guard,
        security_alerts=host._security_alerts,
        timeout_seconds=max(1.0, timeout),
        retention_seconds=max(60.0, retention),
        ai_judgement=deps.to_bool(section.get("ai_judgement"), False),
        auto_decide=auto_decide,
        auto_decide_max_severity=str(
            section.get("auto_decide_max_severity") or "notice").strip().lower(),
        has_api_key=bool(host._advisor.api_key),
        audit_path=host.data_path("audit.jsonl"),
        authorization_path=host.data_path("authorization.json"),
        warning_counts_path=host.data_path(deps.counts_filename),
        # **建议层的可用性单独传**（规格 Q4）：它跟 L2 的判断后端是两件事。
        # 曾经这里传的是"judge 在不在"，而 judge 恒为 None，于是模型建议
        # 明明在工作，启动行一直显示「生效=建议否」。
        advice_backend_ready=host._advisor.configured(),
        # B9 自动审查档。默认 None（没配 / 没签字都不接）。
        reviewer=deps.reviewer_from_config(config),
    )
    if deps.reviewer_gap[0]:
        host.logger.warning(
            "自动审查档已配置但不可用（{}），该档不生效", deps.reviewer_gap[0],
        )
    if not host._approval.start():
        host._approval = None
        return
    host._check_installed_hook_port(port)
    host._check_input_guard_hook(port)
    host._check_codex_relay()
    if timeout >= deps.hook_timeout_seconds:
        host.logger.error(
            "approval.timeout_mark_expired={}s 不小于 hooks.json 的 hook 超时 {}s，"
            "我们还没到期宿主就先断开了，pending 会永远等不到标记",
            timeout, deps.hook_timeout_seconds,
        )
