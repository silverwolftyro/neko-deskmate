"""Single authority for Claude/Codex Hook lifecycle policy and orchestration.

Low-level settings / trust file I/O stays in :mod:`hooksetup` and its Codex
helpers. This module owns panel confirmation, online checks, offline semantics,
install / uninstall orchestration, event selection, and runtime-file cleanup.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .hooksetup import (
    EVENT_NAME,
    POST_TOOL_EVENT_NAME,
    POST_TOOL_FAILURE_EVENT_NAME,
    PRE_SKILL_EVENT_NAME,
    PRE_TOOL_EVENT_NAME,
    SESSION_END_EVENT_NAME,
    STOP_EVENT_NAME,
    USER_PROMPT_EVENT_NAME,
)

CLAUDE_HOOK_EVENTS = (
    EVENT_NAME,
    SESSION_END_EVENT_NAME,
    STOP_EVENT_NAME,
    PRE_TOOL_EVENT_NAME,
    PRE_SKILL_EVENT_NAME,
    POST_TOOL_EVENT_NAME,
    POST_TOOL_FAILURE_EVENT_NAME,
    USER_PROMPT_EVENT_NAME,
)

_CLAUDE_ONLY_FILES = ("input_guard.py", "input_guard_relay.py", "security_alert.py")
_SHARED_FILES = ("hook_relay.py", ".agent_deskmate-relay-token")


@dataclass(frozen=True, slots=True)
class HookInstallDeps:
    input_guard_version_supported: Callable[[Any], bool | None]
    claude_code_version: Callable[[], Any]
    asyncio: Any
    install_hook: Callable[..., dict[str, Any]]
    settings_path: Callable[[], Any]
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


@dataclass(frozen=True, slots=True)
class HookUninstallDeps:
    uninstall_hook: Callable[..., dict[str, Any]]
    settings_path: Callable[[], Any]
    uninstall_config: Callable[..., dict[str, Any]]
    codex_hooks_path: Callable[[], Any]
    asyncio: Any
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


@dataclass(frozen=True, slots=True)
class HookManageDeps:
    installed_hook_events: Callable[..., list[str]]
    install_hook: Callable[..., dict[str, Any]]
    settings_path: Callable[[], Any]
    codex_hook_status_of: Callable[..., dict[str, Any]]
    codex_hooks_path: Callable[[], Any]
    cleanup_runtime_files: Callable[..., tuple[list[str], list[str]]]
    asyncio: Any
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


@dataclass(frozen=True, slots=True)
class CodexHookInstallDeps:
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]
    installed_codex_relay_path: Callable[[Any], Any]
    codex_relay_script_name: str
    cc_relay_script_name: str
    sync_relay: Callable[[Any, Any], tuple[bool, str]]
    relay_selfcheck: Callable[[Any], tuple[bool, str]]
    codex_hooks_path: Callable[[], Any]
    write_config: Callable[..., dict[str, Any]]
    build_config: Callable[..., dict[str, Any]]
    trust_state: Callable[..., str]
    grant_trust: Callable[..., dict[str, Any]]
    asyncio: Any


@dataclass(frozen=True, slots=True)
class CodexHookStatusDeps:
    codex_hook_status_of: Callable[..., Any]
    codex_hooks_path: Callable[[], Any]
    asyncio: Any
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


def _from_ui(host: Any) -> bool:
    call_chain = getattr(getattr(host, "ctx", None), "call_chain", None)
    return getattr(getattr(call_chain, "origin", None), "kind", "") == "ui_action"


def _panel_confirmed(host: Any, *, confirm: bool, user_initiated: bool) -> bool:
    return confirm is True and user_initiated is True and _from_ui(host)


def _contains_any_hook(path: Path, markers: tuple[str, ...]) -> bool:
    """Conservatively keep runtime files if configuration cannot be ruled out."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return True
    for groups in data.get("hooks", {}).values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            for hook in group.get("hooks", []):
                if not isinstance(hook, dict):
                    continue
                packed = f"{hook.get('command', '')} {hook.get('commandWindows', '')}"
                if any(marker in packed for marker in markers):
                    return True
    return False


def _contains_our_hook(path: Path) -> bool:
    return _contains_any_hook(path, ("neko-deskmate-approval-relay",))


