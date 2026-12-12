"""Approval decision entry runtime.

The plugin entry point keeps UI/plugin decorators and resolves decision constants
and result constructors per call.  This function only validates card credentials,
invokes Gateway resolve/grant_rule, and maps outcomes; it does not implement the
state machine, write audit rows, or fill hook responses.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class ApprovalDecideDeps:
    """Entry-point globals resolved once per approval decision."""

    decided_by_user: str
    approve_allow: str
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


async def decide_approval(host: Any, request_id: str, decision: str, _ctx: dict, scope: str, option: str, deps: ApprovalDecideDeps):
    """卡片按钮的落点。幂等：重复点击只有第一次算数。

    ``scope`` 是 AgentHUD 任务卡那四个按钮带来的（0.6.26）：

    - ``once`` —— 只这一次（默认，聊天里那张卡一直是这个）
    - ``session`` —— 这件事里都允许：同会话同形状的下次不问了
    - ``always`` —— 始终允许：同形状的以后不问了

    **规则在 resolve 之后写**：请求已经解决才记"下次别再问"。
    顺序反了会出现"卡片点了没用、规则却记上了"。

    规则表只收可恢复类——`~` / 盘根 / 系统目录 / 工作区外 / 无界通配符 /
    `.git` 一律不进（`allowrules.rule_key` 里那道墙）。所以对那些点
    「始终允许」，这一次照旧放行，下一次照旧问。
    """
    if host._approval is None:
        return deps.err(deps.sdk_error("审批服务未运行"))
    if not isinstance(_ctx, dict) or not str(_ctx.get("card_id") or "").strip():
        return deps.err(deps.sdk_error("审批决定必须来自卡片（缺少 card_id），已拒绝执行"))
    outcome = host._approval.resolve(request_id, decision, decided_by=deps.decided_by_user,
                                     option=option)
    if outcome == "resolved" and decision == deps.approve_allow:
        # 只在真的解决了之后记。``grant_rule`` 自己还会再判一次类别，
        # 不够格的它会原样返回 resolved——那正是"放行但不记"。
        host._approval.grant_rule(request_id, scope)
    if outcome == "unknown":
        return deps.err(deps.sdk_error("找不到这个审批请求（可能已过期并被清理）"))
    if outcome == "expired":
        # 过期卡片：不回填，明确告诉用户这条已经不算数了。
        return deps.ok({"message": "这条已过期（宿主已自行处理），不再回填"})
    if outcome == "already-resolved":
        return deps.ok({"message": "这个请求已经决定过了"})
    return deps.ok({"message": "已允许" if decision == deps.approve_allow else "已拒绝"})
