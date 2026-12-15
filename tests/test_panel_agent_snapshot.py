"""Panel Agent snapshot: filtering, app-type isolation, and failure fallback."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from plugin.plugins.agent_deskmate.panel_agent_snapshot import (
    PanelAgentSnapshotDeps,
    panel_agent_snapshot,
)


class _Logger:
    def warning(self, *_args, **_kwargs) -> None:
        pass


class _Host:
    def __init__(self) -> None:
        self.logger = _Logger()


def _probe(probe_id: str, reported: bool = True, app_type: str | None = None):
    return SimpleNamespace(
        id=probe_id,
        reported=reported,
        gateway_app_type=app_type,
        as_dict=lambda: {"id": probe_id},
    )


def _row(row_id: str):
    return SimpleNamespace(as_dict=lambda: {"id": row_id})


def _deps(probes, *, transcript=None, gateway=None):
    return PanelAgentSnapshotDeps(
        path_type=Path,
        os=os,
        watch_section=lambda config: config,
        expand=lambda value: Path(value) if value else None,
        gateway_app_types=lambda _db: {"claude": 1, "codex": 2},
        discover_agents=lambda _home, gateway: probes,
        glance_transcript_sessions=transcript or (lambda *_args, **_kwargs: []),
        glance_gateway_sessions=gateway or (lambda *_args, **_kwargs: []),
    )


def test_reported_filter_and_gateway_app_type_are_preserved(tmp_path: Path) -> None:
    calls = []

    def transcript(path, *, agent):
        calls.append(("transcript", path, agent))
        return [_row("t1")]

    def gateway(db, *, agent, app_type):
        calls.append(("gateway", db, agent, app_type))
        return [_row("g1")]

    deps = _deps(
        [_probe("claude"), _probe("codex", app_type="codex"), _probe("hidden", reported=False)],
        transcript=transcript,
        gateway=gateway,
    )
    agents, sessions = panel_agent_snapshot(
        _Host(),
        {"cc_switch_db": str(tmp_path / "gateway.db")},
        deps,
    )
    assert [agent["id"] for agent in agents] == ["claude", "codex"]
    assert sessions == {"claude": [{"id": "t1"}], "codex": [{"id": "g1"}]}
    assert calls[0] == ("transcript", Path.home() / ".claude" / "projects", "claude")
    assert calls[1] == ("gateway", tmp_path / "gateway.db", "codex", "codex")


def test_single_agent_failure_does_not_erase_other_sessions(tmp_path: Path) -> None:
    def gateway(*_args, **_kwargs):
        raise OSError("locked")

    deps = _deps(
        [_probe("claude"), _probe("codex", app_type="codex")],
        transcript=lambda *_args, **_kwargs: [_row("t1")],
        gateway=gateway,
    )
    _agents, sessions = panel_agent_snapshot(
        _Host(), {"cc_switch_db": str(tmp_path / "gateway.db")}, deps,
    )
    assert sessions == {"claude": [{"id": "t1"}], "codex": []}


def test_discovery_failure_returns_empty_snapshot() -> None:
    def discover(*_args, **_kwargs):
        raise OSError("denied")

    deps = _deps([])
    deps = replace(deps, discover_agents=discover)
    assert panel_agent_snapshot(_Host(), {}, deps) == ([], {})
