"""Panel Agent and session metadata snapshot.

The plugin entry point resolves path, configuration, discovery, and session helpers
per call.  This function only discovers local Agents and enumerates session
metadata; it never advances observation watermarks, writes tracker state, reads
transcript content, or touches credential tables.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class PanelAgentSnapshotDeps:
    """Entry-point globals resolved once per panel Agent snapshot."""

    path_type: Callable[[Any], Any]
    os: Any
    watch_section: Callable[[dict[str, Any]], dict[str, Any]]
    expand: Callable[[Any], Any]
    gateway_app_types: Callable[[Any], dict[str, int]]
    discover_agents: Callable[..., Any]
    glance_transcript_sessions: Callable[..., Any]
    glance_gateway_sessions: Callable[..., Any]


def panel_agent_snapshot(host: Any, config: dict[str, Any], deps: PanelAgentSnapshotDeps) -> tuple[list[dict[str, object]], dict[str, list[dict[str, object]]]]:
    """同步扫描本机 Agent 与会话元数据；只读，但可能碰慢盘/SQLite 锁。"""
    agents: list[dict[str, object]] = []
    agent_sessions: dict[str, list[dict[str, object]]] = {}
    try:
        home = deps.path_type(deps.os.path.expanduser("~"))
        watch_cfg = deps.watch_section(config)
        # 网关库路径与观测循环**读同一份配置**，不另猜默认值——
        # 两边路径不一致时，面板会盘出一个观测循环根本没在读的库。
        gateway_db = deps.expand(watch_cfg.get("cc_switch_db"))
        projects_dir = deps.expand(watch_cfg.get("claude_projects_dir")) or (
            home / ".claude" / "projects")

        # 网关索引：给了它，网关侧 Agent 的状态才由事实决定
        # （dsh/opencode/copilot 都在网关里有账，不给就一律降成 conditional）。
        gateway_index: dict[str, int] = {}
        if gateway_db is not None:
            try:
                gateway_index = deps.gateway_app_types(gateway_db)
            except Exception as exc:
                host.logger.warning(
                    "面板读网关 app_type 失败：{}", type(exc).__name__)
                gateway_index = {}

        probes = deps.discover_agents(home, gateway=gateway_index)
        agents = [probe.as_dict() for probe in probes if probe.reported]

        # 按 agent 盘会话。网关是共表，**必须按 app_type 过滤**，
        # 否则给 Codex 盘出来排第一的是 Claude Code 的会话
        # （实测本机：Claude 706 次 vs Codex 3 次）。
        for probe in probes:
            if not probe.reported:
                continue
            try:
                if probe.id == "claude":
                    rows = deps.glance_transcript_sessions(
                        projects_dir, agent="claude")
                elif probe.gateway_app_type and gateway_db is not None:
                    rows = deps.glance_gateway_sessions(
                        gateway_db, agent=probe.id,
                        app_type=probe.gateway_app_type)
                else:
                    rows = []
            except Exception as exc:
                host.logger.warning(
                    "面板盘 {} 的会话失败：{}", probe.id, type(exc).__name__)
                rows = []
            agent_sessions[probe.id] = [r.as_dict() for r in rows]
    except Exception as exc:  # 面板不该因为发现失败就整个打不开
        host.logger.warning("面板取本机 Agent 清单失败：{}", type(exc).__name__)
        agents = []
        agent_sessions = {}
    return agents, agent_sessions
