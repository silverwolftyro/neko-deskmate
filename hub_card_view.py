"""Compact Hub card rendering and safe subagent summaries.

This module is display-only. It never reads transcripts, commands, tool output,
prompts, or hidden reasoning; it consumes facts already held by the tracker.
"""
from __future__ import annotations

import html
from dataclasses import dataclass
from typing import Any

from .agent_identity import agent_display
from .agent_intent import clean_user_display_text
from .completion import activity_label
from .events import AGENT_CLAUDE_CODE
from .hub_card_css import COMPACT_CARD_CSS as COMPACT_CARD_CSS

HUB_CARD_MODES = ("minimal", "tree")


def normalize_hub_card_mode(value: object) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in HUB_CARD_MODES else "minimal"


@dataclass(frozen=True, slots=True)
class SubagentSummary:
    agent_id: str
    last_kind: str
    failed: int
    last_seen: float

    @property
    def label(self) -> str:
        return f"agent-{self.agent_id[:8]}" if self.agent_id else "agent-?"

    @property
    def state(self) -> str:
        return "error" if self.failed > 0 else "unknown"


def subagent_summaries(state: object) -> tuple[SubagentSummary, ...]:
    """Only Claude sidechains with the same session id can be attached."""
    if str(getattr(state, "agent", "")) != AGENT_CLAUDE_CODE:
        return ()
    seen = getattr(state, "subagent_seen", None) or {}
    failures = getattr(state, "subagent_fail", None) or {}
    kinds = getattr(state, "subagent_activity_kind", None) or {}
    rows = []
    for raw_id, raw_seen in seen.items():
        agent_id = str(raw_id or "").strip()
        if not agent_id:
            continue
        try:
            last_seen = float(raw_seen or 0.0)
        except (TypeError, ValueError):
            last_seen = 0.0
        try:
            failed = max(0, int(failures.get(agent_id, 0) or 0))
        except (TypeError, ValueError):
            failed = 0
        rows.append(SubagentSummary(
            agent_id=agent_id[:256],
            last_kind=str(kinds.get(agent_id) or "")[:80],
            failed=failed,
            last_seen=last_seen,
        ))
    rows.sort(key=lambda row: (row.failed > 0, row.last_seen), reverse=True)
    return tuple(rows[:32])


def _source_badge(agent: str) -> str:
    return {AGENT_CLAUDE_CODE: "CC", "codex": "CX", "dsh": "DSH"}.get(
        str(agent), agent_display(agent)[:2].upper() or "?")


def _goal(card: Any) -> str:
    value = clean_user_display_text(
        getattr(card, "intent_user_task", "") or
        getattr(card, "session_title", "") or
        str(getattr(card, "workspace", "") or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1] or
        "当前会话")
    return value or "当前会话"


def _status(card: Any) -> tuple[str, str]:
    if card.status == "error":
        return "卡住了", "danger"
    if getattr(card, "background_stale", False):
        return "后台状态未确认", "warn"
    blocking = bool(card.approvals) or card.waiting_kind in {
        "plan_review", "question", "approval"}
    if not blocking:
        if getattr(card, "background_status", "") == "active":
            return "运行中", "running"
        if getattr(card, "background_status", "") == "scheduled":
            return "定时唤醒中", "warn"
        if getattr(card, "background_status", "") == "unknown":
            return "结束状态未确认", "muted"
    if card.status == "waiting":
        return "等你回话", "warn"
    if card.status == "done":
        return "办完了", "done"
    if card.status == "stopped":
        return "已停止", "muted"
    if card.status == "idle":
        return "尚未开始", "muted"
    return "运行中", "running"


def _lead_action(card: Any) -> str:
    value = clean_user_display_text(getattr(card, "intent_agent_lead", ""))
    for prefix in ("我会", "我将", "让我", "接下来", "下一步", "先"):
        if value.startswith(prefix):
            value = value[len(prefix):].strip()
            break
    return value[:80]


