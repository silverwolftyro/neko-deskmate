"""2026-12-01：「这是什么」按需复核与 Hub 允许按钮回归。"""
from __future__ import annotations

import asyncio
import json

from plugin.plugins.agent_deskmate import AgentDeskmatePlugin
from plugin.plugins.agent_deskmate.approval import ApprovalRequest, PendingApproval, build_explain_html
from plugin.plugins.agent_deskmate.commands import analyze_command
from plugin.plugins.agent_deskmate.model_advice import (
    STATE_BAD_RESPONSE,
    STATE_INVALID,
    STATE_OK,
    ExplanationReview,
    ModelAdvisor,
    _unwrap_text,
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
        "task_evidence": "用户要求检查未跟踪文件",
        "necessity": "目标不存在，没必要执行",
        "origin": "可能是审批联调，推测",
        "retention": "不存在，无保留问题",
        "recommendation": "deny",
        "reason": "没有实际收益",
        "alternative": "先使用 git status 查看",
    }, ensure_ascii=False))
    assert review.state == STATE_OK
    assert review.summary == "删除探针目录"
    assert review.task_evidence == "用户要求检查未跟踪文件"
    assert review.alternative == "先使用 git status 查看"
    assert review.recommendation == "deny"


def test_real_model_adapter_preserves_task_evidence_fields(monkeypatch) -> None:
    payload = {
        "summary": "删除构建目录",
        "task_evidence": "用户要求清理构建产物",
        "necessity": "这是任务的一部分",
        "alignment": "与任务一致",
        "recommendation": "deny",
        "reason": "目录仍被任务使用",
        "alternative": "先删除 dist 目录",
    }

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}}]}).encode("utf-8")

    monkeypatch.setattr("plugin.plugins.agent_deskmate.model_advice.open_http", lambda *_args, **_kwargs: Response())
    advisor = ModelAdvisor(protocol="openai", base_url="https://example.test/v1",
                           api_key="test", model="fake", enabled=True)
    review = advisor.explain(tool_name="Bash", command="rm -rf build/",
                             cwd=r"D:/repo", severity="critical", rule="delete",
                             action_class="irreversible", facts="",
                             intent={"user_task": "清理构建产物", "agent_lead": "删除 build"})
    assert review.task_evidence == "用户要求清理构建产物"
    assert review.alignment == "与任务一致"
    assert review.alternative == "先删除 dist 目录"


def test_real_model_adapter_unwraps_json_string_content(monkeypatch) -> None:
    payload = {
        "summary": "删除 build 目录，符合清理构建产物任务",
        "task_evidence": "清理构建产物",
        "necessity": "任务要求清理构建产物，build 是目标之一",
        "alignment": "与当前任务一致",
        "recommendation": "allow",
        "reason": "build 仅由本次清理任务使用",
        "alternative": "",
    }
    encoded = json.dumps(json.dumps(payload, ensure_ascii=False), ensure_ascii=False)

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": encoded}}]}).encode("utf-8")

    monkeypatch.setattr("plugin.plugins.agent_deskmate.model_advice.open_http", lambda *_args, **_kwargs: Response())
    advisor = ModelAdvisor(protocol="openai", base_url="https://example.test/v1",
                           api_key="test", model="fake", enabled=True)
    review = advisor.explain(tool_name="Bash", command="rm -rf build/",
                             cwd=r"D:/repo", severity="critical", rule="delete",
                             action_class="irreversible", facts="",
                             intent={"user_task": "清理构建产物", "agent_lead": "删除 build"})
    assert review.state == STATE_OK
    assert review.summary == payload["summary"]
    assert review.task_evidence == "清理构建产物"
    assert review.necessity == payload["necessity"]
    assert review.recommendation == "allow"


def test_unwrap_text_handles_single_quoted_and_repeated_json_strings() -> None:
    assert _unwrap_text("'" + json.dumps("UNSURE\n理由：测试") + "'") == "UNSURE\n理由：测试"
    double = json.dumps(json.dumps({"summary": "删除 build"}, ensure_ascii=False), ensure_ascii=False)
    assert _unwrap_text(double) == '{"summary": "删除 build"}'
    assert _unwrap_text("普通正文") == "普通正文"


def test_explanation_review_salvages_single_quoted_fields() -> None:
    review = parse_explanation_review(
        "{'summary':'删除 build 目录', 'task_evidence':'清理构建产物', "
        "'necessity':'build 是目标之一', 'recommendation':'deny', "
        "'reason':'build 仍被当前任务使用', 'alternative':'先删除 dist'}"
    )
    assert review.state == STATE_OK
    assert review.summary == "删除 build 目录"
    assert review.task_evidence == "清理构建产物"
    assert review.necessity == "build 是目标之一"
    assert review.recommendation == "deny"
    assert review.alternative == "先删除 dist"


