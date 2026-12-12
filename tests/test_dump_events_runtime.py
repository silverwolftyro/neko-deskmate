"""Recent event export runtime: count bounds, source reads, and tail merge."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from plugin.plugins.agent_deskmate.dump_events_runtime import DumpEventsDeps, dump_events


class _Logger:
    def info(self, *_args, **_kwargs) -> None:
        pass


class _Host:
    def __init__(self, projects: Path, db: Path) -> None:
        self.projects = projects
        self.db = db
        self.logger = _Logger()
        self.calls: list[tuple[str, int]] = []

    async def _plugin_config(self) -> dict[str, object]:
        return {
            "claude_projects_dir": str(self.projects),
            "cc_switch_db": str(self.db),
        }

    def _recent_transcript_events(self, _path: Path, count: int):
        self.calls.append(("transcript", count))
        return [SimpleNamespace(model_dump=lambda i=i: {"id": f"t{i}"})
                for i in range(count)]

    def _recent_gateway_events(self, _path: Path, count: int):
        self.calls.append(("gateway", count))
        return [SimpleNamespace(model_dump=lambda i=i: {"id": f"g{i}"})
                for i in range(count)]


def _deps() -> DumpEventsDeps:
    return DumpEventsDeps(
        watch_section=lambda config: config,
        expand=lambda value: Path(value) if value else None,
        asyncio=asyncio,
        dump_events_reply=lambda **payload: payload,
    )


def test_count_is_clamped_to_one(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    projects.mkdir()
    db = tmp_path / "gateway.db"
    db.write_bytes(b"")
    host = _Host(projects, db)
    result = asyncio.run(dump_events(host, 0, _deps()))
    assert host.calls == [("transcript", 1), ("gateway", 1)]
    assert result["count"] == 1


def test_count_is_clamped_to_one_hundred(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    projects.mkdir()
    db = tmp_path / "gateway.db"
    db.write_bytes(b"")
    host = _Host(projects, db)
    result = asyncio.run(dump_events(host, 1000, _deps()))
    assert host.calls == [("transcript", 100), ("gateway", 100)]
    assert result["count"] == 100


def test_events_are_merged_before_tail_trimming(tmp_path: Path) -> None:
    projects = tmp_path / "projects"
    projects.mkdir()
    db = tmp_path / "gateway.db"
    db.write_bytes(b"")
    host = _Host(projects, db)
    result = asyncio.run(dump_events(host, 2, _deps()))
    assert [event["id"] for event in result["events"]] == ["g0", "g1"]
