"""Broadcast review settings validation and persistence.

The plugin entry point resolves model configuration and reviewer factories per
call.  This module only validates and saves the flag; it never keeps a reviewer,
hot-swaps poll state, sends model requests, or resets review queues.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class BroadcastReviewSettingsDeps:
    """Entry-point globals resolved once per broadcast review save."""

    resolve_model_config: Callable[..., dict[str, str]]
    auto_reviewer: Callable[..., Any]
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


async def set_broadcast_review(host: Any, enabled: bool, deps: BroadcastReviewSettingsDeps):
    """写 ``[agent_deskmate.auto_review].enabled``（B11 的开关）。

    **复用 auto_review 那一节，不另起一节**：两个功能共用同一个模型端点、
    同一份 key。分成两节的后果是用户开了 B9 以为 B11 也跟着开
    （或反过来），而面板要多解释一遍"这两个开关的关系"。

    **没配 api_key 时不许开**：红线 3，零 key 只跑 L0。这时返回 Err
    让面板说明原因，而不是保存成功、下一次静默不生效。

    **这里不热改任何对象**：``_broadcast_reviewer`` 是每一轮
    ``_poll_once`` 现读配置造的，所以写进配置就生效，没有
    "配置写进去了、对象还是旧的"那种断层。
    """
    want = bool(enabled)
    if want:
        config = await host._plugin_config()
        connection = deps.resolve_model_config(config, purpose="review")
        reviewer = deps.auto_reviewer(enabled=True, **connection)
        gap = reviewer.missing()
        if gap:
            return deps.err(deps.sdk_error(
                f"审查配置不完整：{gap}。先在「AI 解释（可选）」里补完整连接，再来开这个。"))
    try:
        await host.config.set("agent_deskmate.auto_review.enabled",
                              want, timeout=5.0)
    except Exception as exc:
        host.logger.error("写审查开关失败：{}", type(exc).__name__)
        return deps.err(deps.sdk_error("保存失败：{}".format(type(exc).__name__)))

    host.logger.info("播报审查已{}：{}", "开启" if want else "关闭",
                     "【警告】与【提示】先送审" if want else "全部照旧播")
    return deps.ok({
        "enabled": want,
        "message": ("已保存。下一次播报生效；"
                    + ("【警告】与【提示】会先送模型审一句，"
                       "它说不值一提的就不再播。【严重】永远不送审。"
                       if want else "所有档位照旧播，不花 key。")),
    })
