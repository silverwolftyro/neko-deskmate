"""A2351：卡片凭据与 async 入口不阻塞事件循环。"""

from __future__ import annotations

import asyncio
import importlib
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from plugin.plugins.agent_deskmate import AgentDeskmatePlugin
from plugin.sdk.plugin import Err, Ok

plugin_module = importlib.import_module("plugin.plugins.agent_deskmate")


class _Logger:
    def info(self, *_):
        pass

    def warning(self, *_):
        pass

    def error(self, *_):
        pass


class _Approval:
    def __init__(self) -> None:
        self.port = 48921
        self.resolved: list[tuple[str, str]] = []
        self.rules: list[tuple[str, str]] = []

    def resolve(self, request_id: str, decision: str, **_):
        self.resolved.append((request_id, decision))
        return "resolved"

    def grant_rule(self, request_id: str, scope: str):
        self.rules.append((request_id, scope))

    def stats(self):
        return {"running": 0}

    def authorization_snapshot(self):
        return {"text": "", "headline": ""}


def _host(tmp_path: Path) -> AgentDeskmatePlugin:
    host = AgentDeskmatePlugin.__new__(AgentDeskmatePlugin)
    host.ctx = SimpleNamespace(
        config_path=tmp_path / "plugin.toml",
        call_chain=SimpleNamespace(origin=SimpleNamespace(kind="ui_action")),
    )
    host.logger = _Logger()
    host._approval = _Approval()
    host.data_path = lambda *parts: tmp_path.joinpath(*parts)
    return host


def test_approval_decide_without_card_id_never_resolves_or_grants(
        tmp_path: Path) -> None:
    host = _host(tmp_path)
    result = asyncio.run(host.approval_decide("r1", "allow", {}))
    assert isinstance(result, Err), result
    assert host._approval.resolved == []
    assert host._approval.rules == []


def test_approval_decide_with_card_id_keeps_the_valid_path(tmp_path: Path) -> None:
    host = _host(tmp_path)
    result = asyncio.run(host.approval_decide(
        "r1", "allow", {"card_id": "card-1"}, scope="always"))
    assert isinstance(result, Ok), result
    assert host._approval.resolved == [("r1", "allow")]
    assert host._approval.rules == [("r1", "always")]


def test_hook_install_offloads_blocking_selfcheck(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = _host(tmp_path)
    started = threading.Event()
    release = threading.Event()
    thread_ids: list[int] = []

    def slow_install(*_args, **_kwargs):
        thread_ids.append(threading.get_ident())
        started.set()
        release.wait(0.5)
        return {"ok": True, "settings_file": "settings.json", "command": "cmd"}

    monkeypatch.setattr(plugin_module, "install_hook", slow_install)

    async def scenario():
        task = asyncio.create_task(host.hook_install(
            confirm=True, user_initiated=True))
        assert await asyncio.to_thread(started.wait, 1)
        # 自检仍在线程里等的时候，事件循环必须继续往下走。
        await asyncio.sleep(0)
        assert task.done() is False
        release.set()
        return await task

    result = asyncio.run(scenario())
    assert isinstance(result, Ok), result
    assert thread_ids and thread_ids[0] != threading.get_ident()


def test_status_offloads_git_fingerprint(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = _host(tmp_path)
    host._started_at = None
    host._adapter_status = lambda: {}
    host._hook_status = lambda: {}
    host._model_status = lambda: {}
    started = threading.Event()
    release = threading.Event()

    def slow_fingerprint(_root):
        started.set()
        release.wait(0.5)
        return "test-build"

    monkeypatch.setattr(plugin_module, "code_fingerprint", slow_fingerprint)

    async def scenario():
        task = asyncio.create_task(host.status())
        assert await asyncio.to_thread(started.wait, 1)
        await asyncio.sleep(0)
        assert task.done() is False
        release.set()
        return await task

    result = asyncio.run(scenario())
    assert result.build == "test-build"
