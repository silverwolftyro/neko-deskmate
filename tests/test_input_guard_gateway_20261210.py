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


def _wait_for_pending(store: InputControlStore) -> dict:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        rows = store.snapshot()
        if rows:
            return rows[0]
        time.sleep(0.01)
    raise AssertionError("real gateway did not create a pending input incident")


def test_real_gateway_pre_authorize_allow_and_durable_audit(tmp_path: Path) -> None:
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
        incident = _wait_for_pending(store)
        assert guard.authorize_once(
            incident["incident_id"], expected_digest=incident["input_digest"]
        ) == "resolved", incident["state"]
        thread.join(timeout=10)
        assert not thread.is_alive()
        assert errors == []
        assert result[0]["hookSpecificOutput"]["permissionDecision"] == "allow"
        rows = gateway.audit_rows()
        assert [row["decision"] for row in rows] == ["allow", None]
        disk = audit_path.read_text(encoding="utf-8")
        assert len(disk.splitlines()) == 2
        assert "computer__click" not in disk
        assert incident["input_digest"] not in disk
    finally:
        gateway.stop()
        thread.join(timeout=1)


def test_real_gateway_audit_failure_denies_without_false_memory_record(tmp_path: Path) -> None:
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
    assert result[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "审计不可用" in result[0]["hookSpecificOutput"]["permissionDecisionReason"]
    assert gateway.audit_rows() == []