def cleanup_runtime_files(host: Any, deps: HookUninstallDeps, *,
                           claude_removed: bool) -> tuple[list[str], list[str]]:
    """Remove only known relay files; preserve backups, audits and user data."""
    root = Path(host.data_path())
    codex_present = _contains_our_hook(Path(deps.codex_hooks_path()))
    claude_present = _contains_our_hook(Path(deps.settings_path()))
    input_present = _contains_any_hook(Path(deps.settings_path()), (
        "neko-deskmate-input-guard-relay",
    ))
    names = list(_CLAUDE_ONLY_FILES) if claude_removed or not input_present else []
    if not codex_present and not claude_present:
        names.extend(_SHARED_FILES)
    removed: list[str] = []
    failed: list[str] = []
    for name in names:
        path = root / name
        try:
            if path.exists() or path.is_symlink():
                path.unlink()
                removed.append(name)
        except OSError:
            failed.append(name)
    return removed, failed


async def install_claude_hook(host: Any, deps: HookInstallDeps, *,
                             confirm: bool = False,
                             user_initiated: bool = False):
    if not _panel_confirmed(host, confirm=confirm, user_initiated=user_initiated):
        return deps.err(deps.sdk_error("连接 Claude Code 需要用户在面板明确确认。"))
    if host._approval is None:
        return deps.err(deps.sdk_error("审批服务没启动，先启动同桌猫再连接 Claude Code。"))
    version_supported = deps.input_guard_version_supported(
        await deps.asyncio.to_thread(deps.claude_code_version))
    if version_supported is False:
        return deps.err(deps.sdk_error("当前 Claude Code 版本过低；请升级到 2.1.332 或更高版本后重新连接输入防护。"))
    port = host._approval.port
    result = await deps.asyncio.to_thread(
        deps.install_hook, host.plugin_dir, port,
        settings=deps.settings_path(),
        backup_dir=host.data_path("hook-backups"),
        data_dir=host.data_path(),
    )
    if not result.get("ok"):
        host.logger.error("hook 装配失败：{}", result.get("reason"))
        return deps.err(deps.sdk_error(str(result.get("reason") or "连接失败")))
    host.logger.info(
        "hook 已装配到 {}（端口 {}，备份 {}）。重启 Claude Code 后生效",
        result["settings_file"], port, result.get("backup") or "无（原本没有该文件）",
    )
    return deps.ok({
        "installed": True,
        "settings_file": result["settings_file"],
        "backup": result.get("backup"),
        "port": port,
        "command": result["command"],
        "relay_file": result.get("relay_file"),
        "input_guard_version_confirmed": version_supported is True,
        "message": ("已写入审批、关闭状态、后台任务状态与键鼠输入告警 Hook。重启 Claude Code 后生效；"
                    "审批与键鼠防护失联或授权超时都会交还原生权限流程，不阻断、不爆红。"
                    + ("当前无法确认 Claude Code 版本，请在设置页确认输入防护状态。"
                       if version_supported is None else "")),
    })


async def uninstall_claude_hook(host: Any, deps: HookUninstallDeps, *,
                               confirm: bool = False,
                               user_initiated: bool = False):
    if not _panel_confirmed(host, confirm=confirm, user_initiated=user_initiated):
        return deps.err(deps.sdk_error("卸载 Claude Code hook 需要用户在面板明确确认。"))
    result = await deps.asyncio.to_thread(
        deps.uninstall_hook,
        settings=deps.settings_path(),
        backup_dir=host.data_path("hook-backups"),
    )
    if not result.get("ok"):
        host.logger.error("hook 卸载失败：{}", result.get("reason"))
        return deps.err(deps.sdk_error(str(result.get("reason") or "断开失败")))
    host.logger.info("hook 已卸载（{}，移除 {} 条）",
                     result["settings_file"], result.get("removed", 0))
    removed_files, failed_files = cleanup_runtime_files(
        host, deps, claude_removed=True)
    message = "已断开。Claude Code 恢复原生权限流程。"
    if failed_files:
        message += "部分运行文件清理失败，请查看插件日志。"
    return deps.ok({
        "installed": False,
        "settings_file": result["settings_file"],
        "runtime_files_removed": removed_files,
        "runtime_cleanup_complete": not failed_files,
        "backup": result.get("backup"),
        "removed": result.get("removed", 0),
        "message": message,
    })


