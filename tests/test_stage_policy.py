"""Stage-task policy is deterministic, bounded, and provider-ready."""
from __future__ import annotations

from dataclasses import fields

from plugin.plugins.agent_deskmate.stage_policy import (
    DeterministicStagePolicy,
    StageContext,
    StageTask,
    apply_stage_policy,
    expected_from_lead,
    merge_stage,
    stage_from_lead,
    stage_from_tool,
    waiting_stage,
)


def test_lead_supplies_stage_and_only_explicit_future_clause_supplies_expected():
    stage = stage_from_lead("先定位标题回退分支，再补回归测试。")
    assert stage is not None
    assert stage.kind == "locate"
    assert stage.text == "先定位标题回退分支"
    assert stage.expected == "补回归测试"
    assert expected_from_lead("检查刷新链路") == ""
    assert stage_from_lead("继续") is None
    assert stage_from_lead("修改后验证").kind == "modify"


def test_tool_categories_map_to_conservative_stages():
    assert stage_from_tool("Read").kind == "locate"
    assert stage_from_tool("Edit").kind == "modify"
    assert stage_from_tool("UnknownTool").kind == "other"
    assert stage_from_tool("Bash").text == "推进当前任务"
    assert waiting_stage("approval", has_approval=True).text == "等待审批后继续"
    assert waiting_stage("plan_review").kind == "wait"


def test_same_stage_keeps_original_text_but_new_stage_replaces_it():
    first = StageTask(text="先定位标题回退分支", kind="locate")
    same = StageTask(text="检查另一个分支", kind="locate", expected="修改后验证")
    changed = StageTask(text="修改标题清洗", kind="modify")
    assert merge_stage(first.text, first.kind, "", same) == (
        first.text, "locate", "修改后验证")
    assert merge_stage(first.text, first.kind, "", changed) == (
        changed.text, "modify", "")


def test_stage_context_has_no_raw_conversation_fields():
    names = {item.name for item in fields(StageContext)}
    assert not names & {"prompt", "user_task", "command", "tool_input", "output", "reasoning"}
    assert {"stage_kind", "tool_kinds", "tool_ok", "waiting_kind", "observed_at"} <= names


def test_optional_policy_port_uses_bounded_result_and_falls_back_safely():
    fallback = stage_from_tool("Read")

    class FakePolicy:
        def derive(self, context: StageContext):
            assert context.stage_kind == "locate"
            return StageTask(text="定位面板加载错误", kind="locate", source="fake")

    selected = apply_stage_policy(FakePolicy(), StageContext(stage_kind="locate"), fallback)
    assert selected.text == "定位面板加载错误"
    assert selected.source == "fake"

    class NoResult:
        def derive(self, context: StageContext):
            return None

    class Broken:
        def derive(self, context: StageContext):
            raise RuntimeError("provider unavailable")

    assert apply_stage_policy(NoResult(), StageContext(), fallback) is fallback
    assert apply_stage_policy(Broken(), StageContext(), fallback) is fallback


def test_default_provider_uses_only_structured_facts():
    policy = DeterministicStagePolicy()
    assert policy.derive(StageContext(tool_kinds=("Read",))).kind == "locate"
    assert policy.derive(StageContext(test_status="running")).kind == "verify"
    assert policy.derive(StageContext(has_approval=True)).kind == "wait"
    assert policy.derive(StageContext(finished=True)).kind == "finish"