def _action(card: Any) -> str:
    if card.status == "error":
        return "上次操作失败，尚未恢复"
    if getattr(card, "background_stale", False):
        return "后台状态超过确认时间 · 不会自动判定结束"
    blocking = bool(card.approvals) or card.waiting_kind in {
        "plan_review", "question", "approval"}
    if not blocking:
        if getattr(card, "background_status", "") == "active":
            return "后台任务仍在运行"
        if getattr(card, "background_status", "") == "scheduled":
            return "等待定时唤醒"
        if getattr(card, "background_status", "") == "unknown":
            return "结束状态未确认"
    if card.status == "waiting":
        if card.approvals:
            tool = str(card.approvals[0].tool_name or "")
            return "等待确认 · " + (activity_label(tool) if tool else "审批请求")
        if card.waiting_kind == "plan_review":
            return "等待计划审阅"
        if card.waiting_kind == "question":
            return "等待你回答"
        return "等待你输入"
    if card.status == "done":
        return "本轮已结束"
    lead = _lead_action(card)
    if lead:
        return lead
    doing = str(getattr(card, "doing", "") or "").strip()
    if doing.startswith("正在"):
        doing = doing[2:]
    if doing:
        tool = str(getattr(card, "current_tool", "") or "").strip()
        if tool and doing in {"执行命令", "处理其他事务"}:
            return f"{doing} · {tool}"
        return doing
    return "正在处理当前任务"


def _age(seconds: float) -> str:
    value = max(0, int(seconds or 0))
    if value < 60:
        return f"{value} 秒前"
    if value < 3600:
        return f"{value // 60} 分钟前"
    return f"{value // 3600} 小时前"


def render_subagents(card: Any, *, opened: bool, now: float) -> str:
    rows = tuple(getattr(card, "subagents", ()) or ())
    if not rows:
        return ""
    if not opened:
        return ""
    visible = rows[:4]
    body = "".join(
        '<div class="dmh-sub"><span class="dmh-dot ' + row.state + '"></span>'
        f'<span class="dmh-sub-name">{html.escape(row.label)}</span>'
        f'<span class="dmh-sub-act">{html.escape(activity_label(row.last_kind) if row.last_kind else "类别未知")}</span>'
        f'<span class="dmh-sub-state">{html.escape("异常" if row.failed > 0 else "未知")}</span>'
        f'<span class="dmh-sub-time">{html.escape(_age(now - row.last_seen))}</span></div>'
        for row in visible)
    if len(rows) > 4:
        body += f'<div class="dmh-more">+{len(rows) - 4} 个</div>'
    return f'<div class="dmh-subs">{body}</div>'


def render_compact_card(card: Any, *, expanded: bool, subs_open: bool,
                        mode: str, toggle_id: str, subs_toggle_id: str,
                        now: float, body_html: str = "", manage_html: str = "",
                        risk_badge: str = "") -> str:
    label, tone = _status(card)
    goal = _goal(card)
    action = _action(card)
    rows = tuple(getattr(card, "subagents", ()) or ()) if mode == "tree" else ()
    failed = sum(row.failed > 0 for row in rows)
    sub_summary = f"{len(rows)} 子代理" + (f" · {failed} 异常" if failed else "")
    sub_toggle = (
        f'<button class="dmh-sub-toggle" data-neko-action="{subs_toggle_id}">'
        f'{"▾ 收起" if subs_open else "▸ " + html.escape(sub_summary)}</button>'
    ) if rows else ""
    subs = render_subagents(card, opened=subs_open, now=now)
    state = "expanded" if expanded else "collapsed"
    return (
        f'<div class="session dmh {state} manage-menu {tone}" data-tone="{tone}" data-status="{card.status}">'
        '<div class="dmh-main">'
        f'<div class="dmh-r1"><span class="dmh-source">{html.escape(_source_badge(card.agent))}</span>'
        f'<span class="dmh-name">{html.escape(agent_display(card.agent))}</span>'
        f'<span class="dmh-chip {tone}">{html.escape(label)}</span>{risk_badge}'
        f'<span class="dmh-time">{html.escape(_elapsed_card(card.elapsed))}</span>'
        f'<button class="dmh-fold" data-neko-action="{toggle_id}" aria-label="展开或收起任务卡">'
        f'{"⌃" if expanded else "⌄"}</button></div>'
        f'<button class="dmh-goal" data-neko-action="{toggle_id}" title="展开或收起任务卡">{html.escape(goal)}</button>'
        f'<div class="dmh-act"><span class="dmh-act-icon">↳</span>'
        f'<span class="dmh-act-text">{html.escape(action)}</span>{sub_toggle}</div>'
        f'</div>{subs}{body_html if expanded else ""}{manage_html if expanded else ""}</div>'
    )


def _elapsed_card(seconds: float) -> str:
    value = max(0, int(seconds or 0))
    if value < 60:
        return f"{value} 秒"
    if value < 3600:
        return f"{value // 60} 分钟"
    return f"{value // 3600} 小时"
