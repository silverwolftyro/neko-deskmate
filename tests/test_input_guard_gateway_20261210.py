"""A2619 real ApprovalGateway + InputControlGuard wiring regressions."""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from plugin.plugins.agent_deskmate.approval import (
    INPUT_PRE_PATH,
    ApprovalGateway,
)
from plugin.plugins.agent_deskmate.input_control_guard import InputControlGuard
from plugin.plugins.agent_deskmate.input_control_store import InputControlStore


class _Logger:
    def info(self, *_args) -> None:
        pass

    def warning(self, *_args) -> None:
        pass

    def error(self, *_args) -> None:
        pass


def _payload() -> dict:
    return {
        "agent": "claude-code",
        "session_id": "s1",
        "tool_use_id": "tu-1",
        "tool_name": "computer__click",
        "tool_input": {"x": 1, "y": 2},
        "turn": "turn-1",
        "hook_event_name": "PreToolUse",
    }


def _wait_for_incident(store: InputControlStore) -> dict:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        rows = store.snapshot()
        if rows:
            return rows[0]
        time.sleep(0.01)
    raise AssertionError("real gateway did not create an input incident")


def test_real_gateway_pre_records_alert_without_blocking(tmp_path: Path) -> None:
    store = InputControlStore(tmp_path / "incidents.json")
    audit_path = tmp_path / "audit.jsonl"

    def audit(**fields):
        return gateway._record_input_control_audit(**fields)

    guard = InputControlGuard(store, timeout_seconds=5.0, audit_callback=audit)
    gateway = ApprovalGateway(
        _Logger(), port=0, audit_path=audit_path,
        relay_token="test-token", input_guard=guard,
    )
    # ApprovalGateway treats zero as a real port, so select a free candidate.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        gateway._port = sock.getsockname()[1]
    assert gateway.start()
    result: list[dict] = []
    errors: list[BaseException] = []

    def run_pre() -> None:
        request = urllib.request.Request(
            f"http://127.0.0.1:{gateway.port}{INPUT_PRE_PATH}",
            data=json.dumps(_payload()).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Deskmate-Token": "test-token"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                result.append(json.loads(response.read()))
        except BaseException as exc:  # surfaced in the test thread
            errors.append(exc)

    thread = threading.Thread(target=run_pre, daemon=True)
    thread.start()
    try:
        incident = _wait_for_incident(store)
        assert incident["state"] == "unconfirmed"
        assert incident["decision"] == "abstain"
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert errors == []
        assert result[0] == {}
        rows = gateway.audit_rows()
        assert [row["decision"] for row in rows] == ["abstain"]
        disk = audit_path.read_text(encoding="utf-8")
        assert len(disk.splitlines()) == 1
        assert "computer__click" not in disk
        assert incident["input_digest"] not in disk
    finally:
        gateway.stop()
        thread.join(timeout=1)


def test_real_gateway_audit_failure_still_does_not_block(tmp_path: Path) -> None:
    audit_path = tmp_path / "audit-is-a-directory"
    audit_path.mkdir()
    gateway = ApprovalGateway(_Logger(), port=0, audit_path=audit_path)
    store = InputControlStore(tmp_path / "incidents.json")
    guard = InputControlGuard(
        store, timeout_seconds=1.0,
        audit_callback=gateway._record_input_control_audit,
    )

    with pytest.raises(RuntimeError, match="审计写入失败"):
        gateway._record_input_control_audit(kind="input_control")
    assert gateway.audit_rows() == []

    result: list[dict] = []
    thread = threading.Thread(target=lambda: result.append(guard.pre_tool(_payload())), daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert result[0] == {}
    assert store.snapshot()[0]["state"] == "unconfirmed"
    assert store.snapshot()[0]["decision"] == "abstain"
    assert gateway.audit_rows() == []


def test_real_gateway_forwards_nonmatching_tool_to_state_without_incident(
        tmp_path: Path) -> None:
    seen: list[object] = []
    gateway = ApprovalGateway(
        _Logger(), port=0, audit_path=tmp_path / "audit.jsonl",
        relay_token="test-token", input_guard=None,
        agent_event_handler=seen.append,
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        gateway._port = sock.getsockname()[1]
    assert gateway.start()
    payload = dict(_payload(), tool_input={"command": "echo hello"})
    request = urllib.request.Request(
        f"http://127.0.0.1:{gateway.port}{INPUT_PRE_PATH}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Deskmate-Token": "test-token"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            assert json.loads(response.read()) == {}
        assert len(seen) == 1
        assert seen[0].event == "tool_use"
        assert seen[0].tool == "computer__click"
        assert "computer__click" not in seen[0].summary
    finally:
        gateway.stop()
