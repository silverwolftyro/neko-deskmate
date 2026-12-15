"""Voice reminder settings validation and persistence.

The plugin entry point resolves result constructors and the model-key gate per
call.  This module only saves the progress voice flag; it never flips the
broadcaster, rebuilds trackers, resets observation state, or sends notices.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class VoiceSettingsDeps:
    """Entry-point globals resolved once per voice settings save."""

    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]
    has_model_key: Callable[[dict[str, Any]], bool]


async def set_voice(host: Any, voice: bool, deps: VoiceSettingsDeps):
    """写 ``[agent_deskmate.progress].voice``。

    2026-11-28 新增。这一票**以前只在 toml 里**，用户根本够不着——
    而它管的正是整套里最侵入的那种输出（她开口念）。
    **够不着的 veto 不算 veto。**

    它是**功能开关，不是总开关**：总开关是
    ``[agent_deskmate.approval].broadcast_speak``，两个都要开才真的会念。
    （2026-11-28 之前这里是用 ``resolve_ai_behavior(force=…)`` 绕过
    总开关的，那个参数已删。）

    **没配 api_key 时不许开**：``respond`` 要主模型接一轮，
    红线 3 是零 key 只跑 L0。返回 Err 让面板说明原因，
    而不是假装保存成功、下次静默失效。
    """
    want = bool(voice)
    if want:
        config = await host._plugin_config()
        if not deps.has_model_key(config):
            return deps.err(deps.sdk_error(
                "没配 API key，不能让猫娘念——那需要主模型接一轮。"
                "先在「AI 解释（可选）」里填 key，再来开这个。"))
    try:
        await host.config.set("agent_deskmate.progress.voice",
                              want, timeout=5.0)
    except Exception as exc:
        host.logger.error("写语音提醒失败：{}", type(exc).__name__)
        return deps.err(deps.sdk_error("保存失败：{}".format(type(exc).__name__)))

    # 同 ``settings_set_speak``：``config.set`` 不触发宿主的
    # config_change，必须当场改生效的那个值，否则按钮在说谎。
    # ``voice_on`` 是 ``_poll_once`` 每轮现读的局部变量，
    # 写进配置就够了；这里只留一条日志。
    host.logger.info("跑完/出事/在等的语音提醒已改为：{}",
                     "让猫娘念" if want else "只出文字")
    return deps.ok({
        "voice": want,
        "message": ("已保存。下一次这类通知生效；"
                    + ("跑完 / 出事 / 在等会让猫娘念出来。"
                       if want else "这三类只出文字，角色不开口。"
                                    "（普通播报的复述另有一个开关。）")),
    })
