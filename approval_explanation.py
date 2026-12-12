"""Approval explanation content assembly.

The plugin entry point keeps request validation and card submission.  This module
only builds plan, tool, and command explanations and merges optional review
facts; it never finds requests, submits cards, or writes decisions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class ApprovalExplanationDeps:
    """Entry-point globals resolved once per explanation build."""

    plan_review_tool: str
    plan_review_explanation: Callable[..., dict[str, str]]
    request_has_command: Callable[[Any], bool]
    tool_action_explanation: Callable[..., dict[str, str]]
    asyncio: Any
    explain_request: Callable[..., dict[str, str]]
    command_of: Callable[[Any], str]
    advice_text: Callable[[str], str]
    advice_state_fallback: str
    advice_state_ready: str
    verbosity_of: Callable[[dict[str, Any]], str]
    describe_actor: Callable[..., str]
    safe_conclusion: Callable[..., tuple[str, str]]
    rule_conclusion: Callable[..., str]


async def build_approval_explanation(
    host: Any, pending: Any, deps: ApprovalExplanationDeps,
) -> dict[str, str]:
    """Build the explanation payload without submitting it."""
    if pending.request.tool_name == deps.plan_review_tool:
        # 计划审核有自己的语义：正文就是上下文，不需要转录定位，也不能
        # 回退成“未识别命令”。本地摘要零 API，避免模型把 Markdown 当 shell。
        explanation = deps.plan_review_explanation(
            plan=pending.request.plan,
            agent=pending.request.agent,
            working_directory=pending.request.working_directory,
            session_id=pending.request.session_id,
            timeout_seconds=host._approval.timeout_seconds,
        )
        return explanation
    if not deps.request_has_command(pending.request):
        # 文件路径、文件内容、搜索关键词都不是 shell 命令；用工具自身的
        # 语义解释，不再回退到“未识别命令”。
        explanation = deps.tool_action_explanation(
            tool_name=pending.request.tool_name,
            tool_input=pending.request.tool_input,
            agent=pending.request.agent,
            working_directory=pending.request.working_directory,
            session_id=pending.request.session_id,
            timeout_seconds=host._approval.timeout_seconds,
        )
        return explanation
    advice = getattr(pending, "advice", None) or {}
    explanation = await deps.asyncio.to_thread(
        deps.explain_request,
        tool_name=pending.request.tool_name,
        tool_summary=pending.request.tool_summary,
        working_directory=pending.request.working_directory,
        rule=pending.rule,
        severity=pending.severity,
        command=deps.command_of(pending.request),
        # 完整命令原文（A 批 A1）：主卡只显示前 80 字，全文在这里。
        full_command=deps.command_of(pending.request),
        model_reason=advice.get("reason", ""),
        basis=advice.get("basis", ""),
        # 没接入模型/没签字时那句陈述。主卡不放它（正文四行），
        # 但用户点「这是什么」时该看到。
        model_note=(deps.advice_text(advice.get("state", deps.advice_state_fallback))
                    if advice.get("state") != deps.advice_state_ready else ""),
        # 2026-11-24 真机验收 §5.4：模型的结论从主卡撤到这里。
        # 主卡正文只留「删哪个文件 + 允许/拒绝分别会怎样」。
        # advice_state 一并传过来：结论的三道闸门（只有真拿到建议才可能是
        # "建议允许" / 命令超长时为空 / 第三态不显示）现在守在这个函数里。
        conclusion=advice.get("conclusion", ""),
        advice_state=advice.get("state", deps.advice_state_fallback),
        session_id=pending.request.session_id,
        # E 批：卡片上「谁请求执行」「到期后由谁接手」按来源写。
        # 接 Codex 的 hooks 之后同一张卡会替 Codex 出现，那时还写着
        # Claude Code 就是错归因。
        agent=pending.request.agent,
        timeout_seconds=host._approval.timeout_seconds,
        verbosity=deps.verbosity_of(getattr(host, "_last_config", {}) or {}),
        # B7：执行者与上游从主卡搬进「这是什么」。
        subject=deps.describe_actor(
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
        review = await host._explanation_review(pending)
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
        safe, conflict = deps.safe_conclusion(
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
    explanation["rule_conclusion"] = deps.rule_conclusion(
        pending.rule, pending.severity, pending.action_class,
        unknown=explanation.get("unknown_commands") == "yes",
        uncertain=explanation.get("uncertain") == "yes",
    )
    return explanation
