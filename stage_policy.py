"""Bounded, deterministic Hub stage-task policy with an optional provider port.

The default path uses only in-memory display facts.  It never reads transcripts,
commands, tool output, user prompts or hidden reasoning, and never calls a model.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from .agent_intent import clean_intent_text

STAGE_KINDS = frozenset({"locate", "modify", "verify", "wait", "finish", "other"})
STAGE_TEXT = {
    "locate": "定位当前问题",
    "modify": "修改相关代码或配置",
    "verify": "运行回归与验证",
    "wait": "等待你处理后继续",
    "finish": "整理本次结果",
    "other": "推进当前任务",
}
TOOL_STAGE = {
    "Read": "locate", "Grep": "locate", "Glob": "locate",
    "WebSearch": "locate", "WebFetch": "locate",
    "Edit": "modify", "Write": "modify", "MultiEdit": "modify",
    "NotebookEdit": "modify", "TodoWrite": "modify",
    "TaskCreate": "modify", "TaskUpdate": "modify",
}
_LEAD_STAGE = (
    ("verify", re.compile(r"测试|验证|回归|编译|构建|打包|装载|部署|运行")),
    ("modify", re.compile(r"修改|编辑|写入|更新|创建|删除|修复|配置|实现")),
    ("locate", re.compile(r"定位|检查|读取|搜索|检索|排查|分析|复现|查看|收集")),
    ("wait", re.compile(r"等待|审批|确认|补充|回答")),
    ("finish", re.compile(r"整理|归档|总结|收尾")),
)
_FUTURE_CLAUSE = re.compile(
    r"^(?:接下来|下一步|然后|随后|之后|再(?:来)?\s*)(.+)$",
)


@dataclass(frozen=True, slots=True)
class StageTask:
    """One bounded display sentence; no raw event or conversation content."""

    text: str
    expected: str = ""
    kind: str = "other"
    source: str = "deterministic"

    def __post_init__(self) -> None:
        if self.kind not in STAGE_KINDS:
            raise ValueError("unknown stage kind")
        text = clean_intent_text(self.text, 80)
        expected = clean_intent_text(self.expected, 40)
        source = clean_intent_text(self.source, 16) or "deterministic"
        if not text:
            raise ValueError("empty stage text")
        object.__setattr__(self, "text", text)
        object.__setattr__(self, "expected", expected)
        object.__setattr__(self, "source", source)


@dataclass(frozen=True, slots=True)
class StageContext:
    """Privacy-bounded facts available to a future stage provider."""

    stage_kind: str = ""
    tool_kinds: tuple[str, ...] = ()
    tool_ok: bool | None = None
    test_status: str = ""
    waiting_kind: str = ""
    has_approval: bool = False
    finished: bool = False
    expected_task: str = ""
    observed_at: float = 0.0


class StagePolicy(Protocol):
    """Optional provider port; ``None`` means use the deterministic fallback."""

    def derive(self, context: StageContext) -> StageTask | None: ...


def _first_action_clause(text: str) -> str:
    value = clean_intent_text(text, 80)
    return re.split(r"[，,。！？!?；;\n]", value, maxsplit=1)[0].strip()


def _kind_of_text(text: str) -> str:
    matches: list[tuple[int, int, str]] = []
    for order, (kind, pattern) in enumerate(_LEAD_STAGE):
        match = pattern.search(text)
        if match:
            matches.append((match.start(), order, kind))
    return min(matches)[2] if matches else ""


def expected_from_lead(lead: str) -> str:
    """Extract only an explicitly marked future clause; never infer a plan."""
    value = clean_intent_text(lead, 80)
    for clause in re.split(r"[，,。！？!?；;\n]", value):
        match = _FUTURE_CLAUSE.match(clause.strip())
        if match and match.group(1).strip():
            return clean_intent_text(match.group(1), 40)
    return ""


def stage_from_lead(lead: str) -> StageTask | None:
    text = _first_action_clause(lead)
    kind = _kind_of_text(text)
    if not text or not kind:
        return None
    return StageTask(text=text, expected=expected_from_lead(lead), kind=kind)


def stage_from_tool(kind: object) -> StageTask:
    name = str(kind or "").strip()
    stage = TOOL_STAGE.get(name, "other")
    return StageTask(text=STAGE_TEXT[stage], kind=stage)


def waiting_stage(kind: object = "", *, has_approval: bool = False) -> StageTask:
    waiting = str(kind or "").strip()
    if has_approval or waiting == "approval":
        text = "等待审批后继续"
    elif waiting == "plan_review":
        text = "等待计划审阅后继续"
    elif waiting == "question":
        text = "等待你回答后继续"
    elif waiting == "input":
        text = "等待你输入后继续"
    elif waiting == "background":
        text = "等待后台任务后继续"
    else:
        text = STAGE_TEXT["wait"]
    return StageTask(text=text, kind="wait")


def finished_stage() -> StageTask:
    return StageTask(text=STAGE_TEXT["finish"], kind="finish")


def merge_stage(current_text: str, current_kind: str, current_expected: str,
                candidate: StageTask) -> tuple[str, str, str]:
    """Keep the original sentence while the stage kind is unchanged."""
    expected = candidate.expected or current_expected
    if current_kind == candidate.kind and current_text:
        return current_text, current_kind, expected
    return candidate.text, candidate.kind, expected


class DeterministicStagePolicy:
    """Default provider used only when explicitly injected by a caller."""

    def derive(self, context: StageContext) -> StageTask | None:
        if context.has_approval or context.waiting_kind:
            return waiting_stage(context.waiting_kind,
                                 has_approval=context.has_approval)
        if context.finished:
            return finished_stage()
        if context.test_status in {"running", "passed", "failed", "unknown"}:
            return StageTask(text=STAGE_TEXT["verify"], kind="verify",
                             expected=context.expected_task)
        for tool in reversed(context.tool_kinds):
            stage = TOOL_STAGE.get(str(tool or "").strip())
            if stage:
                return StageTask(text=STAGE_TEXT[stage], kind=stage,
                                 expected=context.expected_task)
        kind = context.stage_kind if context.stage_kind in STAGE_KINDS else "other"
        return StageTask(text=STAGE_TEXT[kind], kind=kind,
                         expected=context.expected_task)


def apply_stage_policy(policy: StagePolicy | None, context: StageContext,
                       fallback: StageTask) -> StageTask:
    """Apply an optional provider without letting it break tracker progress."""
    if policy is None:
        return fallback
    try:
        candidate = policy.derive(context)
    except Exception:
        return fallback
    if not isinstance(candidate, StageTask):
        return fallback
    return candidate
