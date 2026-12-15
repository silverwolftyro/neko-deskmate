"""Voice-chain debug entry runtime.

The plugin entry point resolves delivery and model-key helpers per call.  This
module only validates text, reserves/refunds cooldown, and submits the dual
channel; it never changes configuration, rebuilds broadcasters, or touches
approval state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class SpeakTestDeps:
    """Entry-point globals resolved once per speak-test request."""

    speak: Callable[..., tuple[str, str]]
    source: str
    speak_test_max: int
    has_model_key: Callable[[dict[str, Any]], bool]
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


async def speak_test(host: Any, text: str, deps: SpeakTestDeps):
    """让她把 ``text`` 原样念出来（语音链调试入口）。

    **为什么需要这个入口**：插件能自主触发的播报只有规则命中那条路，
    而那条路的文本永远是「事件报告：<命令>」形状——指示会被包在里面、
    处在 shell 命令的语法位置上，她合理地当成命令文本而非对她的指示。
    所以「让她按预先的脚本说话」在这条路上做不到，必须有一个人能推
    任意文本的口子。这就是那个口子。

    走 ``broadcast.speak`` 的双通道（念 + 留底），不自己拼 push——
    红线 1 的"推送只有一处出口"照样成立。

    **冷却照算**：宿主前端有个连发 respond 会弄坏音频的 bug
    （见 ``broadcast.RESPOND_COOLDOWN``），调试入口不例外。
    被挡了就明说还差几秒，不假装发了。
    """
    body = str(text or "").strip()
    if not body:
        return deps.err(deps.sdk_error("要给一句让她念的话。"))
    if len(body) > deps.speak_test_max:
        return deps.err(deps.sdk_error(
            "太长了（{} 字，上限 {}）。句子越长她越容易跑偏，"
            "这不是保守，是实测出来的。".format(len(body), deps.speak_test_max)))

    config = await host._plugin_config()
    if not deps.has_model_key(config):
        return deps.err(deps.sdk_error(
            "没配 API key——让她念需要主模型接一轮。"
            "先在「AI 解释（可选）」里填 key。"))

    # 只解析一次，念和留底都用这个结果：拆成两次调用会让第二次
    # 看到的是第一次刚刷新的时间戳，凭空多出一段冷却。
    # **手动入口也照算**——用户 2026-11-26 明确要求保留这 30 秒限制，
    # 前提是它必须写在 UI 上（见面板那段文案），不能静默挡人。
    speak_on = bool(getattr(host._broadcaster, "speak", False))
    behavior = "respond" if speak_on else "blind"
    reservation = previous = 0.0
    if host._broadcaster is not None and speak_on:
        reserve = getattr(host._broadcaster, "reserve_ai_behavior", None)
        if reserve is not None:
            behavior, reservation, previous = reserve()
        else:
            behavior = host._broadcaster.resolve_ai_behavior()

    spoken, precise = deps.speak(
        host.push_message, body, source=deps.source, logger=host.logger,
        tag="speak_test", ai_behavior=behavior,
    )
    if behavior == "respond":
        if spoken == "sent":
            host._broadcaster.mark_respond_sent()
        else:
            refund = getattr(host._broadcaster, "refund_respond_reservation", None)
            if refund is not None:
                refund(reservation, previous)
    if not speak_on:
        spoken = "skipped"
        message = "精确文字已提交；总开关关闭，这一轮没让她念。"
    elif behavior != "respond":
        message = ("精确文字已提交，但这一轮没让她念——"
                   "30 秒内不重复发，上一条还没过冷却。再等一会儿。")
    else:
        message = "语音与精确文字均已提交。"
    if precise != "sent":
        return deps.err(deps.sdk_error(
            "精确文字留底失败（{}）；{}".format(
                precise, "语音已提交" if spoken == "sent" else "语音未提交")))
    if behavior == "respond" and spoken != "sent":
        return deps.err(deps.sdk_error("语音提交失败（{}）；精确文字已提交。".format(spoken)))
    return deps.ok({
        "spoken": spoken,
        "precise": precise,
        "message": message,
    })
