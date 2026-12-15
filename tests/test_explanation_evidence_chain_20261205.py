"""0.6.114：说明卡证据链、字段级降级与失败隐藏。"""
from __future__ import annotations

import asyncio
import json

import plugin.plugins.agent_deskmate as module
from plugin.plugins.agent_deskmate.approval import (
    ApprovalRequest,
    PendingApproval,
    build_explain_html,
)
from plugin.plugins.agent_deskmate.commands import analyze_command
from plugin.plugins.agent_deskmate.model_advice import (
    STATE_ERROR,
    STATE_OK,
    ExplanationReview,
    parse_explanation_review,
)


def _host(pending: PendingApproval, advisor, *, context: bool = False):
    class Gateway:
        def authorized_scopes(self):
            return ("ai_judgement",)

    class Logger:
        def info(self, *_args):
            pass

        def warning(self, *_args):
            pass

    host = object.__new__(module.AgentDeskmatePlugin)
    host._advisor = advisor
    host._approval = Gateway()
    host._advice_pool = None
    host._last_config = {"approval": {"explain_include_context": context}}
    host.logger = Logger()
    return host


def _pending(*, agent: str = "claude-code", transcript_path: str = "") -> PendingApproval:
    pending = PendingApproval(ApprovalRequest(
        request_id="r1", session_id="s1", tool_name="Bash",
        tool_summary="Bash: rm -rf build", full_command="rm -rf build",
        working_directory=r"D:\repo", agent=agent,
        transcript_path=transcript_path, turn_id="turn-1",
    ))
    pending.severity = "critical"
    pending.rule = "delete"
    pending.action_class = "irreversible"
    pending.analysis = analyze_command("rm -rf build", r"D:\repo")
    return pending


def test_parser_removes_only_generic_boilerplate_fields() -> None:
    review = parse_explanation_review(json.dumps({
        "summary": "删除 build 目录，与清理构建产物任务一致",
        "task_evidence": "清理构建产物",
        "necessity": "谨慎确认",
        "alignment": "证据不足",
        "recommendation": "deny",
        "reason": "请注意安全",
        "alternative": "建议确认后再执行",
    }, ensure_ascii=False))
    assert review.state == STATE_OK
    assert review.summary == "删除 build 目录，与清理构建产物任务一致"
    assert review.task_evidence == "清理构建产物"
    assert review.necessity == ""
    assert review.alignment == ""
    assert review.reason == ""
    assert review.alternative == ""


def test_renderer_keeps_model_report_when_task_evidence_is_rejected() -> None:
    markup = build_explain_html({
        "does": "删除 build 目录",
        "ask": "是否还需要该目录？",
        "context_used": "yes",
        "review_state": STATE_OK,
        "review_summary": "这一步会删除当前任务的构建目录",
        "review_evidence_rejected": "yes",
        "review_necessity": "任务要求清理构建产物，因此该目录是目标之一",
        "prompt_alignment": "与清理构建产物任务一致",
        "review_model_recommendation": "deny",
        "review_reason": "build 仍被当前编译任务使用",
        "review_alternative": "先删除 dist，保留 build 供本次编译使用",
        "context_user_task": "RAW-USER-CONTEXT-MUST-NOT-RENDER",
        "context_agent_lead": "RAW-AGENT-CONTEXT-MUST-NOT-RENDER",
    })
    assert "这一步会删除当前任务的构建目录" in markup
    assert "任务要求清理构建产物" in markup
    assert "模型建议" in markup
    assert "build 仍被当前编译任务使用" in markup
    assert "先删除 dist" in markup
    assert "引用未通过逐字核对" in markup
    assert "RAW-USER-CONTEXT" not in markup
    assert "RAW-AGENT-CONTEXT" not in markup


def test_renderer_hides_entire_model_block_on_failure() -> None:
    markup = build_explain_html({
        "does": "删除 build 目录",
        "ask": "是否还需要该目录？",
        "context_used": "yes",
        "review_state": STATE_ERROR,
        "review_summary": "陈旧模型结论",
        "review_necessity": "陈旧任务必要性",
        "prompt_alignment": "陈旧任务匹配",
        "review_model_recommendation": "allow",
        "review_reason": "陈旧模型理由",
        "review_alternative": "陈旧替代做法",
        "review_note": "模型复核失败，只展示规则层事实。",
    })
    assert "陈旧" not in markup
    assert "模型复核失败" in markup


