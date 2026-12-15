"""On-demand explanation review for approval cards.

The plugin entry point resolves model, context, and evidence patch seams per
call.  This module only explains; it never submits cards, writes decisions, or
caches task context.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class ExplanationReviewDeps:
    """Entry-point globals resolved once per explanation review."""

    explain_context_enabled: Callable[[dict[str, Any]], bool]
    heredoc_script_summary: Callable[[str], str]
    command_of: Callable[[Any], str]
    state_ok: str
    state_disabled: str
    state_unauthorized: str
    state_no_key: str
    state_error: str
    asyncio: Any
    read_agent_intent: Callable[..., Any]
    local_facts_for: Callable[[Any], Any]
    task_evidence_supported: Callable[[str, Any], bool]


async def explanation_review(host: Any, pending: Any, deps: ExplanationReviewDeps) -> dict[str, str]:
    """「这是什么」的按需模型复核；只解释，绝不参与审批回填。

    上下文只作为本次模型输入，不缓存、不写盘、不进入说明卡。开关开启但
    当前调用无法定位时，不拿模型套话充数，直接保留本地事实。
    """
    context_enabled = deps.explain_context_enabled(
        getattr(host, "_last_config", {}) or {})
    local_script_summary = deps.heredoc_script_summary(deps.command_of(pending.request))
    if local_script_summary:
        host.logger.info("说明复核请求 {}：本地脚本摘要，未调用模型",
                         pending.request.request_id)
        return {
            "state": deps.state_ok,
            "summary": local_script_summary,
            "recommendation": "unsure",
            "origin": "本地脚本摘要（未调用模型）",
            "detail": "本地脚本摘要（未调用模型）",
            "context_used": "no",
            "context_reason": "local_heredoc",
        }
    intent = None
    context_reason = "not_attempted"
    advisor = host._advisor
    if advisor is None or not advisor.enabled:
        context_reason = "advisor_disabled"
        result = {"state": deps.state_disabled,
                  "note": "未开启模型建议，只能展示规则层能讲准的事实。"}
    elif "ai_judgement" not in host._approval.authorized_scopes():
        context_reason = "unauthorized"
        result = {"state": deps.state_unauthorized,
                  "note": "尚未授权模型建议，只能展示规则层事实。"}
    else:
        gap = advisor.missing()
        if gap:
            context_reason = "no_key"
            result = {"state": deps.state_no_key,
                      "note": "未配 key，无法做语义复核；仍可查看规则事实。"}
        else:
            if context_enabled:
                context_reasons: list[str] = []
                intent = await deps.asyncio.to_thread(
                    deps.read_agent_intent,
                    pending.request.agent,
                    pending.request.transcript_path,
                    tool_use_id=pending.request.tool_use_id,
                    tool_name=pending.request.tool_name,
                    command=deps.command_of(pending.request),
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
                        "note": host._context_unavailable_note(context_reason),
                    }
            else:
                context_reason = "disabled"
            if not context_enabled or intent is not None:
                loop = deps.asyncio.get_running_loop()
                explain_kwargs = dict(
                    tool_name=pending.request.tool_name,
                    command=deps.command_of(pending.request),
                    cwd=pending.request.working_directory or "",
                    severity=pending.severity,
                    rule=pending.rule,
                    action_class=pending.action_class,
                    facts=await deps.asyncio.to_thread(deps.local_facts_for, pending),
                    uncertainty_reasons=pending.uncertainty_reasons,
                    dry_run=bool(getattr(pending.analysis, "dry_run", False)),
                    intent=intent,
                )
                try:
                    if host._advice_pool is not None:
                        review = await loop.run_in_executor(
                            host._advice_pool,
                            lambda: advisor.explain(**explain_kwargs),
                        )
                    else:
                        review = await deps.asyncio.to_thread(
                            advisor.explain, **explain_kwargs)
                    result = review.as_dict()
                    if not intent:
                        for key in ("task_evidence", "necessity", "alignment"):
                            result[key] = ""
                    if (intent and result.get("task_evidence")
                            and not deps.task_evidence_supported(
                                result["task_evidence"], intent)):
                        result["task_evidence"] = ""
                        result["evidence_rejected"] = "yes"
                    if review.state != deps.state_ok:
                        result["note"] = (
                            "模型复核失败，只展示规则层能讲准的事实。"
                        )
                    elif review.detail:
                        result["note"] = (
                            "模型返回格式不完整，已展示可读部分；请勿当作决定依据。"
                        )
                except Exception as exc:  # noqa: BLE001  解释失败不能炸掉审批入口
                    host.logger.warning("解释复核异常（{}）", type(exc).__name__)
                    result = {"state": deps.state_error,
                              "note": "模型复核失败，只展示规则层事实。"}
    result["context_used"] = "yes" if intent else "no"
    result["context_reason"] = context_reason
    host.logger.info("解释复核请求 {}：state={} model={} context={} reason={}",
                     pending.request.request_id, result.get("state", ""),
                     result.get("model", ""), result["context_used"],
                     context_reason)
    return result
