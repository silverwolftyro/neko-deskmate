"""Approval authorization entry runtime.

The plugin entry point keeps UI/plugin decorators and resolves scope, rendering,
and result helpers per call.  This function only parses scopes, shows the
confirmation card, validates card credentials, invokes Gateway authorization, and
updates the result card; it does not implement authorization storage or auditing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class ApprovalAuthorizeDeps:
    """Entry-point globals resolved once per approval authorization."""

    auth_scopes: tuple[str, ...]
    auth_scope_final_reply_cloud: str
    authorization_headline: str
    card_css: str
    build_authorize_html: Callable[..., str]
    build_authorize_actions: Callable[..., Any]
    build_result_html: Callable[[str], str]
    card_submission_error: type[BaseException]
    asyncio: Any
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


async def authorize(host: Any, scopes: str, confirm: bool, _ctx: dict | None, deps: ApprovalAuthorizeDeps):
    """授权确认。``confirm=False`` 只弹卡片，``confirm=True`` 才签字。

    这是整个插件里**唯一**能打开 L1/L2 的路径。设计上它只能由用户在
    授权卡上点按钮触发（``data-neko-action`` → 本入口 →
    ``grant_authorization``），卡片的两个按钮都用
    ``build_authorize_actions`` 显式带上 ``scopes``。

    ⚠️ **2026-11-29：原来这里有两处与设计不符，都已修 / 已写明。**

    1. **空 ``scopes`` 原来等于"授全部三档"**（``wanted = AUTH_SCOPES``），
       而同一个函数几行之上就写着"不许默认放成全部，那是静默扩权"——
       那条只挡住了"传了但不合法"，没挡住"什么都没传"。
       现在空 ``scopes`` 一律报错：**要授权就得说清授什么**。
       卡片路不受影响，它的按钮总是带显式 ``scopes``。
    2. ``confirm=True`` 时**必须校验这次调用来自卡片**。``_ctx['card_id']``
       是 SDK 规定的"从卡片进来"的凭据；缺少它时直接拒绝签字，不能只
       打警告后继续授权。Hub 视图 ID 与聊天卡 ID 可以不同，因此只校验
       凭据存在，不做字符串相等比较。
    """
    if host._approval is None:
        return deps.err(deps.sdk_error("审批服务未运行"))
    requested = [s for s in (scopes or "").replace(" ", ",").split(",") if s]
    if not requested:
        # 什么都不授就等于全都授——那正是几行之上禁止的那件事。
        # 卡片路总是带显式 scopes（build_authorize_actions），
        # 会走到这里的只有"没说要授什么就点了确认"的调用方。
        return deps.err(deps.sdk_error(
            f"要授权就得说清授什么（可用：{'、'.join(deps.auth_scopes)}）。"
            "不传范围不等于「全都授」。"))
    wanted = tuple(s for s in requested if s in deps.auth_scopes)
    if not wanted:
        # 传了却不合法：报错，**不许默认放成全部**——那会把没要求授权的
        # 范围一起授出去，是静默扩权。
        return deps.err(deps.sdk_error(
            f"没有可授权的范围（可用：{'、'.join(deps.auth_scopes)}）"))

    if not confirm:
        html = deps.build_authorize_html(scopes=wanted)
        summary = f"授权确认：{'、'.join(wanted)}"
        try:
            card = await host.ctx.create_card(
                html=html, css=deps.card_css, actions=deps.build_authorize_actions(wanted),
                summary=summary[:80],
            )
            host.logger.info("授权确认卡片已弹出 {}", card.id)
        except deps.card_submission_error as exc:
            # 卡片发不出去也要让用户看到文案本身——返回体里带全文。
            host.logger.warning("授权卡片提交失败（{}），仅在返回体里给出文案", exc)
        snapshot = host._approval.authorization_snapshot()
        return deps.ok({
            "granted": False,
            "message": ("请在卡片上点「确认授权」；未确认前，"
                        "模型建议与自动放行都不会生效。"),
            "text": snapshot["text"],
            "headline": snapshot["headline"],
            "scopes": list(wanted),
        })

    # 签字前的最后一道墙：必须来自卡片。``_ctx['card_id']`` 由宿主
    # 可信注入；只校验存在，不与 pending.card_id 比较（Hub 视图 ID 不同）。
    if not isinstance(_ctx, dict) or not str(_ctx.get("card_id") or "").strip():
        return deps.err(deps.sdk_error("授权签字必须来自卡片（缺少 card_id），已拒绝执行"))

    try:
        record = await deps.asyncio.to_thread(
            host._approval.grant_authorization, wanted,
            preserve_existing=deps.auth_scope_final_reply_cloud in wanted)
    except ValueError as exc:
        return deps.err(deps.sdk_error(str(exc)))
    note = (f"已确认授权：{'、'.join(record.scopes)}（版本 v{record.version}）。"
            f"{deps.authorization_headline}")
    if _ctx and _ctx.get("card_id"):
        try:
            card = host.ctx.get_card(_ctx["card_id"],
                                     target_lanlan=_ctx.get("lanlan_name"))
            await card.update(html=deps.build_result_html(note), summary=note[:60],
                              actions={})
        except (deps.card_submission_error, KeyError) as exc:
            host.logger.warning("授权结果卡片更新失败（{}）", exc)
    return deps.ok({
        "granted": True,
        "message": note,
        "scopes": list(record.scopes),
        "version": record.version,
    })