def test_explain_html_shows_safe_failure_detail() -> None:
    markup = build_explain_html({
        "does": "删除 build 目录",
        "ask": "是否还需要 build？",
        "review_state": STATE_INVALID,
        "review_note": "模型复核失败，只展示规则层事实。",
        "review_detail": "响应里没有正文",
    })
    assert "响应里没有正文" in markup
    assert "模型复核失败" in markup


def test_explanation_request_has_enough_output_budget(monkeypatch) -> None:
    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "{}"}}]}).encode("utf-8")

    def fake_urlopen(request, **_kwargs):
        captured.update(json.loads(request.data))
        return Response()

    monkeypatch.setattr("plugin.plugins.agent_deskmate.model_advice.open_http", fake_urlopen)
    advisor = ModelAdvisor(protocol="openai", base_url="https://example.test/v1",
                           api_key="test", model="fake", enabled=True)
    advisor.explain(tool_name="Bash", command="rm -rf build/", cwd=r"D:/repo",
                    severity="critical", rule="delete", action_class="irreversible",
                    facts="")
    assert captured["max_tokens"] == 1200


def test_explanation_sse_response_does_not_retry(monkeypatch) -> None:
    calls = 0

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'data: {"choices":[{"message":{"content":"x"}}]}\n\n'

    def fake_open(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return Response()

    monkeypatch.setattr("plugin.plugins.agent_deskmate.model_advice.open_http", fake_open)
    advisor = ModelAdvisor(protocol="openai", base_url="https://example.test/v1",
                           api_key="test", model="fake", enabled=True)
    review = advisor.explain(tool_name="Bash", command="echo ok", cwd=r"D:/repo",
                             severity="notice", rule="", action_class="recoverable",
                             facts="")
    assert review.state == STATE_BAD_RESPONSE
    assert "SSE" in review.detail
    assert calls == 1


def test_explanation_prompt_redacts_context_secrets() -> None:
    prompt = build_explanation_prompt(
        tool_name="Bash", command="echo ok", cwd=r"D:\repo",
        severity="notice", rule="", action_class="recoverable", facts="",
        intent={"user_task": "token=sk-123456789", "agent_lead": "使用 GITHUB_TOKEN=ghp_abcdefghijklmnop"},
    )
    assert "sk-123456789" not in prompt
    assert "ghp_abcdefghijklmnop" not in prompt
    assert "***" in prompt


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


def test_explanation_review_rejects_empty_payload_and_accepts_specific_raw_text() -> None:
    assert parse_explanation_review("```json\n{}\n```").state == STATE_INVALID
    fallback = parse_explanation_review("模型说：这个目标不存在，建议拒绝。")
    assert fallback.state == STATE_OK
    assert fallback.summary
    assert fallback.recommendation == "unsure"
    assert "直接中文解释" in fallback.detail
    assert parse_explanation_review("谨慎确认").state == STATE_INVALID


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
        "context_used": "yes",
        "prompt_alignment": "符合用户检查未跟踪文件的任务",
        "review_summary": "<script>alert(1)</script>",
        "review_task_evidence": "用户要求检查未跟踪文件",
        "review_necessity": "<script>alert(1)</script>",
        "review_alternative": "先使用 git status 查看",
        "review_origin": "联调探针",
        "review_retention": "无保留价值",
        "review_recommendation": "deny",
        "review_model_recommendation": "deny",
        "review_reason": "目标不存在",
    }
    markup = build_explain_html(explanation)
    assert "模型复核" in markup
    assert "任务匹配" in markup
    assert "任务依据" in markup
    assert "更安全做法" in markup
    assert "建议拒绝" in markup
    assert "<script>" not in markup
    assert "&lt;script&gt;" in markup


def test_explanation_review_is_not_cached_and_high_risk_allow_is_not_adopted() -> None:
    pending = _pending()
    pending.target_missing = False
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
    assert calls == 2
    assert not hasattr(pending, "explain_review")
    assert not hasattr(pending, "explain_review_key")
    assert captured["review_recommendation"] == "unsure"
    assert "未采纳" in captured["review_rule_reason"]
    assert "解析不确定" in captured["review_rule_reason"]
    assert "prompt_alignment" not in captured
    assert captured["review_necessity"] == ""
