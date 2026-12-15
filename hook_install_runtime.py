"""Claude Code hook installation runtime.

The plugin entry point resolves version probing and hooksetup helpers per call.
This module only gates and installs settings.json hooks; it never starts approval
services, changes approval state, or touches Codex configuration.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class HookInstallDeps:
    """Entry-point globals resolved once per Claude hook install."""

    input_guard_version_supported: Callable[[Any], bool | None]
    claude_code_version: Callable[[], Any]
    asyncio: Any
    install_hook: Callable[..., dict[str, Any]]
    settings_path: Callable[[], Any]
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


async def install_claude_hook(host: Any, deps: HookInstallDeps):
    """装配审批 hook。幂等：重复调用是替换，不会多出一条。

    **只动 ``~/.claude/settings.json``**，写之前先备份到
    ``<用户数据>/plugins/agent_deskmate/hook-backups/``，备份路径在返回值里。
    别人的 hook 一概不碰。

    自检不过就不写文件：装一条跑不起来的 command hook，等于让用户每次
    权限请求都看一次报错，比不装更糟。
    """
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
        "message": ("已写入审批、关闭状态、后台任务状态与键鼠接管防护 Hook。重启 Claude Code 后生效；"
                    "审批失联会交还原生弹窗，键鼠防护失联会拒绝执行。"
                    + ("当前无法确认 Claude Code 版本，请在设置页确认输入防护状态。"
                       if version_supported is None else "")),
    })
