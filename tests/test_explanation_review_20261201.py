"""2026-12-01：「这是什么」按需复核与 Hub 允许按钮回归。"""
from __future__ import annotations

import asyncio
import json

from plugin.plugins.agent_deskmate import AgentDeskmatePlugin
from plugin.plugins.agent_deskmate.approval import ApprovalRequest, PendingApproval, build_explain_html
from plugin.plugins.agent_deskmate.commands import analyze_command
from plugin.plugins.agent_deskmate.model_advice import (
    STATE_INVALID,
    STATE_OK,
    ExplanationReview,
    build_explanation_prompt,
    parse_explanation_review,
)


def _pending() -> PendingApproval:
    pending = PendingApproval(ApprovalRequest(
        request_id="r1", session_id="s1", tool_name="Bash",
        tool_summary="Bash: rm -rf D:/probe",
        full_command="rm -rf D:/probe",
        working_directory=r"C:\work",
    ))
    pending.severity = "critical"
    pending.rule = "delete"
    pending.action_class = "irreversible"
    return pending


def test_explanation_review_parses_strict_json() -> None:
    review = parse_explanation_review(json.dumps({
        "summary": "删除探针目录",
        "necessity": "目标不存在，没必要执行",
        "origin": "可能是审批联调，推测",
        "retention": "不存在，无保留问题",
        "recommendation": "deny",
        "reason": "没有实际收益",
    }, ensure_ascii=False))
    assert review.state == STATE_OK
    assert review.summary == "删除探针目录"
    assert review.recommendation == "deny"


def test_explanation_review_accepts_code_fence_and_normalises_recommendation() -> None:
    review = parse_explanation_review(
        '```json\n{"summary":"删除探针","recommendation":"建议拒绝"}\n```'
    )
    assert review.state == STATE_OK
    assert review.summary == "删除探针"
    assert review.recommendation == "deny"


def test_explanation_review_salvages_fields_from_truncated_json() -> None:
    review = parse_explanation_review(
        '{"summary":"删除探针目录","necessity":"目标不存在，没必要",'
        '"origin":"审批联调，推测","retention":"无保留价值",'
        '"recommendation":"deny","reason":"目标不存在，建议拒绝'
    )
    assert review.state == STATE_OK
    assert review.summary == "删除探针目录"
    assert review.necessity == "目标不存在，没必要"
    assert review.origin == "审批联调，推测"
    assert review.retention == "无保留价值"
    assert review.recommendation == "deny"
    assert review.reason == ""
    assert "未闭合" in review.detail


def test_explanation_review_rejects_empty_payload_but_keeps_raw_fallback() -> None:
    assert parse_explanation_review("```json\n{}\n```").state == STATE_INVALID
    fallback = parse_explanation_review("模型说：这个目标不存在，建议拒绝。")
    assert fallback.state == STATE_OK
    assert fallback.summary
    assert fallback.recommendation == "unsure"


def test_explanation_prompt_redacts_secrets_and_marks_prompt_unknown() -> None:
    prompt = build_explanation_prompt(
        tool_name="Bash", command="export TOKEN=secret-value; rm -rf x",
        cwd=r"C:\work", severity="critical", rule="delete",
        action_class="irreversible", facts="x：不存在",
    )
    assert "secret-value" not in prompt
    assert "初始 prompt：未提供" in prompt


def test_explanation_prompt_includes_uncertainty_reasons() -> None:
    prompt = build_explanation_prompt(
        tool_name="Bash", command="PATH=. rm -rf ~", cwd=r"D:\demo",
        severity="critical", rule="delete", action_class="irreversible",
        facts="~：存在", uncertainty_reasons=("dangerous_assignment",),
    )
    assert "dangerous_assignment" in prompt
    assert "初始 prompt：未提供" in prompt


def test_explain_html_renders_review_and_escapes_model_text() -> None:
    explanation = {
        "title": "这是什么",
        "does": "删除目录",
        "ask": "你还要吗？",
        "note": "事实",
        "prompt_alignment": "无法核对初始 prompt",
        "review_summary": "<script>alert(1)</script>",
        "review_necessity": "没必要",
        "review_origin": "联调探针",
        "review_retention": "无保留价值",
        "review_recommendation": "deny",
        "review_reason": "目标不存在",
    }
    markup = build_explain_html(explanation)
    assert "模型复核" in markup
    assert "与初始任务" in markup
    assert "建议拒绝" in markup
    assert "<script>" not in markup
    assert "&lt;script&gt;" in markup


def test_explanation_review_is_cached_and_high_risk_allow_is_not_adopted() -> None:
    pending = _pending()
    pending.analysis = analyze_command("PATH=. rm -rf D:/probe", r"C:\work")
    calls = 0

    class Advisor:
        enabled = True

        def missing(self) -> str:
            return ""

        def explain(self, **_kwargs):
            nonlocal calls
            calls += 1
            return ExplanationReview(
                STATE_OK, summary="删除探针", necessity="没必要",
                origin="联调", retention="无", recommendation="allow",
                reason="模型错了", model="fake",
            )

    class Gateway:
        timeout_seconds = 10.0

        def authorized_scopes(self):
            return ("ai_judgement",)

        def find(self, request_id):
            return pending if request_id == "r1" else None

    class Logger:
        def info(self, *_args):
            pass

        def warning(self, *_args):
            pass

    host = object.__new__(AgentDeskmatePlugin)
    host._advisor = Advisor()
    host._approval = Gateway()
    host._advice_pool = None
    host._last_config = {}
    host.logger = Logger()
    captured = {}

    async def show(_pending, explanation):
        captured.update(explanation)

    host._show_explain_card = show
    asyncio.run(host.approval_explain("r1", {}))
    asyncio.run(host.approval_explain("r1", {}))
    assert calls == 1
    assert captured["review_recommendation"] == "unsure"
    assert "未采纳" in captured["review_reason"]
    assert "解析不确定" in captured["review_reason"]
    assert "无法核对" in captured["prompt_alignment"]
