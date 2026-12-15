"""Explanation context settings validation and persistence.

The plugin entry point resolves schema, translation, and result constructors per
call.  This module only saves the context flag and mirrors it into memory; it
never reads transcripts, calls models, or clears caches.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class ExplainContextSettingsDeps:
    """Entry-point globals resolved once per explanation context save."""

    explain_context_update: Any
    to_bool: Callable[[Any, bool], bool]
    tr: Callable[..., str]
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


async def set_explain_context(host: Any, params: Any, deps: ExplainContextSettingsDeps):
    """写 ``[agent_deskmate.approval].explain_include_context``。"""
    want = params.enabled if isinstance(params, deps.explain_context_update) \
        else deps.to_bool(params, False)
    try:
        await host.config.set("agent_deskmate.approval.explain_include_context",
                              want, timeout=5.0)
    except Exception as exc:
        host.logger.error("写复核上下文开关失败：{}", type(exc).__name__)
        return deps.err(deps.sdk_error("保存失败：{}".format(type(exc).__name__)))
    # config.set 不触发宿 config_change；复核现读 host._last_config，必须当场同步。
    config = getattr(host, "_last_config", {}) or {}
    approval = config.get("approval")
    if not isinstance(approval, dict):
        approval = {}
        config["approval"] = approval
    approval["explain_include_context"] = want
    host._last_config = config
    host.logger.info("复核附带对话上下文已改为：{}", "开启" if want else "关闭")
    return deps.ok({
        "enabled": want,
        "message": deps.tr(
            "entry.settings_set_explain_context.saved_on" if want
            else "entry.settings_set_explain_context.saved_off",
            default="已保存。下一次点「这是什么」生效；开启时会发送最近消息与"
                    "agent 调用前说明，不保存。" if want else
                    "已保存。插件完全不读 Claude Code / Codex 转录文件。",
        ),
    })
