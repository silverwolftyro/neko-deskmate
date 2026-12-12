"""Codex hook installation and trust orchestration.

The plugin entry point resolves hooksetup and trust helpers per call.  This module
only synchronizes relays, runs self-check, merges hooks.json, and applies explicit
trust; it never starts approval services or changes observation state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class CodexHookInstallDeps:
    """Entry-point globals resolved once per Codex hook install."""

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


async def install_codex_hook(host: Any, kwargs: dict[str, Any], deps: CodexHookInstallDeps):
    """写 hooks.json + 同步中继 + 自检 +（用户明确请求时）写授信记录。

    **自检不过就不写文件**：装一条跑不起来的 command hook，等于让用户每次
    审批都看一次报错，比不装更糟（`hooksetup.install_hook` 同一条理由）。

    ``trust=True`` 只在用户点击「装配并授信」时由面板传入。这不是后台
    偷偷改信任：确认框明确说会写 config.toml 的授信记录，用户点确认
    就是把 Codex 那次 `t` 的同意搬到产品里做一次。
    """
    if host._approval is None:
        return deps.err(deps.sdk_error("审批服务没启动，先启动同桌猫再连接 Codex。"))
    port = host._approval.port
    # **两份都要同步**：`codex_hook_relay.py` 是个壳，它
    # `import hook_relay` 拿探活/转发/形状校验/纯 ASCII 输出那一套。
    # 只同步壳的话，从没装过 Claude Code hook 的用户（数据目录里没有
    # `hook_relay.py`）一跑就 ImportError——真机 2026-11-30 抓到：
    # 面板上永远出不了 `ready`，而原因藏在一条没人看的日志里。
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
            # 已经授信且内容没变：别重写用户的全局配置，也别骗人说
            # "需要重启"——当前进程早就拿着有效授信。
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