def test_renderer_hides_stale_task_fields_without_context() -> None:
    markup = build_explain_html({
        "does": "删除 build 目录",
        "ask": "是否还需要该目录？",
        "context_used": "no",
        "review_state": STATE_OK,
        "review_summary": "删除 build 目录",
        "review_task_evidence": "陈旧任务依据",
        "review_necessity": "陈旧任务必要性",
        "prompt_alignment": "陈旧任务匹配",
    })
    assert "删除 build 目录" in markup
    assert "陈旧" not in markup


def test_review_marks_bad_evidence_and_never_returns_raw_context(tmp_path, monkeypatch) -> None:
    pending = _pending(transcript_path=str(tmp_path / "transcript.jsonl"))
    captured = {}

    class Advisor:
        enabled = True

        def missing(self):
            return ""

        def explain(self, **kwargs):
            captured.update(kwargs["intent"])
            return ExplanationReview(
                STATE_OK, summary="删除 build", task_evidence="模型改写过的证据",
                necessity="任务要求清理构建产物", recommendation="deny",
                reason="build 仍被使用", alternative="先删 dist", model="fake",
            )

    monkeypatch.setattr(module, "read_agent_intent", lambda *_a, **_k: {
        "user_task": "清理构建产物", "agent_lead": "先删除 build",
    })
    result = asyncio.run(_host(pending, Advisor(), context=True)._explanation_review(pending))
    assert captured == {"user_task": "清理构建产物", "agent_lead": "先删除 build"}
    assert result["task_evidence"] == ""
    assert result["evidence_rejected"] == "yes"
    assert result["necessity"] == "任务要求清理构建产物"
    assert "context_user_task" not in result
    assert "context_agent_lead" not in result


def test_context_enabled_but_unavailable_skips_model(tmp_path, monkeypatch) -> None:
    pending = _pending(transcript_path=str(tmp_path / "transcript.jsonl"))
    calls = 0

    class Advisor:
        enabled = True

        def missing(self):
            return ""

        def explain(self, **_kwargs):
            nonlocal calls
            calls += 1
            return ExplanationReview(STATE_OK, summary="不该调用", model="fake")

    monkeypatch.setattr(module, "read_agent_intent", lambda *_a, **_k: None)
    result = asyncio.run(_host(pending, Advisor(), context=True)._explanation_review(pending))
    assert calls == 0
    assert result["state"] == "no_context"
    assert result["context_used"] == "no"


def test_context_reason_distinguishes_missing_path(tmp_path) -> None:
    pending = _pending(transcript_path="")

    class Advisor:
        enabled = True

        def missing(self):
            return ""

        def explain(self, **_kwargs):
            raise AssertionError("missing path must skip model")

    result = asyncio.run(_host(pending, Advisor(), context=True)._explanation_review(pending))
    assert result["state"] == "no_context"
    assert result["context_reason"] == "missing_path"
    assert "没有提供转录路径" in result["note"]


def test_heredoc_explanation_uses_local_summary_without_model(tmp_path) -> None:
    command = "python - <<'PY'\nimport importlib\nprint(pending_snapshot(host))\nPY"
    pending = PendingApproval(ApprovalRequest(
        request_id="r-heredoc", session_id="s1", tool_name="Bash",
        tool_summary="Bash: python stdin script", full_command=command,
        working_directory=str(tmp_path),
    ))

    class Advisor:
        enabled = True

        def missing(self):
            return ""

        def explain(self, **_kwargs):
            raise AssertionError("heredoc summary must not call model")

    result = asyncio.run(_host(pending, Advisor(), context=True)._explanation_review(pending))
    assert result["state"] == STATE_OK
    assert result["context_reason"] == "local_heredoc"
    assert "运行 Python 标准输入脚本" in result["summary"]
    assert "动态加载本地 Python 模块" in result["summary"]
    assert "未调用模型" in result["detail"]


def test_codex_review_dispatches_agent_and_turn(monkeypatch) -> None:
    pending = _pending(agent="codex", transcript_path=r"C:\fake\rollout.jsonl")
    seen = {}

    class Advisor:
        enabled = True

        def missing(self):
            return ""

        def explain(self, **kwargs):
            seen["intent"] = kwargs["intent"]
            return ExplanationReview(STATE_OK, summary="检查状态", model="fake")

    def read(agent, path, **kwargs):
        seen.update(agent=agent, path=path, **kwargs)
        return {"user_task": "检查状态", "agent_lead": "先运行 git status"}

    monkeypatch.setattr(module, "read_agent_intent", read)
    result = asyncio.run(_host(pending, Advisor(), context=True)._explanation_review(pending))
    assert seen["agent"] == "codex"
    assert seen["path"] == r"C:\fake\rollout.jsonl"
    assert seen["turn_id"] == "turn-1"
    assert seen["intent"]["user_task"] == "检查状态"
    assert result["context_used"] == "yes"
