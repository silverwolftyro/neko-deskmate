"""Explanation card submission and unavailable-state fallback.

The plugin entry point resolves rendering helpers per call.  This module only
builds HTML and submits/updates cards; it never changes explanation content,
approval state, or target character binding.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class ExplanationCardDeps:
    """Entry-point globals resolved once per explanation card operation."""

    build_explain_html: Callable[[dict[str, str]], str]
    card_css: str
    build_result_html: Callable[[str], str]


async def show_explain_card(host: Any, pending: Any, explanation: dict[str, str], deps: ExplanationCardDeps) -> None:
    """把说明卡发出去。**发不出去只记日志，界面给人话，不给人啃的错误。**

    同一个请求重复点「这是什么」时更新同一张卡，而不是越点越多。
    更新失败（卡被宿主收起了）就新开一张——用户点这个按钮必须看得到东西。

    **刻意不传 ``target_lanlan``**：审批卡是网关线程建的，那边也没有
    lanlan 可传，两边都用宿主的 current_lanlan 才不会指向不同的人。
    """
    html = deps.build_explain_html(explanation)
    card_id = getattr(pending, "explain_card_id", None)
    try:
        if card_id:
            card = host.ctx.get_card(card_id)
            await card.update(html=html, summary=explanation["title"])
        else:
            card = await host.ctx.create_card(
                html=html, css=deps.card_css, summary=explanation["title"],
            )
            pending.explain_card_id = card.id
        return
    except Exception as exc:  # noqa: BLE001  见 docstring：绝不外泄内部报错
        # 日志里**连异常消息一起写**：``UI action ... is not exposed``
        # 这类信息只写类型名（RuntimeError）等于没写，排查时还是要去猜。
        host.logger.warning(
            "说明卡片{}失败（{}）：{}，尝试新开一张",
            "更新" if card_id else "创建", type(exc).__name__, exc,
        )
    if not card_id:
        # 第一次就失败：没有旧卡可更新，只能告诉用户"这个按钮暂时不可用"。
        await host._note_button_unavailable()
        return
    try:
        card = await host.ctx.create_card(
            html=html, css=deps.card_css, summary=explanation["title"],
        )
        pending.explain_card_id = card.id
    except Exception as exc:  # noqa: BLE001  宿主层面的事，我们只能记
        host.logger.warning("说明卡片创建失败（{}）：{}",
                            type(exc).__name__, exc)
        await host._note_button_unavailable()


async def note_button_unavailable(host: Any, deps: ExplanationCardDeps) -> None:
    """按钮点不动时，界面上只出现一句人话。

    宿主/内部异常（``UI action ... is not exposed by surface ...`` 这类）
    **不许直接显示给用户**：那是给我们排查用的，甩到界面上只会让人慌，
    而且什么都做不了。所以这里另发一张只有一句话的卡，真实原因进日志。
    """
    try:
        await host.ctx.create_card(
            html=deps.build_result_html("这个按钮暂时不可用，请稍后再试。"),
            css=deps.card_css, summary="同桌猫",
        )
    except Exception as exc:  # noqa: BLE001  连这句话都发不出去就只能记日志
        host.logger.warning("连「按钮不可用」提示都发不出去（{}）：{}",
                            type(exc).__name__, exc)