async def uninstall_codex_hook(host: Any, deps: HookUninstallDeps):
    config = deps.codex_hooks_path()
    result = await deps.asyncio.to_thread(
        deps.uninstall_config,
        config,
        toml_path=config.parent / "config.toml",
        backup_dir=host.data_path("hook-backups"),
    )
    if not result.get("ok"):
        host.logger.error("Codex hook 卸载失败：{}", result.get("reason"))
        return deps.err(deps.sdk_error(str(result.get("reason") or "卸载失败")))
    host.logger.info("Codex hook 已卸载（{}，移除 {} 条，授信移除 {}）",
                     result["config_file"], result.get("removed", 0),
                     result.get("trust_removed", False))
    removed_files, failed_files = cleanup_runtime_files(
        host, deps, claude_removed=False)
    message = "已摘掉同桌猫的 Codex hook 与对应授信记录。重启 Codex 后生效。"
    if failed_files:
        message += "部分运行文件清理失败，请查看插件日志。"
    return deps.ok({
        "installed": False,
        "config_file": result["config_file"],
        "runtime_files_removed": removed_files,
        "runtime_cleanup_complete": not failed_files,
        "backup": result.get("backup"),
        "trust_backup": result.get("trust_backup"),
        "removed": result.get("removed", 0),
        "trust_removed": result.get("trust_removed", False),
        "message": message,
    })


async def manage_hook_status(host: Any, deps: HookManageDeps):
    installed = await deps.asyncio.to_thread(
        deps.installed_hook_events, settings=deps.settings_path())
    codex = await deps.asyncio.to_thread(
        deps.codex_hook_status_of,
        config_path=deps.codex_hooks_path(), data_dir=host.data_path(),
        plugin_dir=host.plugin_dir,
    )
    codex_state = str(codex.get("state") or "unknown")
    return deps.ok({
        "claude": {"available": list(CLAUDE_HOOK_EVENTS), "installed": installed},
        "codex": {
            "available": ["PermissionRequest"],
            "installed": codex_state not in {"not_configured", "unavailable", "unknown"},
            "state": codex_state,
            "trust": codex.get("trust", "unknown"),
        },
    })


async def manage_hook_save(host: Any, deps: HookManageDeps, *,
                           claude_events: list[str], codex: bool,
                           confirm: bool = False,
                           user_initiated: bool = False):
    if not _panel_confirmed(host, confirm=confirm, user_initiated=user_initiated):
        return deps.err(deps.sdk_error("保存 Hook 选择需要用户在面板明确确认。"))
    selected = set(claude_events)
    if not selected <= set(CLAUDE_HOOK_EVENTS) or len(selected) != len(claude_events):
        return deps.err(deps.sdk_error("包含未知的 Hook 事件。"))
    if (selected or codex) and host._approval is None:
        return deps.err(deps.sdk_error("审批服务没启动，先启动同桌猫再保存 Hook 选择。"))
    result = await deps.asyncio.to_thread(
        deps.install_hook, host.plugin_dir, host._approval.port if host._approval else 0,
        settings=deps.settings_path(), backup_dir=host.data_path("hook-backups"),
        data_dir=host.data_path(), selected_events=selected,
    )
    if not result.get("ok"):
        return deps.err(deps.sdk_error(str(result.get("reason") or "Claude Hook 保存失败")))
    codex_status = await deps.asyncio.to_thread(
        deps.codex_hook_status_of,
        config_path=deps.codex_hooks_path(), data_dir=host.data_path(),
        plugin_dir=host.plugin_dir,
    )
    codex_installed = str(codex_status.get("state") or "unknown") not in {
        "not_configured", "unavailable", "unknown",
    }
    codex_result: Any = None
    if codex and not codex_installed:
        codex_result = await host.codex_hook_install(trust=True)
    elif not codex and codex_installed:
        codex_result = await host.codex_hook_uninstall()
    if codex_result is not None and getattr(codex_result, "is_err", lambda: False)():
        return deps.err(deps.sdk_error("Claude Hook 已保存，但 Codex Hook 保存失败。"))
    removed_files, failed_files = deps.cleanup_runtime_files(
        host, claude_removed=not selected)
    return deps.ok({
        "claude_installed": sorted(selected),
        "codex_installed": codex,
        "runtime_files_removed": removed_files,
        "runtime_cleanup_complete": not failed_files,
        "message": "Hook 选择已保存；重启对应 Agent 后生效。",
    })


