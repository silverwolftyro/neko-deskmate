"""Approval card creation and settlement runtime.

The plugin entry point resolves rendering, mapping, and SDK exception patch
seams per call.  This module never invokes models directly, changes approval
state, or writes hook responses.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .agent_identity import agent_display


@dataclass(frozen=True, slots=True)
class ApprovalCardDeps:
    """Entry-point globals resolved once per approval card operation."""

    describe_actor: Callable[..., str]
    advice_state_fallback: str
    conclusion_unsure: str
    request_has_command: Callable[[Any], bool]
    asyncio: Any
    command_of: Callable[[Any], str]
    tool_action_summary: Callable[[str, Any], str]
    plan_review_tool: str
    build_card_html: Callable[..., str]
    card_css: str
    build_card_actions: Callable[..., Any]
    card_submission_error: type[BaseException]
    decided_by_terminal: str
    decided_by_user: str
    decided_by_ai: str
    approve_allow: str
    auto_allow_notice: Callable[..., str]
    build_result_html: Callable[[str], str]


async def create_approval_card(host: Any, pending: Any, deps: ApprovalCardDeps) -> None:
    request = pending.request
    # 主语用归因语法生成，和播报说同一套话——不能卡片一套、播报一套。
    subject = deps.describe_actor(
        executor=request.agent or "claude-code",
        requester_evidence="", requester=None,
    )
    body = request.tool_summary or request.tool_name or "未知工具"
    if not deps.request_has_command(request):
        # 计划正文、文件路径与文件内容都不是 shell 命令：不要让命令建议
        # 模型把它们当命令猜，也不让后续规则层解析文件路径。
        advice = {"state": deps.advice_state_fallback,
                  "conclusion": deps.conclusion_unsure,
                  "reason": "", "basis": ""}
    else:
        advice = await host._advice_for_card(pending)
    # 整份建议留在记录上：解释卡要显示模型的理由与依据（规格 P3）。
    pending.advice = advice
    # 红字递减（规格 Q3）：先记一次命中，再按"第几次"决定警示长成
    # 红字还是徽标。**只影响外观**——门控那边一个字节都没改。
    warning = await deps.asyncio.to_thread(host._warning_policy, pending)
    # 卡片与模型用**同一份完整命令**（A 批 A1）：不再从截断的摘要反推。
    command = deps.command_of(request) if deps.request_has_command(request) else ""
    tool_action = (deps.tool_action_summary(request.tool_name, request.tool_input)
                   if not deps.request_has_command(request) and request.tool_name != deps.plan_review_tool
                   else "")
    # 2026-11-24 真机验收 §5.4：模型的结论不再进主卡，只进「这是什么」
    # （见 approval.explain_request 的 conclusion 参数）。这里仍然算 advice
    # 是为了审计与自动放行判断，卡片上不显示它。
    html = await deps.asyncio.to_thread(
        deps.build_card_html,
        subject=subject, tool_summary=body, session_id=request.session_id,
        working_directory=request.working_directory,
        advice_state=advice["state"],
        risk=pending.severity, action_class=pending.action_class,
        rule=pending.rule,
        command=command,
        command_request=deps.request_has_command(request),
        tool_action=tool_action,
        tool_name=request.tool_name,
        plan=request.plan,
        upstream=request.upstream, warning=warning,
        logger=host.logger,
        agent=request.agent,
        timeout_seconds=host._approval.timeout_seconds,
        uncertainty_reasons=pending.uncertainty_reasons,
        analysis=pending.analysis,
        target_missing=pending.target_missing,
    )
    try:
        card = await host.ctx.create_card(
            html=html,
            css=deps.card_css,
            actions=deps.build_card_actions(request.request_id, request.tool_name),
            summary=(f"审批：{subject} 请求审核计划"[:80]
                     if request.tool_name == "ExitPlanMode"
                     else f"审批：{subject} 请求执行 {body}"[:80]),
        )
    except deps.card_submission_error as exc:
        # 卡片发不出去≠审批不存在：hook 还在等，到期后会按 expired 收尾。
        host.logger.warning("审批卡片提交失败（{}），请求 {} 将走到期标记",
                            exc, request.request_id)
        return
    host._approval.attach_card(request.request_id, card.id)
    host.logger.info("审批卡片已弹出 {}（请求 {}）", card.id, request.request_id)


async def settle_approval_card(host: Any, pending: Any, deps: ApprovalCardDeps) -> None:
    """用户点完（或到期）后把卡片改成结果态，并清掉按钮防重复点。"""
    request = pending.request
    if not pending.card_id:
        return
    who = agent_display(request.agent)
    if pending.decided_by == deps.decided_by_terminal:
        note = "已在 Agent 终端处理，这张插件审批卡已同步结束。"
    elif pending.decided_by == deps.decided_by_user:
        if request.tool_name == deps.plan_review_tool:
            note = (f"已批准计划，{who} 已退出计划模式。"
                    if pending.decision == deps.approve_allow
                    else "已拒绝，继续留在计划模式修改计划。")
        else:
            note = (f"已允许，{who} 继续执行。"
                    if pending.decision == deps.approve_allow
                    else "已拒绝，这次调用被中止。")
    elif pending.decided_by == deps.decided_by_ai:
        # L2 只可能自动 allow。文案必须点明"凭你的授权"，不能写成插件自己的决定。
        # **两处都不写内部词**：不写"L2"（层级名），也不用审计那一版
        # 授权溯源（``v1:ai_judgement,auto_decide by=user``）——那是给
        # 事后对账的精确写法，印在卡片上就是让用户猜配置键名。
        # P2：与通知同一套三行。授权溯源与模型名进审计，不上屏。
        note = deps.auto_allow_notice(
            tool_name=pending.request.tool_name or "",
            command=deps.command_of(pending.request),
            reason=pending.judge_reason or "",
            rule=pending.rule or "",
        )
    else:
        # 到期：只陈述事实——宿主自己处理的，我们没做判断。
        # **不许出现"已自动拒绝"**，那是把宿主的决定安到插件头上。
        note = "已过期：宿主已自行处理，本插件未做判断。"
    try:
        card = host.ctx.get_card(pending.card_id)
        await card.update(html=deps.build_result_html(note), summary=note[:60], actions={})
    except deps.card_submission_error as exc:
        host.logger.warning("审批结果卡片更新失败（{}）：请求 {}",
                            exc, request.request_id)
    host._approval.mark_announced(request.request_id)
