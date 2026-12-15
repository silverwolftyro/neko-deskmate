"""Startup hook and relay self-healing checks.

The plugin entry point resolves hooksetup, hookhealth, and Codex patch seams per
call.  These checks only inspect or repair installed hook copies; they never
change approval gating or start services.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class InstalledHookCheckDeps:
    settings_path: Callable[[], Any]
    installed_hook: Callable[..., Any]
    classify_hook: Callable[..., Any]
    refine_with_relay: Callable[..., Any]
    session_end_event_name: str
    classify_session_end_hook: Callable[..., Any]
    hookhealth: Any
    stop_event_name: str
    source_relay_path: Callable[[Any], Any]
    sync_relay: Callable[[Any, Any], tuple[bool, str]]


@dataclass(frozen=True, slots=True)
class InputGuardCheckDeps:
    settings_path: Callable[[], Any]
    installed_hook: Callable[..., Any]
    pre_tool_event_name: str
    pre_skill_event_name: str
    input_guard_script_name: str
    input_guard_policy_name: str
    security_alert_script_name: str
    relay_matches: Callable[[Any, Any], bool]
    path_type: Callable[[Any], Any]
    classify_input_guard_hook: Callable[..., Any]
    input_guard_version_supported: Callable[[Any], bool]
    claude_code_version: Callable[[], Any]
    outdated: str
    script_missing: str
    ok_state: str
    sync_input_guard: Callable[[Any, Any], tuple[bool, str]]


@dataclass(frozen=True, slots=True)
class CodexRelayCheckDeps:
    codex_hooks_path: Callable[[], Any]
    codex_relay_script: Callable[[Any], Any]
    codex_relay_script_name: str
    cc_relay_script_name: str
    relay_matches: Callable[[Any, Any], bool]
    sync_relay: Callable[[Any, Any], tuple[bool, str]]


def check_installed_hook_port(host: Any, port: int, deps: InstalledHookCheckDeps) -> None:
    """启动自检：已装进 Claude Code settings 的那条 hook 还好不好用。

    判定**不在这个方法里**——在 ``hookhealth.classify_hook`` /
    ``deps.refine_with_relay``。这里是它的一个消费者（另一个是设置面板）。
    两处各写一遍就是两套判据，诊断自己就成了第二套判据
    （B8 同类缺陷：诊断与常驻轮询对不上）。

    本方法保留启动时才有的**副作用**：中继副本过期就自动重写。
    面板是只读消费者，不修，只报告。
    """
    target = deps.settings_path()
    installed = deps.installed_hook(target, host.data_path())
    health = deps.classify_hook(installed, target=target, expected_port=port)
    health = deps.refine_with_relay(
        health, script=installed.get("script") if installed else None,
        plugin_dir=host.plugin_dir,
    )
    end_installed = deps.installed_hook(
        target, host.data_path(), event=deps.session_end_event_name)
    end_health = deps.classify_session_end_hook(
        end_installed, target=target, expected_port=port)
    if end_health.state != deps.hookhealth.OK:
        getattr(host.logger, end_health.log_method)(
            end_health.log_message, *end_health.log_args)

    stop_installed = deps.installed_hook(
        target, host.data_path(), event=deps.stop_event_name)
    stop_health = deps.hookhealth.classify_stop_hook(
        stop_installed, target=target, expected_port=port)
    if stop_health.state != deps.hookhealth.OK:
        getattr(host.logger, stop_health.log_method)(
            stop_health.log_message, *stop_health.log_args)

    # 过期：启动时自动修（这是启动自检的传统行为），修不好才报错。
    if health.state == deps.hookhealth.OUTDATED:
        source = deps.source_relay_path(host.plugin_dir)
        script = (installed or {}).get("script")
        ok, why = deps.sync_relay(source, script)
        if not ok:
            host.logger.error(
                "审批中继副本与插件里的版本不一致，且重写失败：{}。"
                "请调一次 hook_install 入口重写这条 hook", why,
            )
            return
        host.logger.warning(
            "审批中继副本（{}）与插件里的版本不一致，已自动重写。"
            "这条 hook 指向的就是它，所以下一次权限请求起就用上新版；"
            "若重写一直不成功，请调一次 hook_install 入口", script,
        )
        return

    # 用方法名而不是数字级别：测试桩的 logger 只有 info/warning/error。
    getattr(host.logger, health.log_method)(
        health.log_message, *health.log_args)


def check_input_guard_hook(host: Any, port: int, deps: InputGuardCheckDeps) -> None:
    """A2619 hook health; never calls an unknown version connected."""

    target = deps.settings_path()
    installed = deps.installed_hook(
        target, host.data_path(), event=deps.pre_tool_event_name)
    skill_installed = deps.installed_hook(
        target, host.data_path(), event=deps.pre_skill_event_name)
    script = (installed or {}).get("script")
    current: bool | None = None
    if script:
        current = (
            deps.relay_matches(
                host.plugin_dir / deps.input_guard_script_name, script)
            and deps.relay_matches(
                host.plugin_dir / deps.input_guard_policy_name,
                deps.path_type(script).with_name(deps.input_guard_policy_name))
            and deps.relay_matches(
                host.plugin_dir / deps.security_alert_script_name,
                deps.path_type(script).with_name(deps.security_alert_script_name))
        )
    health = deps.classify_input_guard_hook(
        installed,
        target=str(target),
        expected_port=port,
        version_supported=deps.input_guard_version_supported(deps.claude_code_version()),
        script_current=current,
        skill_installed=skill_installed,
        require_skill=True,
    )
    if installed is not None and health.state in {deps.outdated, deps.script_missing}:
        ok, why = deps.sync_input_guard(host.plugin_dir, host.data_path())
        if ok:
            current = (
                deps.relay_matches(
                    host.plugin_dir / deps.input_guard_script_name, script)
                and deps.relay_matches(
                    host.plugin_dir / deps.input_guard_policy_name,
                    deps.path_type(script).with_name(deps.input_guard_policy_name))
                and deps.relay_matches(
                    host.plugin_dir / deps.security_alert_script_name,
                    deps.path_type(script).with_name(deps.security_alert_script_name))
            )
            health = deps.classify_input_guard_hook(
                installed,
                target=str(target),
                expected_port=port,
                version_supported=deps.input_guard_version_supported(deps.claude_code_version()),
                script_current=current,
                skill_installed=skill_installed,
                require_skill=True,
            )
            if health.state == deps.ok_state:
                host.logger.warning("输入防护中继与检测器副本已自动修复（{}）", script)
        else:
            host.logger.error("输入防护中继与检测器副本修复失败：{}", why)
    if health.state != deps.ok_state:
        getattr(host.logger, health.log_method)(
            health.log_message, *health.log_args)


def check_codex_relay(host: Any, deps: CodexRelayCheckDeps) -> None:
    """启动自检 · Codex 那条中继：副本在不在、过不过期。

    **为什么单独一个方法而不并进 ``_check_installed_hook_port``**：
    那边判的是 Claude Code 的 `settings.json`，用的是 `hookhealth.classify_hook`
    那一整套判据；Codex 这边只有一件事——「`~/.codex/hooks.json` 里写着的那份
    中继脚本还在不在、是不是当前版本」。两件事的判据不同，合成一个方法
    就是两套判据共用一个名字（B8 同类缺陷）。

    **为什么必须在启动时修**：数据目录里的中继副本不会自己更新。
    插件升级改了中继协议、而 codex 的 hook 还指向旧副本时，症状是
    「Codex 那边什么都不弹」——而 `~/.codex/hooks.json` 是用户全局配置，
    我们看不见它坏了。所以每次启动都对一次，坏了当场重写 + 告警。

    **hooks.json 不存在就什么都不做**：没配 codex 观测源是本机的常态，
    不该为一个不存在的配置刷日志。
    """
    try:
        config = deps.codex_hooks_path()
    except OSError as exc:
        host.logger.warning("读不到 Codex 的 hooks 配置路径（{}）：{}",
                            type(exc).__name__, exc)
        return
    if not config.is_file():
        return
    try:
        referenced = deps.codex_relay_script(config)
    except (OSError, ValueError) as exc:
        # 解析不出路径 ≠ 没装。**不许静默**：那是用户装了但装歪了，
        # 而他看到的症状同样是"Codex 那边什么都不弹"。
        host.logger.warning(
            "Codex 的 hooks 配置（{}）解析不出中继脚本路径（{}）：{}。"
            "同桌猫对 Codex 的审批不会生效", config, type(exc).__name__, exc)
        return
    if referenced is None:
        host.logger.info(
            "Codex 的 hooks 配置（{}）里没有同桌猫的审批中继，跳过", config)
        return
    sources = [(host.plugin_dir / name, referenced.with_name(name))
               for name in (deps.codex_relay_script_name, deps.cc_relay_script_name)]
    for source, _target in sources:
        if not source.is_file():
            host.logger.error(
                "Codex 审批中继的源码不在插件目录里（{}），无法同步", source)
            return
    try:
        for source, target in sources:
            stale = not deps.relay_matches(source, target)
            ok, why = deps.sync_relay(source, target)
            if not ok:
                host.logger.error(
                    "Codex 审批中继副本写不进 {}：{}。Codex 的审批请求会全部落空",
                    target, why)
                return
            if stale:
                host.logger.warning(
                    "Codex 审批中继副本（{}）与插件里的版本不一致，已自动重写。"
                    "codex 的 hook 指向的就是它，所以下一次审批起就用上新版",
                    target)
    except OSError as exc:
        host.logger.error(
            "同步 Codex 审批中继失败（{}）：{}", type(exc).__name__, exc)
        return
