"""Broadcast speak settings validation and persistence.

The plugin entry point resolves result constructors and the model-key gate per
call.  This module only saves the flag and flips the live broadcaster; it never
rebuilds watchers, resets observation state, or sends notices.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class BroadcastSpeakSettingsDeps:
    """Entry-point globals resolved once per broadcast speak save."""

    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]
    has_model_key: Callable[[dict[str, Any]], bool]


async def set_speak(host: Any, speak: bool, deps: BroadcastSpeakSettingsDeps):
    """写 ``[agent_deskmate.approval].broadcast_speak``。

    为什么叫 ``broadcast_speak`` 而不叫 ``broadcast_voice``：
    **它不保证语音**。它只决定 ``ai_behavior`` 是 ``blind``（只出文字）
    还是 ``respond``（主模型接一轮、角色开口）。那一轮话会不会被念出来，
    取决于用户在 N.E.K.O 里有没有开角色语音——宿主侧的设置，插件管不着。
    配置名写成 voice 就是在骗人，只不过骗得深一层。

    **没配 api_key 时不许开**：``respond`` 要主模型接一轮，
    而红线 3 是零 key 只跑 L0。这时返回 Err 让面板说明原因，
    而不是假装保存成功、下次播报静默失效。
    """
    want = bool(speak)
    if want:
        config = await host._plugin_config()
        if not deps.has_model_key(config):
            return deps.err(deps.sdk_error(
                "没配 API key，不能让猫娘复述——那需要主模型接一轮。"
                "先在「AI 解释（可选）」里填 key，再来开这个。"))
    try:
        await host.config.set("agent_deskmate.approval.broadcast_speak",
                              want, timeout=5.0)
    except Exception as exc:
        host.logger.error("写播报方式失败：{}", type(exc).__name__)
        return deps.err(deps.sdk_error("保存失败：{}".format(type(exc).__name__)))

    # **必须当场改生效的那个对象**。``broadcast_speak`` 是建 Broadcaster
    # 时读一次的，而 ``self.config.set()`` 从插件内部写配置**不会触发
    # 宿主的 config_change 生命周期**（实测 2026-11-26：日志里
    # "配置已变更" 一次都没出现）。于是配置写进去了、入口返回 Ok、
    # 面板弹"已保存"，而下一轮播报照旧用旧值——**按钮在说谎**。
    #
    # 刻意不调 ``_reset_watch_state()``：那会重建适配器，而新适配器
    # 把现有转录文件全当成"运行期新出现"从 0 开始读，等于把几个月历史
    # 倒进来播一遍（B4 的 ``_seen_at_startup`` 是每实例一份）。
    # 只翻这一个旗标：``Broadcaster.ai_behavior`` 是 property，
    # 每条播报现读，下一次就生效；通知路也现读（``getattr(broadcaster,
    # "speak")``）。不丢合并窗口里的通知，不重放历史。
    if host._broadcaster is not None:
        host._broadcaster.speak = want

    host.logger.info("播报方式已改为：{}",
                     "猫娘复述（respond）" if want else "只出文字（blind）")
    return deps.ok({
        "speak": want,
        "message": ("已保存。下一次播报生效；"
                    + ("猫娘会用她自己的话复述一遍，原文照旧上屏。"
                       if want else "只出文字，角色不开口。")),
    })
