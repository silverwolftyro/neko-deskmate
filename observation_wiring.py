"""Observation source and broadcaster assembly.

The plugin entry point resolves all patch seams per call and passes them through
``WatcherDeps``.  This module owns assembly order and per-source degradation only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class WatcherDeps:
    """Entry-point globals resolved once per watcher assembly call."""

    watch_section: Callable[[dict[str, Any]], dict[str, Any]]
    expand: Callable[[Any], Any]
    observed_data_path: Callable[[str], Any]
    to_number: Callable[[Any, float], float]
    to_bool: Callable[[Any, bool], bool]
    approval_section: Callable[[dict[str, Any]], dict[str, Any]]
    claude_code_adapter: Callable[[Any], Any]
    gateway_adapter: Callable[[Any], Any]
    gateway_read_error: type[BaseException]
    codex_adapter: Callable[..., Any]
    opencode_adapter: Callable[..., Any]
    opencode_read_error: type[BaseException]
    broadcaster: Callable[..., Any]
    coalescer: Callable[..., Any]
    source: str


def ensure_watchers(host: Any, config: dict[str, Any], deps: WatcherDeps) -> Any | None:
    """按配置建适配器与播报器；无本地源时仍保留外部事件入口。"""
    if host._broadcaster is not None:
        return host._broadcaster

    section = deps.watch_section(config)
    projects_dir = deps.expand(section.get("claude_projects_dir"))
    db_path = deps.expand(section.get("cc_switch_db"))
    # Codex 的 rollout 根目录。**配了就用配的；没配就自己去发现。**
    #
    # 2026-11-30 改（用户反馈）：「他们不可能为此翻我自己都不知道的地方的」。
    # 原口径是"没有配置就没有适配器、要开的人自己加一行"——那要求用户
    # 先知道 `~/.codex/sessions` 在哪，而这个知识不该是门槛。
    #
    # 现在走发现层（`adapters/discovery.py` 的登记表）：**面板和装配用
    # 同一份表**，不会再出现"面板说看得见、装配说没配"。
    #
    # 当初反对兜底的两条理由，逐条再看：
    # ① "会让用户没想开 codex 的机器上多一个源"——不存在了，
    #    `observed_data_path` 有**存在性门槛**，目录不在就返回 None；
    # ② "测试会意外读到开发者的真数据"——那是测试隔离问题，
    #    现在测试显式传 home（见 tests/test_discovery.py），
    #    不再靠"代码不兜底"来间接实现隔离。
    codex_dir = deps.expand(section.get("codex_sessions_dir"))             or deps.observed_data_path("codex")
    transcript_ok = projects_dir is not None and projects_dir.is_dir()
    gateway_ok = db_path is not None and db_path.is_file()
    # **Codex 不算"两个观测源"之一**：它 absent 不代表插件没东西可看，
    # 所以不参与下面那个"两个都不可用就跳过"的判断——只在真配了时才建。
    codex_ok = codex_dir is not None and codex_dir.is_dir()
    # opencode 的本地 SQLite。与 codex 同口径：配了用配的，没配自己发现
    # （发现层有存在性门槛，没装就什么都不建）。
    opencode_db = deps.expand(section.get("opencode_db"))             or deps.observed_data_path("opencode")
    opencode_ok = opencode_db is not None and opencode_db.is_file()
    if not transcript_ok and not gateway_ok and not codex_ok and not opencode_ok:
        # DSH/OpenCode 等 sidecar 只走 POST /hook/agent-event。
        # 没有本地转录/数据库不代表没有观测源：这里必须继续建 broadcaster，
        # 否则 HTTP 入口返回 200 后，watch tick 会在 drain 前提前返回。
        host.logger.info(
            "本地观测源均不可用（transcript={} gateway={} codex={} opencode={}），"
            "外部 Agent 事件入口保持可用",
            projects_dir or "未配置", db_path or "未配置",
            codex_dir or "未配置", opencode_db or "未配置",
        )
        # 一个都配不了也要记状态：否则 status 永远显示"未启动"，
        # 而真实原因是没配路径（B6）。
        host._source_state["claude_code_transcript"] = (
            "path_missing" if projects_dir is not None else "unconfigured")
        host._source_state["gateway_metadata"] = (
            "path_missing" if db_path is not None else "unconfigured")
        host._source_state["codex_rollout"] = (
            "path_missing" if codex_dir is not None else "unconfigured")
        host._source_state["opencode_db"] = (
            "path_missing" if opencode_db is not None else "unconfigured")

    coalesce_seconds = deps.to_number(config.get("coalesce_seconds"), 60.0)
    # 路径配了但不存在时同样不建适配器——建了也只会 poll 出空，还误导日志。
    # **每一源各自记一份真实状态**（B6）：老实现 status 里写死 "ready"，
    # 用户看到 ready 就以为删除播报一定在，而适配器可能从没建起来。
    # 假状态比没有状态更糟——它让排查从正确的方向开始错起。
    host._transcript_adapter = deps.claude_code_adapter(projects_dir) if transcript_ok else None
    host._source_state["claude_code_transcript"] = (
        "ready" if transcript_ok else
        ("path_missing" if projects_dir is not None else "unconfigured"))
    # B4：网关适配器**单独兜**。它的构造就要读库（取当前 rowid 水位），
    # 库被锁 / 表被改名 / WAL 缺 -shm 都会在这里抛。
    # 老实现没有这一层：GatewayAdapter 一抛，_ensure_watchers 整轮失败，
    # 转录适配器永远建不起来——**网关坏了，删了什么都不播**。
    host._gateway_adapter = None
    host._source_state["gateway_metadata"] = (
        "ready" if gateway_ok else
        ("path_missing" if db_path is not None else "unconfigured"))
    if gateway_ok:
        try:
            host._gateway_adapter = deps.gateway_adapter(db_path)
        except deps.gateway_read_error as exc:
            host._source_state["gateway_metadata"] = "init_failed"
            host.logger.warning(
                "网关观测源建不起来（{}），本轮起只有转录生效：{}",
                type(exc).__name__, exc)
    # D 批：Codex 的 rollout tail。**第三源，单独兜**——和网关同一个理由：
    # 它建不起来不该让另两个源也塌。absent 是常态（本机没装 codex），
    # 所以只在真配了且目录存在时才建，否则记 unconfigured 但不告警。
    host._codex_adapter = None
    host._source_state["codex_rollout"] = (
        "ready" if codex_ok else
        ("path_missing" if codex_dir is not None else "unconfigured"))
    if codex_ok:
        try:
            host._codex_adapter = deps.codex_adapter(codex_dir, logger=host.logger)
        except OSError as exc:
            host._source_state["codex_rollout"] = "init_failed"
            host.logger.warning(
                "Codex 观测源建不起来（{}），本轮起只有转录与网关生效：{}",
                type(exc).__name__, exc)
    # opencode 的本地 SQLite。**第四源，单独兜**——和网关同一个理由：
    # 它建不起来不该让另三个源也塌。构造就要读库（取 rowid 水位 + 判版本），
    # 库被锁 / 表被改名 / 读撕裂都在这里抛。
    host._opencode_adapter = None
    host._source_state["opencode_db"] = (
        "ready" if opencode_ok else
        ("path_missing" if opencode_db is not None else "unconfigured"))
    if opencode_ok:
        try:
            host._opencode_adapter = deps.opencode_adapter(
                opencode_db, logger=host.logger)
        except deps.opencode_read_error as exc:
            host._source_state["opencode_db"] = "init_failed"
            host.logger.warning(
                "opencode 观测源建不起来（{}），本轮起只有前三个源生效：{}",
                type(exc).__name__, exc)
    host._broadcaster = deps.broadcaster(
        host.push_message, host.logger, source=deps.source,
        coalescer=deps.coalescer(window_seconds=coalesce_seconds),
        log_commands=deps.to_bool(config.get("log_commands"), False),
        # 「让猫娘一说」。默认关——见 Broadcaster.__init__ 的理由。
        speak=deps.to_bool(deps.approval_section(config).get("broadcast_speak"), False),
        detail_card_resolver=host._detail_card_for_hit,
    )
    host.logger.info(
        "观测适配器与外部事件入口就绪 transcript={} gateway={} codex={} opencode={} "
        "合并窗口={}s 播报方式={}",
        projects_dir, db_path, codex_dir or "未配置",
        opencode_db or "未配置", coalesce_seconds,
        "猫娘复述" if host._broadcaster.speak else "只出文字",
    )
    return host._broadcaster
