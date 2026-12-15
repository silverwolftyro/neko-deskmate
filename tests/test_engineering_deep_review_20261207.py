"""2026-12-07 工程深审回归：审批卡并发、审查 worker 隔离、面板 IO 卸载。"""
from __future__ import annotations

import asyncio
import threading
from collections import deque
from types import SimpleNamespace
from typing import Any

from plugin.plugins.agent_deskmate import AgentDeskmatePlugin


class _Logger:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def _log(self, level: str, message: str, *args: object) -> None:
        self.lines.append((level, str(message).format(*args) if args else str(message)))

    def info(self, message: str, *args: object) -> None:
        self._log("info", message, *args)

    def warning(self, message: str, *args: object) -> None:
        self._log("warning", message, *args)

    def error(self, message: str, *args: object) -> None:
        self._log("error", message, *args)


class _Approval:
    def __init__(self, pending: list[Any]) -> None:
        self.pending = pending

    def take_new(self) -> list[Any]:
        got, self.pending = self.pending, []
        return got

    def settle_pending_cards(self) -> list[Any]:
        return []

    def take_auto_allowed(self) -> list[Any]:
        return []


def _pending(request_id: str) -> Any:
    return SimpleNamespace(request=SimpleNamespace(request_id=request_id))


def test_approval_tick_does_not_serialize_slow_card_advice() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host._approval = _Approval([_pending("a"), _pending("b")])
    host.logger = _Logger()
    host._last_auto_allow_notice_at = 0.0
    started: list[str] = []
    both_started = asyncio.Event()
    release = asyncio.Event()

    async def create(pending: Any) -> None:
        started.append(pending.request.request_id)
        if len(started) == 2:
            both_started.set()
        await release.wait()

    async def sync(*_args: Any, **_kwargs: Any) -> None:
        return None

    host._create_approval_card = create
    host._sync_waiting_view = sync

    async def run() -> None:
        task = asyncio.create_task(host.approval_tick())
        await asyncio.wait_for(both_started.wait(), timeout=1)
        assert sorted(started) == ["a", "b"]
        release.set()
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(run())


def test_one_card_failure_does_not_abort_the_other() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host._approval = _Approval([_pending("bad"), _pending("good")])
    host.logger = _Logger()
    host._last_auto_allow_notice_at = 0.0
    good_created = asyncio.Event()

    async def create(pending: Any) -> None:
        if pending.request.request_id == "bad":
            raise RuntimeError("boom")
        good_created.set()

    async def sync(*_args: Any, **_kwargs: Any) -> None:
        return None

    host._create_approval_card = create
    host._sync_waiting_view = sync

    async def run() -> None:
        await asyncio.wait_for(host.approval_tick(), timeout=1)
        assert good_created.is_set()

    asyncio.run(run())
    assert any("bad" in line for _level, line in host.logger.lines)


class _Pool:
    def __init__(self) -> None:
        self.calls = 0

    def submit(self, _fn: Any, *_args: Any) -> Any:
        self.calls += 1
        return SimpleNamespace(done=lambda: False)


def test_broadcast_review_uses_its_own_worker() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host.logger = _Logger()
    host._review_queue = [object()]
    host._review_future = None
    host._review_submitted = 0
    host._review_pool = _Pool()
    host._advice_pool = _Pool()
    host._run_review_batch = lambda *_args: []

    host._maybe_submit_review(object())

    assert host._review_pool.calls == 1
    assert host._advice_pool.calls == 0


def test_panel_agent_scan_runs_off_the_event_loop() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host.logger = _Logger()
    host._approval = None
    host._tracker = None
    host._review_log = deque()
    host._last_config = {}
    host._review_submitted = 0
    host._review_suppressed = 0
    host._review_failed = 0
    host._review_attempts = 0
    loop_thread = threading.get_ident()
    scan_threads: list[int] = []

    async def config() -> dict[str, Any]:
        return {}

    def scan(_config: dict[str, Any]):
        scan_threads.append(threading.get_ident())
        return [], {}

    host._plugin_config = config
    host._panel_agent_snapshot = scan
    dsh_threads: list[int] = []

    def dsh_status() -> dict[str, Any]:
        dsh_threads.append(threading.get_ident())
        return {"state": "unavailable", "detected": False}

    host._dsh_observer_status = dsh_status

    asyncio.run(host.panel_context())

    assert scan_threads and scan_threads[0] != loop_thread
    assert dsh_threads and dsh_threads[0] != loop_thread


def test_incomplete_model_response_degrades_instead_of_escaping(monkeypatch) -> None:
    import http.client

    from plugin.plugins.agent_deskmate import model_advice

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read1(self, _size: int) -> bytes:
            raise http.client.IncompleteRead(b"partial", 10)

    monkeypatch.setattr(model_advice, "open_http", lambda *_a, **_k: Response())
    advisor = model_advice.ModelAdvisor(
        enabled=True, api_key="test", base_url="https://example.invalid/v1",
        model="fake",
    )
    advice = advisor.suggest(tool_name="Bash", command="ls", cwd="", risk="notice")
    assert advice.state == model_advice.STATE_BAD_RESPONSE
    assert "IncompleteRead" in advice.detail


def test_incomplete_review_response_degrades_instead_of_escaping(monkeypatch) -> None:
    import http.client

    from plugin.plugins.agent_deskmate import auto_review

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read1(self, _size: int) -> bytes:
            raise http.client.IncompleteRead(b"partial", 10)

    monkeypatch.setattr(auto_review, "open_http", lambda *_a, **_k: Response())
    reviewer = auto_review.AutoReviewer(
        enabled=True, api_key="test", base_url="https://example.invalid/v1",
        model="fake",
    )
    review = reviewer.review(
        tool_name="Bash", command="ls", cwd="", tier="normal", facts="",
    )
    assert review.outcome == auto_review.OUTCOME_PRESENT
    assert "IncompleteRead" in review.detail


def test_review_queue_is_not_dropped_when_no_worker_exists() -> None:
    host = object.__new__(AgentDeskmatePlugin)
    host.logger = _Logger()
    host._review_queue = [object()]
    host._review_future = None
    host._review_submitted = 0
    host._review_pool = None
    host._advice_pool = None

    host._maybe_submit_review(object())

    assert len(host._review_queue) == 1
    assert host._review_submitted == 0
