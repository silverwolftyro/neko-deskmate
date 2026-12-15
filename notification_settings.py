"""Notification settings validation and persistence.

The plugin entry point resolves result constructors and configuration helpers per
call.  This module only validates and saves notification settings; it never
changes approval decisions or observation adapters.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class NotificationSettingsDeps:
    """Entry-point globals resolved once per notification settings save."""

    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]
    final_reply_mode: Callable[[Any], str]
    has_model_key: Callable[[dict[str, Any]], bool]
    tracker_section: Callable[[dict[str, Any]], dict[str, Any]]
    mode_info: str
    auth_scope_final_reply_cloud: str
    to_bool: Callable[[Any, bool], bool]


async def set_notifications(host: Any, params: Any, deps: NotificationSettingsDeps):
    """一次保存首屏通知设置；未提供的字段保持不变。"""
    if params.failure_profile is not None:
        profile = str(params.failure_profile).strip().lower()
        if profile not in {"light", "medium", "heavy"}:
            return deps.err(deps.sdk_error("失败档位只能是 light / medium / heavy"))
    if params.final_reply_mode is not None:
        mode = deps.final_reply_mode(params.final_reply_mode)
        if mode != str(params.final_reply_mode).strip().lower():
            return deps.err(deps.sdk_error("最终回复解读只能是 off / privacy / info"))
    config = None
    if params.voice is True or params.final_reply_completion is True:
        config = await host._plugin_config()
    if params.voice is True:
        if not deps.has_model_key(config):
            return deps.err(deps.sdk_error("没配 API key，不能让猫娘念——那需要主模型接一轮。"
                                "先在「AI 解释（可选）」里填 key。"))
    if params.final_reply_completion is True:
        progress = deps.tracker_section(config)
        effective_mode = deps.final_reply_mode(
            params.final_reply_mode
            if params.final_reply_mode is not None
            else progress.get("final_reply_mode"))
        if effective_mode != deps.mode_info:
            return deps.err(deps.sdk_error(
                "请先把「最终回复解读」切到「信息优先」，再开启完成播报摘要。"))
        if not deps.has_model_key(config):
            return deps.err(deps.sdk_error(
                "请先在「AI 解释（可选）」里配置模型 key，再开启完成播报摘要。"))
        approval = getattr(host, "_approval", None)
        if (approval is None
                or deps.auth_scope_final_reply_cloud not in approval.authorized_scopes()):
            return deps.err(deps.sdk_error(
                "尚未确认最终回复云端授权，请先点击「授权最终回复云端处理」并完成授权。"))
        effective_boundary = deps.to_bool(
            params.boundary_notify
            if params.boundary_notify is not None
            else progress.get("boundary_notify"), True)
        if not effective_boundary:
            return deps.err(deps.sdk_error("请先开启「完成播报」，再开启完成播报摘要。"))
    updates = {
        "boundary_notify": params.boundary_notify,
        "failure_profile": (str(params.failure_profile).strip().lower()
                            if params.failure_profile is not None else None),
        "final_reply_mode": (deps.final_reply_mode(params.final_reply_mode)
                             if params.final_reply_mode is not None else None),
        "final_reply_completion": params.final_reply_completion,
        "voice": params.voice,
    }
    try:
        for name, value in updates.items():
            if value is not None:
                await host.config.set(f"agent_deskmate.progress.{name}",
                                      value, timeout=5.0)
    except Exception as exc:
        host.logger.error("写通知设置失败：{}", type(exc).__name__)
        return deps.err(deps.sdk_error("保存失败：{}".format(type(exc).__name__)))
    config = getattr(host, "_last_config", {}) or {}
    progress = config.get("progress")
    if not isinstance(progress, dict):
        progress = {}
        config["progress"] = progress
    for name, value in updates.items():
        if value is not None:
            progress[name] = value
    host._last_config = config
    if deps.final_reply_mode(progress.get("final_reply_mode")) != deps.mode_info:
        host._final_reply_manager.clear(getattr(host, "_tracker", None))
    elif (not deps.to_bool(progress.get("final_reply_completion"), False)
          or not deps.to_bool(progress.get("boundary_notify"), True)):
        host._final_reply_manager.clear_completion(getattr(host, "_tracker", None))
    host._sync_tracker_config(config)
    host.logger.info("通知设置已保存")
    return deps.ok({"message": "已保存，下一次播报生效。"})
