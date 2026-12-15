"""Hub card and input-control settings validation and persistence.

The plugin entry point resolves result constructors and input-control helpers per
call.  This module only saves settings and updates the live guard; it never
rebuilds trackers or watchers.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class HubCardSettingsDeps:
    """Entry-point globals resolved once per hub card settings save."""

    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]
    input_guard_settings: Callable[[dict[str, Any]], tuple[bool, float, float]]


async def set_hub_cards(host: Any, params: Any, deps: HubCardSettingsDeps):
    """保存关闭卡片保留时长与输入防护；不重建 tracker，不丢已有会话状态。"""
    if params.input_guard_emergency_backend not in (None, "off"):
        return deps.err(deps.sdk_error("可信急停后端尚未获政策批准，只能保持 off"))
    updates = {
        "closed_user_exit_seconds": params.closed_user_exit_seconds,
        "closed_session_clear_seconds": params.closed_session_clear_seconds,
        "closed_unknown_seconds": params.closed_unknown_seconds,
        "background_silence_seconds": params.background_silence_seconds,
        "input_guard_enabled": params.input_guard_enabled,
        "input_guard_timeout_seconds": params.input_guard_timeout_seconds,
        "input_guard_active_lease_seconds": params.input_guard_active_lease_seconds,
        "input_guard_emergency_backend": params.input_guard_emergency_backend,
        "hub_intent_mode": params.hub_intent_mode,
        "hub_tool_name_mode": params.hub_tool_name_mode,
        "hub_detail_natural": params.hub_detail_natural,
        "hub_detail_stage": params.hub_detail_stage,
        "hub_detail_concise": params.hub_detail_concise,
        "hub_recent_behavior": params.hub_recent_behavior,
        "hub_task_card_mode": params.hub_task_card_mode,
    }
    try:
        for name, value in updates.items():
            if value is not None:
                await host.config.set(f"agent_deskmate.progress.{name}",
                                      value, timeout=5.0)
    except Exception as exc:
        host.logger.error("写任务卡设置失败：{}", type(exc).__name__)
        return deps.err(deps.sdk_error("保存失败：{}".format(type(exc).__name__)))

    # config.set 不触发宿主的 config_change；保留设置由下一次
    # _sync_waiting_view 现读 _last_config，因此只同步这份内存配置。
    config = getattr(host, "_last_config", {}) or {}
    progress = config.get("progress")
    if not isinstance(progress, dict):
        progress = {}
        config["progress"] = progress
    for name, value in updates.items():
        if value is not None:
            progress[name] = value
    host._last_config = config
    if getattr(host, "_input_guard", None) is not None:
        enabled, timeout_seconds, lease_seconds = deps.input_guard_settings(config)
        host._input_guard.enabled = enabled
        host._input_guard.timeout_seconds = timeout_seconds
        host._input_guard.active_lease_seconds = lease_seconds
    host.logger.info("任务卡保留时长与输入防护设置已保存")
    return deps.ok({"message": "已保存，下一次任务卡刷新生效。"})
