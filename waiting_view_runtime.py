"""Hub waiting-view snapshot assembly and view synchronization.

The plugin entry point resolves rendering and configuration patch seams per call.
This module owns dismissal/open-state handling, signature retry semantics, and
create/update/close orchestration only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .waiting_view import IgnoredCard


@dataclass(frozen=True, slots=True)
class WaitingViewDeps:
    """Entry-point globals resolved once per waiting-view sync."""

    hub_card_retention: Callable[[dict[str, Any]], float]
    background_silence_seconds: Callable[[dict[str, Any]], float]
    session_cards: Callable[..., Any]
    hub_dismissal_hides: Callable[..., bool]
    ignored_card: Callable[..., Any]
    input_guard_row: Callable[..., Any]
    security_alert_row: Callable[..., Any]
    waiting_state: Callable[..., Any]
    max_sessions: int
    waiting_retry_seconds: float
    build_waiting_html: Callable[[Any], str]
    build_waiting_summary: Callable[[Any], str]
    title: str
    waiting_css: str
    build_waiting_actions: Callable[[Any], Any]
    card_submission_error: type[BaseException]
    hub_intent_mode: Callable[[dict[str, Any]], str] = lambda _config: "stage"
    hub_tool_name_mode: Callable[[dict[str, Any]], str] = lambda _config: "original"
    hub_detail_options: Callable[[dict[str, Any]], tuple[str, ...]] = lambda _config: ("natural", "stage")
    hub_recent_behavior: Callable[[dict[str, Any]], bool] = lambda _config: False
    hub_card_mode: Callable[[dict[str, Any]], str] = lambda _config: "minimal"


async def sync_waiting_view(host: Any, now: float, lanlan: str | None = None, *, deps: WaitingViewDeps) -> None:
    """「在等你」常驻面板。**有按钮**——它就是审批卡的一键放行面。

    （2026-11-28 改：原文写「只读，没有按钮」，而 ``create_view``
    一直传着 ``actions=build_waiting_actions(state)``。深审 B 条点出来的
    不一致——docstring 说没有的东西，代码发了十几年也不会有人发现。）

    挂在 ``approval_tick`` 里而不是另起一个 timer：这个面板的全部依据就是
    审批挂起状态，而那个状态只在审批这一侧变。另起一个 timer 只会多一份
    「什么时候该刷」的判断，而两份判断必然漂移。

    因为带按钮，它必须带上**风险信息**：严重度徽标、命令字数与截断说明，
    并且 ``risk >= warn`` 时只留「只这一次 / 拒绝」（见
    ``waiting_view._ONE_CLICK_ALLOW_RISKS``）。一个看不见全局的界面
    不该提供"以后别再问"。

    三级动作：

    - **N 归零** → ``close()``。常驻面板最怕变成又一块永远亮着的装饰。
    - **计数变了** → **重新 create**。宿主语义是「关掉之后 update 不会
      重新打开」，而用户完全可能嫌烦关掉它；计数变化是真事件，
      值得让它再亮一次（不抢焦点，只亮圆点——0.6.24 真机实测过）。
    - **只有分钟数变了** → ``update()``。年龄每秒在变，跟着刷就是每秒一次
      投递；``signature()`` 已经把没变的挡掉了。

    **不需要 key**：``create_view`` 底层是 ``push_message`` 的 blind 分支，
    不走模型。所以零 key 用户也看得见这一栏——它不是"解释类功能"。
    """
    if host._approval is None:
        return
    security_forced = bool(
        (getattr(host, "_security_alerts", None) is not None
         and host._security_alerts.snapshot(open_only=True))
        or (getattr(host, "_input_guard", None) is not None
            and host._input_guard.snapshot(unresolved_only=True))
    )
    if not host._waiting_view_on and not security_forced:
        if host._waiting_view_id is not None:
            try:
                await host.ctx.get_view(
                    host._waiting_view_id,
                    target_lanlan=host._waiting_lanlan).close()
            except Exception as exc:  # noqa: BLE001 关闭失败下轮再试
                host.logger.warning("关闭「在等你」面板失败（{}）：{}",
                                    type(exc).__name__, exc)
                return
            host._waiting_view_id = None
            host._waiting_lanlan = None
            host._waiting_signature = None
            host.logger.info("「在等你」面板已关闭（设置中已撤下）")
        return
    # 会话状态来自 tracker（谁在跑、灯是什么、这一轮用了什么），
    # 待决审批来自 gateway（谁在等）。两侧各管一半，拼起来才是那张卡。
    tracker_sessions = []
    if host._tracker is not None:
        tracker_sessions = list(host._tracker.sessions())
    approvals = host._approval.snapshot()
    retention = deps.hub_card_retention(getattr(host, "_last_config", {}) or {})
    dismissals = getattr(host, "_hub_dismissals", {})
    for key, dismissal in list(dismissals.items()):
        if dismissal.mode == "snooze" and dismissal.until <= now:
            dismissals.pop(key, None)
    # 先取全量候选，再过滤 / 计数 / 截断：被隐藏的卡片也要计入恢复入口，
    # 不能因为前 5 张之外还有隐藏卡就让“撤销并恢复”消失。
    all_cards = deps.session_cards(
        approvals=approvals, sessions=tracker_sessions, now=now,
        max_sessions=None, stopped_retention=retention,
        background_silence_seconds=deps.background_silence_seconds(
            getattr(host, "_last_config", {}) or {}),
        intent_mode=deps.hub_intent_mode(getattr(host, "_last_config", {}) or {}),
        tool_name_mode=deps.hub_tool_name_mode(getattr(host, "_last_config", {}) or {}),
        detail_options=deps.hub_detail_options(getattr(host, "_last_config", {}) or {}),
        show_recent_behavior=deps.hub_recent_behavior(getattr(host, "_last_config", {}) or {}),
        card_mode=deps.hub_card_mode(getattr(host, "_last_config", {}) or {}))
    cards_by_key = {(card.agent, card.session): card for card in all_cards}
    card_open = getattr(host, "_hub_card_open", None)
    if card_open is None:
        card_open = host._hub_card_open = {}
    for key in list(card_open):
        if key not in cards_by_key:
            card_open.pop(key, None)
    while len(card_open) > 256:
        card_open.pop(next(iter(card_open)))
    sub_open = getattr(host, "_hub_subs_open", None)
    if sub_open is None:
        sub_open = host._hub_subs_open = {}
    for key in list(sub_open):
        card = cards_by_key.get(key)
        if card is None or card.card_mode != "tree" or not card.subagents:
            sub_open.pop(key, None)
    while len(sub_open) > 256:
        sub_open.pop(next(iter(sub_open)))
    for key, dismissal in list(dismissals.items()):
        card = cards_by_key.get(key)
        if (dismissal.mode == "close" and card is not None
                and not deps.hub_dismissal_hides(card, dismissal, now)):
            # 已观察到新活动 / 审批 / 错误：关闭令完成，不再 hysteresis 回吸。
            dismissals.pop(key, None)
    visible = tuple(
        card for card in all_cards
        if (card.agent, card.session) not in dismissals
        or not deps.hub_dismissal_hides(
            card, dismissals[(card.agent, card.session)], now)
    )
    hidden_count = len(all_cards) - len(visible)
    ignored: list[IgnoredCard] = []
    for card in all_cards:
        key = (card.agent, card.session)
        dismissal = dismissals.get(key)
        if (dismissal is not None and dismissal.mode == "snooze"
                and now < dismissal.until and card.manageable
                and card.status in {"running", "waiting"}):
            ignored.append(deps.ignored_card(card, dismissal.until, now))
    input_guard_rows = tuple(
        deps.input_guard_row(
            incident_id=str(row.get("incident_id") or ""),
            agent=str(row.get("agent") or "claude-code"),
            session=str(row.get("session_id") or ""),
            state=str(row.get("state") or "unconfirmed"),
            summary=str(row.get("summary") or "检测到键鼠接管操作"),
            action=str(row.get("action") or "键盘 / 鼠标控制"),
            target=str(row.get("target") or ""),
            created_at=float(row.get("created_at") or 0),
            updated_at=float(row.get("updated_at") or 0),
            expires_at=float(row.get("expires_at") or 0),
            input_digest=str(row.get("input_digest") or ""),
            cancel_result=str(row.get("cancel_result") or ""),
        )
        for row in (
            host._input_guard.snapshot(unresolved_only=True)
            if getattr(host, "_input_guard", None) is not None else []
        )
    )
    security_alert_rows = tuple(
        deps.security_alert_row(
            alert_id=str(row.get("alert_id") or ""),
            agent=str(row.get("agent") or "claude-code"),
            reason_code=str(row.get("reason_code") or ""),
            rule=str(row.get("rule") or ""),
            risk_tier=str(row.get("risk_tier") or ""),
            count=max(1, int(row.get("count") or 1)),
            created_at=float(row.get("created_at") or 0),
            updated_at=float(row.get("updated_at") or 0),
            version=int(row.get("version") or 1),
        )
        for row in (
            host._security_alerts.snapshot(open_only=True)
            if getattr(host, "_security_alerts", None) is not None else []
        )
    )
    state = deps.waiting_state(
        cards=visible[:deps.max_sessions],
        notices=tuple(host._recent_notice_lines()),
        hidden_count=hidden_count,
        ignored=tuple(ignored),
        input_guard=input_guard_rows,
        security_alerts=security_alert_rows,
        open_cards=tuple(
            (agent, session, opened)
            for (agent, session), opened in sorted(card_open.items())
            if (agent, session) in cards_by_key
        ),
        open_subs=tuple(
            (agent, session, opened)
            for (agent, session), opened in sorted(sub_open.items())
            if (agent, session) in cards_by_key
        ),
        refreshed_at=float(getattr(host, "_waiting_refreshed_at", 0.0) or 0.0),
    )
    signature = state.signature()
    if signature == host._waiting_signature:
        return
    # 上次提交失败过：**限流重试**（2026-11-28 H 条）。
    # 签名改成"成功后才记"（见下面 except），于是一次失败之后下一 tick
    # 就会重试——这是对的，但 approval_tick 是 1 秒一轮，不限流的话
    # 一次持续失败就是每秒一发提交 + 每秒一条 warning。
    # 而日志本该是「少播一条的唯一痕迹」，被它自己填满就成了噪音。
    if host._waiting_failed_at and \
            now - host._waiting_failed_at < deps.waiting_retry_seconds:
        return
    previous = host._waiting_signature

    try:
        # **收起条件改成「一张卡都没有」**（2026-11-29，原来是 ``count == 0``
        # 即"没有待决审批"）。
        #
        # 原来的判据让这个面板退化成了待办清单：会话还在跑，只是恰好没有
        # 待决审批，整个视图就关了——用户回来看不到"它还在跑"，只看到
        # 一个空的面孔。而「替你看着 Agent」要回答的正是"现在什么在跑"。
        #
        # 新判据下，**会话活着就不收**：``deps.session_cards`` 会把在跑的会话
        # 排进来；已停下来（done）保留到用户手动关闭，从没跑过的空闲
        # 会话才靠 ``IDLE_AFTER_SECONDS``（300s）收起。
        #
        # **虚报才是滥用，真活着不是**：这里没有任何"把完成的报成运行中"
        # 的成分，收起的依据始终是"确实没有会话、也没有审批了"。
        if (not state.cards and not state.hidden_count
                and not state.input_guard and not state.security_alerts):
            if host._waiting_view_id is not None:
                await host.ctx.get_view(
                    host._waiting_view_id,
                    target_lanlan=host._waiting_lanlan).close()
                host.logger.info("「在等你」面板已收起（没有在跑的会话，也没有待决定的审批了）")
                host._waiting_view_id = None
                host._waiting_lanlan = None
            # 收起也是成功的一次投递：签名照记，失败计时清掉。
            # 不记的话下一 tick 又从头跑一遍。
            host._waiting_signature = signature
            host._waiting_failed_at = 0.0
            return

        html_text = deps.build_waiting_html(state)
        summary = deps.build_waiting_summary(state)
        # 计数变了才重建：见 docstring 第三条。
        if previous is None or previous[0] != state.count \
                or host._waiting_view_id is None:
            # **记住这张视图绑在哪个角色上**（2026-11-28 I 条）。
            # ``create_view`` 的 SDK 原话是"bound to its original
            # character"——它按创建那一刻的 current_lanlan 绑定。
            # 而 ``get_view`` 不传 target_lanlan 时用的是**当下**的
            # current_lanlan。用户中途换了角色，更新就落到另一个人身上，
            # 而 ``_waiting_view_id`` 还指着旧 id——面板看着不动，
            # 或者更糟：动到了别人那儿。
            host._waiting_lanlan = lanlan
            view = await host.ctx.create_view(
                title=deps.title, html=html_text, css=deps.waiting_css,
                summary=summary,
                actions=deps.build_waiting_actions(state),
                target_lanlan=lanlan,
            )
            host._waiting_view_id = view.id
            host.logger.info("「在等你」面板已弹出 {}（{} 条）",
                             view.id, state.count)
        else:
            await host.ctx.get_view(
                host._waiting_view_id,
                target_lanlan=host._waiting_lanlan).update(
                html=html_text, summary=summary,
                actions=deps.build_waiting_actions(state))
        # **成功之后才记签名**（2026-11-28 H 条）。老实现在 try 之前
        # 就记了，于是一次提交失败之后，只要别的东西不变就再也不重试——
        # 有待决审批却没有 HUD，而用户完全看不出是哪一环没成功。
        host._waiting_signature = signature
        host._waiting_failed_at = 0.0
        host._waiting_refreshed_at = now
    except deps.card_submission_error as exc:
        # 面板发不出去≠审批不存在：卡片照旧弹、照旧能点。
        # 这一栏是附赠，不能因为它发不出去就搅了主线。
        # 签名**不记**、只记失败时刻——上面那道限流靠它。
        host.logger.warning("「在等你」面板提交失败（{}）：{}",
                            type(exc).__name__, exc)
        host._waiting_view_id = None
        host._waiting_failed_at = now
