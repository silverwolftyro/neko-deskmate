"""Hub card action runtimes.

The plugin entry point keeps UI/plugin decorators and resolves state, rendering,
and time helpers per call.  These functions only change Hub display state or
confirm background clearance; they never terminate sessions, suppress notices,
or resolve approvals.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class HubActionDeps:
    """Entry-point globals resolved once per Hub action."""

    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]
    session_cards: Callable[..., Any]
    hub_card_retention: Callable[[dict[str, Any]], float]
    background_silence_seconds: Callable[[dict[str, Any]], float]
    hub_dismissal: Callable[..., Any]
    hub_snooze_seconds: float
    time: Any
    lanlan_of: Callable[[Any], str | None]
    hub_intent_mode: Callable[[dict[str, Any]], str] = lambda _config: "stage"
    hub_tool_name_mode: Callable[[dict[str, Any]], str] = lambda _config: "original"
    hub_detail_options: Callable[[dict[str, Any]], tuple[str, ...]] = lambda _config: ("natural", "stage")
    hub_recent_behavior: Callable[[dict[str, Any]], bool] = lambda _config: False
    hub_card_mode: Callable[[dict[str, Any]], str] = lambda _config: "minimal"
    refresh_observations: Callable[[], Any] | None = None


async def toggle_card(host: Any, agent: str, session: str, expanded: bool, _ctx: dict, deps: HubActionDeps):
    if not isinstance(expanded, bool):
        return deps.err(deps.sdk_error("任务卡展开状态无效"))
    if (not isinstance(agent, str) or not isinstance(session, str)
            or not agent or not session or len(agent) > 256 or len(session) > 256):
        return deps.err(deps.sdk_error("任务卡会话标识无效"))
    card_open = getattr(host, "_hub_card_open", None)
    if card_open is None:
        card_open = host._hub_card_open = {}
    key = (agent, session)
    previous = card_open.get(key)
    if len(card_open) >= 256 and key not in card_open:
        card_open.pop(next(iter(card_open)))
    card_open[key] = not expanded
    if deps.refresh_observations is not None:
        await deps.refresh_observations()
    host.logger.info(
        "Hub 卡片切换：agent={} session={} 请求 expanded={} 原状态={} 新状态={}",
        agent, session, expanded, previous, card_open[key])
    await host._sync_waiting_view(deps.time.time(), lanlan=deps.lanlan_of(_ctx))
    return deps.ok({"message": "已展开任务卡" if not expanded else "已收起任务卡"})


async def toggle_subagents(host: Any, agent: str, session: str, expanded: bool,
                           _ctx: dict, deps: HubActionDeps):
    """Toggle only the Hub subtree; never changes parent stage or completion."""
    if not isinstance(expanded, bool):
        return deps.err(deps.sdk_error("子代理展开状态无效"))
    if (not isinstance(agent, str) or not isinstance(session, str)
            or not agent or not session or len(agent) > 256 or len(session) > 256):
        return deps.err(deps.sdk_error("任务卡会话标识无效"))
    config = getattr(host, "_last_config", {}) or {}
    if deps.hub_card_mode(config) != "tree":
        return deps.err(deps.sdk_error("当前任务卡处于极简模式"))
    cards = deps.session_cards(
        approvals=host._approval.snapshot() if host._approval else [],
        sessions=list(host._tracker.sessions()) if host._tracker else [],
        now=deps.time.time(), max_sessions=None,
        stopped_retention=deps.hub_card_retention(config),
        background_silence_seconds=deps.background_silence_seconds(config),
        intent_mode=deps.hub_intent_mode(config),
        tool_name_mode=deps.hub_tool_name_mode(config),
        detail_options=deps.hub_detail_options(config),
        show_recent_behavior=deps.hub_recent_behavior(config),
        card_mode="tree")
    card = next((item for item in cards
                 if item.agent == agent and item.session == session), None)
    if card is None or not card.subagents:
        return deps.ok({"message": "当前没有可展开的子代理"})
    state = getattr(host, "_hub_subs_open", None)
    if state is None:
        state = host._hub_subs_open = {}
    key = (agent, session)
    if len(state) >= 256 and key not in state:
        state.pop(next(iter(state)))
    state[key] = not expanded
    if deps.refresh_observations is not None:
        await deps.refresh_observations()
    await host._sync_waiting_view(deps.time.time(), lanlan=deps.lanlan_of(_ctx))
    return deps.ok({"message": "已展开子代理" if not expanded else "已收起子代理"})


async def dismiss_card(host: Any, agent: str, session: str, mode: str, _ctx: dict, deps: HubActionDeps):
    """关闭当前卡片，或限时忽视；必须来自当前 Hub 视图。"""
    if not isinstance(mode, str) or mode not in {"close", "snooze"}:
        return deps.err(deps.sdk_error("未知的任务卡操作"))
    if (not isinstance(_ctx, dict) or not host._waiting_view_id
            or _ctx.get("view_id") != host._waiting_view_id):
        return deps.err(deps.sdk_error("任务卡操作必须来自当前 Hub 视图"))
    if (not isinstance(agent, str) or not isinstance(session, str)
            or not agent or not session or len(agent) > 256 or len(session) > 256):
        return deps.err(deps.sdk_error("任务卡会话标识无效"))
    tracker_sessions = list(host._tracker.sessions()) if host._tracker else []
    cards = deps.session_cards(
        approvals=host._approval.snapshot() if host._approval else [],
        sessions=tracker_sessions, now=deps.time.time(), max_sessions=None,
        stopped_retention=deps.hub_card_retention(
            getattr(host, "_last_config", {}) or {}),
        background_silence_seconds=deps.background_silence_seconds(
            getattr(host, "_last_config", {}) or {}),
        intent_mode=deps.hub_intent_mode(getattr(host, "_last_config", {}) or {}),
        tool_name_mode=deps.hub_tool_name_mode(getattr(host, "_last_config", {}) or {}),
        detail_options=deps.hub_detail_options(getattr(host, "_last_config", {}) or {}),
        show_recent_behavior=deps.hub_recent_behavior(getattr(host, "_last_config", {}) or {}),
        card_mode=deps.hub_card_mode(getattr(host, "_last_config", {}) or {}))
    card = next((item for item in cards
                 if item.agent == agent and item.session == session), None)
    if card is None:
        return deps.ok({"message": "这张卡片已经不在 Hub 中"})
    if not card.manageable:
        return deps.err(deps.sdk_error("待决审批与错误卡必须保持可见，不能隐藏"))
    dismissals = getattr(host, "_hub_dismissals", None)
    if dismissals is None:
        dismissals = host._hub_dismissals = {}
    # 有界保存展示状态；关闭卡在新活动出现时恢复，忽视卡到期恢复。
    if len(dismissals) >= 256 and (agent, session) not in dismissals:
        dismissals.pop(next(iter(dismissals)))
    dismissals[(agent, session)] = deps.hub_dismissal(
        mode=mode, activity=card.activity_signature(),
        until=deps.time.time() + deps.hub_snooze_seconds if mode == "snooze" else 0.0)
    host.logger.info("Hub 卡片已{}（agent={}，session={}）",
                     "关闭" if mode == "close" else "忽视 15 分钟", agent, session)
    await host._sync_waiting_view(deps.time.time(), lanlan=deps.lanlan_of(_ctx))
    return deps.ok({"message": "已隐藏卡片；可点“撤销并恢复”恢复"})


async def confirm_background_end(host: Any, agent: str, session: str, _ctx: dict, deps: HubActionDeps):
    """用户确认静默超时的后台状态；只解除完成闸门，不终止会话。"""
    if (not isinstance(_ctx, dict) or not host._waiting_view_id
            or _ctx.get("view_id") != host._waiting_view_id):
        return deps.err(deps.sdk_error("任务卡操作必须来自当前 Hub 视图"))
    if (not isinstance(agent, str) or not isinstance(session, str)
            or not agent or not session or len(agent) > 256 or len(session) > 256):
        return deps.err(deps.sdk_error("任务卡会话标识无效"))
    if host._tracker is None:
        return deps.err(deps.sdk_error("进度状态机还没启动"))
    config = getattr(host, "_last_config", {}) or {}
    now = deps.time.time()
    cards = deps.session_cards(
        approvals=host._approval.snapshot() if host._approval else [],
        sessions=list(host._tracker.sessions()), now=now, max_sessions=None,
        stopped_retention=deps.hub_card_retention(config),
        background_silence_seconds=deps.background_silence_seconds(config),
        intent_mode=deps.hub_intent_mode(config),
        tool_name_mode=deps.hub_tool_name_mode(config),
        detail_options=deps.hub_detail_options(config),
        show_recent_behavior=deps.hub_recent_behavior(config),
        card_mode=deps.hub_card_mode(config))
    card = next((item for item in cards
                 if item.agent == agent and item.session == session), None)
    if card is None or not card.manageable or not card.background_stale:
        return deps.err(deps.sdk_error("这张卡片没有超时的后台状态可确认"))
    if not host._tracker.confirm_background_clear(
            agent, session, now, deps.background_silence_seconds(config)):
        return deps.err(deps.sdk_error("后台状态已更新，请以当前卡片为准"))
    host.logger.info("用户确认后台状态已结束（agent={}，session={}）",
                     agent, session)
    await host._sync_waiting_view(now, lanlan=deps.lanlan_of(_ctx))
    return deps.ok({"message": "已确认后台结束；若有未完成的回合，将按正常完成确认规则收尾"})


async def restore_card(host: Any, agent: str, session: str, _ctx: dict, deps: HubActionDeps):
    # 恢复只改本地隐藏状态，不终止会话、不抑制通知。Hub 刷新或插件重载后，
    # 旧卡片可能仍携带上一轮 view_id；不能用它否决用户的恢复意图。
    if (not isinstance(agent, str) or not isinstance(session, str)
            or not agent or not session or len(agent) > 256 or len(session) > 256):
        return deps.err(deps.sdk_error("任务卡会话标识无效"))
    dismissals = getattr(host, "_hub_dismissals", None)
    restored = bool(dismissals and dismissals.pop((agent, session), None))
    await host._sync_waiting_view(deps.time.time(), lanlan=deps.lanlan_of(_ctx))
    return deps.ok({"message": "已恢复这张卡片" if restored else "这张卡片已经恢复"})


async def restore_cards(host: Any, _ctx: dict, deps: HubActionDeps):
    # 与单张恢复相同：允许重载 / 刷新前的旧 Hub 卡片完成恢复。
    dismissals = getattr(host, "_hub_dismissals", None)
    restored = len(dismissals) if dismissals else 0
    if dismissals is not None:
        dismissals.clear()
    await host._sync_waiting_view(deps.time.time(), lanlan=deps.lanlan_of(_ctx))
    return deps.ok({"message": f"已恢复 {restored} 张隐藏卡片"})
