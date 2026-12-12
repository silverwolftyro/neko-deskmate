"""Panel hook health aggregation.

The plugin entry point resolves hooksetup, hookhealth, and version-probing helpers
per call.  This function only reads and aggregates approval, SessionEnd, Stop, and
InputGuard hook state; it never repairs hooks, writes configuration, or reads
observation data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class PanelHookHealthDeps:
    """Entry-point globals resolved once per panel hook health read."""

    installed_hook: Callable[..., Any]
    settings_path: Callable[[], Any]
    classify_hook: Callable[..., Any]
    refine_with_relay: Callable[..., Any]
    session_end_event_name: str
    classify_session_end_hook: Callable[..., Any]
    stop_event_name: str
    hookhealth: Any
    pre_tool_event_name: str
    pre_skill_event_name: str
    input_guard_script_name: str
    input_guard_policy_name: str
    security_alert_script_name: str
    relay_matches: Callable[[Any, Any], bool]
    path_type: Callable[[Any], Any]
    classify_input_guard_hook: Callable[..., Any]
    input_guard_version_supported: Callable[[Any], bool | None]
    claude_code_version: Callable[[], Any]


def panel_hook_health(host: Any, deps: PanelHookHealthDeps) -> dict[str, object]:
    """同步读取 hook 配置；由 panel_context 丢到线程，避免慢盘卡住事件循环。"""
    approval = host._approval
    installed = deps.installed_hook(deps.settings_path(), host.data_path())
    health = deps.classify_hook(installed, target=deps.settings_path(),
                           expected_port=approval.port)
    health = deps.refine_with_relay(
        health,
        script=installed.get("script") if installed else None,
        plugin_dir=host.plugin_dir,
    )
    hook_health = health.as_dict()
    end_installed = deps.installed_hook(
        deps.settings_path(), host.data_path(), event=deps.session_end_event_name)
    end_health = deps.classify_session_end_hook(
        end_installed, target=deps.settings_path(),
        expected_port=approval.port)
    end_health = deps.refine_with_relay(
        end_health,
        script=end_installed.get("script") if end_installed else None,
        plugin_dir=host.plugin_dir, feature="会话关闭",
    )
    hook_health["session_end"] = end_health.as_dict()
    stop_installed = deps.installed_hook(
        deps.settings_path(), host.data_path(), event=deps.stop_event_name)
    stop_health = deps.hookhealth.classify_stop_hook(
        stop_installed, target=deps.settings_path(),
        expected_port=approval.port)
    stop_health = deps.refine_with_relay(
        stop_health,
        script=stop_installed.get("script") if stop_installed else None,
        plugin_dir=host.plugin_dir, feature="后台任务",
    )
    hook_health["stop"] = stop_health.as_dict()
    guard_installed = deps.installed_hook(
        deps.settings_path(), host.data_path(), event=deps.pre_tool_event_name)
    skill_installed = deps.installed_hook(
        deps.settings_path(), host.data_path(), event=deps.pre_skill_event_name)
    guard_script = (guard_installed or {}).get("script")
    guard_current: bool | None = None
    if guard_script:
        guard_current = (
            deps.relay_matches(
                host.plugin_dir / deps.input_guard_script_name, guard_script)
            and deps.relay_matches(
                host.plugin_dir / deps.input_guard_policy_name,
                deps.path_type(guard_script).with_name(deps.input_guard_policy_name))
            and deps.relay_matches(
                host.plugin_dir / deps.security_alert_script_name,
                deps.path_type(guard_script).with_name(deps.security_alert_script_name))
        )
    guard_health = deps.classify_input_guard_hook(
        guard_installed,
        target=str(deps.settings_path()),
        expected_port=approval.port,
        version_supported=deps.input_guard_version_supported(deps.claude_code_version()),
        script_current=guard_current,
        skill_installed=skill_installed,
        require_skill=True,
    )
    hook_health["input_guard"] = guard_health.as_dict()
    return hook_health