async def install_codex_hook(host: Any, kwargs: dict[str, Any], deps: CodexHookInstallDeps):
    if host._approval is None:
        return deps.err(deps.sdk_error("审批服务没启动，先启动同桌猫再连接 Codex。"))
    port = host._approval.port
    target = deps.installed_codex_relay_path(host.data_path())
    for name in (deps.codex_relay_script_name, deps.cc_relay_script_name):
        source = host.plugin_dir / name
        if not source.is_file():
            return deps.err(deps.sdk_error(f"插件目录里没有中继脚本：{source}"))
        ok, why = await deps.asyncio.to_thread(deps.sync_relay, source, target.with_name(name))
        if not ok:
            host.logger.error("中继副本同步失败（{}）：{}", name, why)
            return deps.err(deps.sdk_error(str(why or f"中继脚本 {name} 同步失败")))
    ok, why = await deps.asyncio.to_thread(deps.relay_selfcheck, target)
    if not ok:
        host.logger.error("Codex 中继自检不过：{}", why)
        return deps.err(deps.sdk_error(str(why or "中继脚本自检失败")))
    config = deps.codex_hooks_path()
    result = await deps.asyncio.to_thread(
        deps.write_config, config, deps.build_config(script=target, port=port),
        backup_dir=host.data_path("hook-backups"),
    )
    if not result.get("ok"):
        host.logger.error("Codex hook 装配失败：{}", result.get("reason"))
        return deps.err(deps.sdk_error(str(result.get("reason") or "连接失败")))
    host.logger.info("Codex hook 已装配到 {}（端口 {}，备份 {}）",
                     result["config_file"], port,
                     result.get("backup") or "无（原本没有该文件）")
    trust_result = None
    if kwargs.get("trust") is True:
        toml = config.parent / "config.toml"
        if await deps.asyncio.to_thread(deps.trust_state, result["config_file"], toml_path=toml) == "trusted":
            trust_result = {"ok": True, "config_file": str(toml),
                            "backup": None, "requires_restart": False}
        else:
            trust_result = await deps.asyncio.to_thread(
                deps.grant_trust,
                result["config_file"],
                toml_path=toml,
                backup_dir=host.data_path("hook-backups"),
            )
            if not trust_result.get("ok"):
                host.logger.error("Codex hook 授信失败：{}", trust_result.get("reason"))
                return deps.err(deps.sdk_error(str(trust_result.get("reason") or "授信失败")))
            host.logger.info("Codex hook 已授信（{}，备份 {}；运行中的 Codex 下次启动加载）",
                             trust_result["key"],
                             trust_result.get("backup") or "无（原本没有该文件）")
    trust = await deps.asyncio.to_thread(
        deps.trust_state, result["config_file"], toml_path=config.parent / "config.toml",
    )
    if trust == "trusted":
        message = "已装配并授信。Codex 需要审批的动作会先来问你。"
        if (trust_result or {}).get("requires_restart"):
            message += "运行中的 Codex 下次启动加载这条授信。"
    else:
        message = ("已装配，但授信记录没生效。请在面板里再点一次"
                   "「装配并授信」；不需要去 Codex 里按 t。")
    return deps.ok({
        "installed": True,
        "config_file": result["config_file"],
        "backup": result.get("backup"),
        "relay_file": str(target),
        "port": port,
        "trust": trust,
        "trust_config_file": (trust_result or {}).get("config_file"),
        "trust_backup": (trust_result or {}).get("backup"),
        "requires_restart": bool((trust_result or {}).get("requires_restart")),
        "message": message,
    })


async def codex_hook_status(host: Any, deps: CodexHookStatusDeps):
    if host._approval is None:
        return deps.err(deps.sdk_error("审批服务未运行"))
    result = await deps.asyncio.to_thread(
        deps.codex_hook_status_of,
        config_path=deps.codex_hooks_path(),
        data_dir=host.data_path(),
        plugin_dir=host.plugin_dir,
    )
    return deps.ok(result)
