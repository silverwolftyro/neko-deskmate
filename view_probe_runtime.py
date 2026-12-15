"""AgentHUD view probe entry runtimes.

The plugin entry point keeps UI/plugin decorators and resolves rendering helpers
per call.  These functions only gate, create, update, or close probe views; they
never touch approval, tracker, notification, or real request state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class ViewProbeDeps:
    """Entry-point globals resolved once per view probe operation."""

    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]
    new_probe_id: Callable[[], str]
    build_view_html: Callable[[str], str]
    view_css: str
    build_view_actions: Callable[[str], Any]
    build_probe_result_html: Callable[..., str]
    build_closed_html: Callable[[str], str]
    card_submission_error: type[BaseException]


async def create_probe(host: Any, deps: ViewProbeDeps):
    """弹探针视图。**每调一次换一个新 view_id**（宿主语义：替换旧实例）。

    **开发开关关着时直接拒绝**：它抢的是每插件每角色唯一的活动视图位，
    误触一次就把「在等你」面板顶掉了。见 ``_probe_enabled``。
    """
    if not host._probe_enabled():
        return deps.err(deps.sdk_error(
            "视图探针没开。它是开发期验证 ctx.create_view 用的，"
            "开着会占掉 AgentHUD 里唯一的活动视图位（把「在等你」面板"
            "顶掉）。要验就把 [agent_deskmate.debug].view_probe 设成 "
            "true，**验完记得关回去**。"))
    probe_id = deps.new_probe_id()
    try:
        view = await host.ctx.create_view(
            title="同桌猫 · 视图探针",
            html=deps.build_view_html(probe_id),
            css=deps.view_css,
            actions=deps.build_view_actions(probe_id),
            summary=f"AgentHUD 视图探针 {probe_id}",
        )
    except deps.card_submission_error as exc:
        # 提交失败≠没执行：宿主本地队列拒了它。探针要把这个分清楚，
        # 不然"没弹出来"会被误读成"create_view 不好使"。
        host.logger.warning("视图探针提交失败（{}）：{}",
                            type(exc).__name__, exc)
        return deps.err(deps.sdk_error(f"视图没提交成功：{exc}"))
    host.logger.info("视图探针已弹出 {}（探针 {}）", view.id, probe_id)
    return deps.ok({"message": f"探针视图已弹出（编号 {probe_id}）",
               "view_id": view.id})


async def decide_probe(host: Any, probe_id: str, decision: str, _ctx: dict, deps: ViewProbeDeps):
    """按钮回调。**这条就是用户要验的第三条**：args 到不到得了、能不能改卡。

    ``_ctx`` 由宿主给，视图回调里带 ``view_id`` 与 ``lanlan_name``。
    ``get_view()`` 只恢复发送句柄、不读内容——所以改卡片靠的是
    ``update()``，而句柄必须从回调里拿（插件自己不记 view_id：
    视图不持久化，记了下次运行也对不上）。
    """
    if not host._probe_enabled():
        # 探针关着的时候，屏幕上不该有它的按钮；真有（宿主缓存了旧视图）
        # 也让它落空，不要把「在等你」那张顶掉。
        return deps.err(deps.sdk_error("视图探针没开（见 view_probe 的说明）"))
    view_id = _ctx.get("view_id") if isinstance(_ctx, dict) else None
    if not view_id:
        # 宿主没给 view_id：这是契约被破坏，不是"视图关了"。
        # 明确报出来，别让按钮显示一个莫名的成功。
        host.logger.warning("视图回调没拿到 view_id（_ctx={}）",
                            sorted(_ctx) if isinstance(_ctx, dict) else _ctx)
        return deps.err(deps.sdk_error("宿主没给 view_id，改不了这张卡"))
    lanlan = _ctx.get("lanlan_name") if isinstance(_ctx, dict) else None
    try:
        view = host.ctx.get_view(view_id, target_lanlan=lanlan)
        await view.update(
            html=deps.build_probe_result_html(probe_id=probe_id, decision=decision,
                                   view_id=view_id,
                                   lanlan_name=lanlan or ""),
            summary=f"探针 {probe_id}：{decision}",
            # actions={} 清空按钮——和审批卡"已决定"同一个形状：
            # 决定完了还留着一排可点的按钮，用户会以为还能改。
            actions={},
        )
    except deps.card_submission_error as exc:
        host.logger.warning("视图探针更新失败（{}）：{}",
                            type(exc).__name__, exc)
        return deps.err(deps.sdk_error(f"参数收到了，但卡片没改成：{exc}"))
    host.logger.info("视图探针回调 {}：decision={} probe={}",
                     view_id, decision, probe_id)
    return deps.ok({"message": f"已{decision}，卡片已更新"})


async def close_probe(host: Any, probe_id: str, _ctx: dict, deps: ViewProbeDeps):
    """``close()`` 结束的是**这次显示实例**，不是插件业务。

    宿主语义：关掉之后 ``update()`` 照旧提交得动，但**不会重新打开**
    也不会抢焦点。这条探针顺手验这件事——先 close 再 update 一行字，
    用户看不到那行字就说明语义和我们理解的一致。
    """
    if not host._probe_enabled():
        return deps.err(deps.sdk_error("视图探针没开（见 view_probe 的说明）"))
    view_id = _ctx.get("view_id") if isinstance(_ctx, dict) else None
    if not view_id:
        return deps.err(deps.sdk_error("宿主没给 view_id，关不掉这张卡"))
    lanlan = _ctx.get("lanlan_name") if isinstance(_ctx, dict) else None
    try:
        view = host.ctx.get_view(view_id, target_lanlan=lanlan)
        await view.close()
        # close 之后照样发一次 update：**看不到才对**。
        # 看得到就说明宿主会因 update 重新打开，那我们对语义的理解是错的。
        await view.update(html=deps.build_closed_html(probe_id),
                          summary=f"探针 {probe_id}：已关掉")
    except deps.card_submission_error as exc:
        host.logger.warning("视图探针关闭失败（{}）：{}",
                            type(exc).__name__, exc)
        return deps.err(deps.sdk_error(f"没关成：{exc}"))
    host.logger.info("视图探针已关闭 {}（探针 {}）", view_id, probe_id)
    return deps.ok({"message": "已关掉"})
