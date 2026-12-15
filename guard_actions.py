"""Input-control and security-alert action runtimes.

The plugin entry point keeps UI/plugin decorators and resolves time and character
helpers per call.  These functions only validate the current Hub view, invoke
guard/alert services, and refresh the view; they never fabricate stop or repair
state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class GuardActionDeps:
    """Entry-point globals resolved once per guard action."""

    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]
    time: Any
    lanlan_of: Callable[[Any], str | None]


async def decide_input(host: Any, incident_id: str, decision: str, input_digest: str, _ctx: dict, deps: GuardActionDeps):
    if (not isinstance(_ctx, dict) or not host._waiting_view_id
            or _ctx.get("view_id") != host._waiting_view_id):
        return deps.err(deps.sdk_error("键鼠授权必须来自当前任务卡视图"))
    if decision not in {"allow", "deny"}:
        return deps.err(deps.sdk_error("未知的键鼠授权决定"))
    if getattr(host, "_input_guard", None) is None:
        return deps.err(deps.sdk_error("输入防护尚未启动"))
    if decision == "allow":
        result = host._input_guard.authorize_once(
            incident_id, expected_digest=input_digest)
    else:
        result = host._input_guard.deny(incident_id)
    if result in {"unknown", "expired", "audit-failed"} or (
            decision == "allow" and result != "resolved"):
        return deps.err(deps.sdk_error("这次键鼠请求未获允许：已失效、摘要不匹配、超时或审计不可用"))
    await host._sync_waiting_view(deps.time.time(), lanlan=deps.lanlan_of(_ctx))
    return deps.ok({"message": "已允许这一次" if decision == "allow" else "已拒绝并停止本轮"})


async def revoke_input(host: Any, incident_id: str, _ctx: dict, deps: GuardActionDeps):
    if (not isinstance(_ctx, dict) or not host._waiting_view_id
            or _ctx.get("view_id") != host._waiting_view_id):
        return deps.err(deps.sdk_error("键鼠收权必须来自当前任务卡视图"))
    if getattr(host, "_input_guard", None) is None:
        return deps.err(deps.sdk_error("输入防护尚未启动"))
    result = host._input_guard.revoke(incident_id, reason="用户从任务卡撤销授权")
    if result == "unknown":
        return deps.err(deps.sdk_error("这次键鼠请求已结束"))
    await host._sync_waiting_view(deps.time.time(), lanlan=deps.lanlan_of(_ctx))
    return deps.ok({"message": "已撤销后续授权；停止状态以可信层确认为准"})


async def ack_input(host: Any, incident_id: str, _ctx: dict, deps: GuardActionDeps):
    if (not isinstance(_ctx, dict) or not host._waiting_view_id
            or _ctx.get("view_id") != host._waiting_view_id):
        return deps.err(deps.sdk_error("收起警示必须来自当前任务卡视图"))
    if getattr(host, "_input_guard", None) is None:
        return deps.err(deps.sdk_error("输入防护尚未启动"))
    result = host._input_guard.acknowledge(incident_id)
    if result != "acknowledged":
        return deps.err(deps.sdk_error("这条警示当前不能收起"))
    await host._sync_waiting_view(deps.time.time(), lanlan=deps.lanlan_of(_ctx))
    return deps.ok({"message": "已收起警示；记录保留，停止状态仍未确认"})


async def ack_security_alert(host: Any, alert_id: str, version: int, _ctx: dict, deps: GuardActionDeps):
    if (not isinstance(_ctx, dict) or not host._waiting_view_id
            or _ctx.get("view_id") != host._waiting_view_id):
        return deps.err(deps.sdk_error("安全告警确认必须来自当前任务卡视图"))
    if not isinstance(alert_id, str) or not alert_id or len(alert_id) > 80:
        return deps.err(deps.sdk_error("安全告警标识无效"))
    if isinstance(version, bool) or not isinstance(version, int):
        return deps.err(deps.sdk_error("安全告警版本无效"))
    if getattr(host, "_security_alerts", None) is None:
        return deps.err(deps.sdk_error("安全告警服务尚未启动"))
    result = host._security_alerts.acknowledge(
        alert_id, expected_version=version)
    if result != "acknowledged":
        return deps.err(deps.sdk_error("这条安全告警已失效、版本已变化或审计不可用"))
    await host._sync_waiting_view(deps.time.time(), lanlan=deps.lanlan_of(_ctx))
    return deps.ok({"message": "已确认知晓；告警不代表操作已停止或已修复"})
