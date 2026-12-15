"""Claude and Codex hook uninstall runtimes.

The plugin entry point keeps plugin/UI decorators and resolves path and uninstall
helpers per call.  These functions only remove their own hook/trust records and
return backup information; they never start services, clear approval state, or
modify unrelated configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class HookUninstallDeps:
    """Entry-point globals resolved once per hook uninstall."""

    uninstall_hook: Callable[..., dict[str, Any]]
    settings_path: Callable[[], Any]
    uninstall_config: Callable[..., dict[str, Any]]
    codex_hooks_path: Callable[[], Any]
    asyncio: Any
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


async def uninstall_claude_hook(host: Any, deps: HookUninstallDeps):
    """卸载。同样只动 settings.json，先备份再写。"""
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
    return deps.ok({
        "installed": False,
        "settings_file": result["settings_file"],
        "backup": result.get("backup"),
        "removed": result.get("removed", 0),
        "message": "已断开。Claude Code 恢复原生权限流程。",
    })


async def uninstall_codex_hook(host: Any, deps: HookUninstallDeps):
    """卸载 Codex hook 与对应授信；只动我们自己的记录。"""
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
    return deps.ok({
        "installed": False,
        "config_file": result["config_file"],
        "backup": result.get("backup"),
        "trust_backup": result.get("trust_backup"),
        "removed": result.get("removed", 0),
        "trust_removed": result.get("trust_removed", False),
        "message": "已摘掉同桌猫的 Codex hook 与对应授信记录。重启 Codex 后生效。",
    })
