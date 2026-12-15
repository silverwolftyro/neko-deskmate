"""Generic sidecar event intake: strict schema and display-only title metadata."""
from __future__ import annotations

import json

import pytest
from plugin.plugins.agent_deskmate.agent_event import parse_agent_event


def _payload(**updates):
    payload = {
        "schema_version": 1, "agent": "dsh", "session": "s1",
        "event": "tool_use", "event_id": "evt-1",
        "timestamp": "2026-12-13T05:30:00Z", "workspace": r"C:\work\alpha",
        "tool": "bash", "tool_use_id": "call-1",
    }
    payload.update(updates)
    return payload


def test_sidecar_event_projects_to_safe_unified_event() -> None:
    event = parse_agent_event(_payload())
    assert event.agent == "dsh" and event.session == "s1"
    assert event.event_id == "agent-event:dsh:evt-1"
    assert event.command is None
    assert event.summary == "工具被调用"


def test_session_title_is_bounded_display_only_metadata() -> None:
    event = parse_agent_event(_payload(
        event="session_title", event_id="title-1", tool=None, tool_use_id=None,
        session_title="DSH 评审任务卡片标题建议",
    ))
    assert event.event == "session_title"
    assert event.session_title == "DSH 评审任务卡片标题建议"
    assert "session_title" not in event.model_dump()
    assert "DSH 评审任务卡片标题建议" not in json.dumps(event.model_dump())


def test_session_title_rejects_control_characters_and_overlong_values() -> None:
    with pytest.raises(ValueError):
        parse_agent_event(_payload(
            event="session_title", event_id="title-1", tool=None,
            tool_use_id=None, session_title="bad\ntitle",
        ))
    with pytest.raises(ValueError):
        parse_agent_event(_payload(
            event="session_title", event_id="title-1", tool=None,
            tool_use_id=None, session_title="x" * 121,
        ))


@pytest.mark.parametrize("field", [
    "command", "summary", "output", "plan", "title", "content", "arguments",
])
def test_sidecar_cannot_send_content_fields(field: str) -> None:
    with pytest.raises(ValueError):
        parse_agent_event(_payload(**{field: "CANARY"}))


def test_sidecar_event_id_and_agent_are_bounded() -> None:
    with pytest.raises(ValueError):
        parse_agent_event(_payload(agent="../../bad"))
    with pytest.raises(ValueError):
        parse_agent_event(_payload(event_id="x" * 161))


def test_tool_result_can_finalize_a_safe_test_fact() -> None:
    start = parse_agent_event(_payload(project_facts={
        "test_start": {"framework": "pytest", "started_at": 1000.0},
    }))
    result = parse_agent_event(_payload(
        event="tool_result", event_id="evt-2", is_error=False, status_code=0,
        tool=None,
    ))
    assert start.project_facts is not None
    assert start.project_facts.test_start is not None
    assert result.project_facts is None
    assert "CANARY" not in json.dumps(result.model_dump())


def test_http_intake_requires_token_and_never_creates_approval() -> None:
    import socket
    import urllib.error
    import urllib.request

    from plugin.plugins.agent_deskmate.approval import ApprovalGateway

    class _Logger:
        def info(self, *_args): pass
        def warning(self, *_args): pass
        def error(self, *_args): pass

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    seen = []
    gateway = ApprovalGateway(
        _Logger(), port=port, relay_token="test-token",
        agent_event_handler=seen.append,
    )
    try:
        assert gateway.start()
        url = f"http://127.0.0.1:{port}/hook/agent-event"
        payload = _payload()
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Deskmate-Token": "test-token"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            assert response.status == 200
        assert len(seen) == 1 and seen[0].agent == "dsh"
        assert gateway.undecided_count() == 0

        unauth = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(unauth, timeout=3)
        assert exc.value.code == 403

        invalid = urllib.request.Request(
            url, data=json.dumps(_payload(command="CANARY")).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Deskmate-Token": "test-token"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(invalid, timeout=3)
        assert exc.value.code == 400
    finally:
        gateway.stop()


def test_http_intake_reports_backpressure_and_unavailable() -> None:
    import socket
    import urllib.error
    import urllib.request

    from plugin.plugins.agent_deskmate.approval import ApprovalGateway

    class _Logger:
        def info(self, *_args): pass
        def warning(self, *_args): pass
        def error(self, *_args): pass

    def _post(port: int) -> int:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/hook/agent-event",
            data=json.dumps(_payload()).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Deskmate-Token": "test-token"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    gateway = ApprovalGateway(
        _Logger(), port=port, relay_token="test-token",
        agent_event_handler=lambda _event: False,
    )
    try:
        assert gateway.start()
        assert _post(port) == 429
        gateway._agent_event_handler = None
        assert _post(port) == 503
        assert gateway.undecided_count() == 0
    finally:
        gateway.stop()


def test_turn_start_is_a_content_free_new_task_signal() -> None:
    event = parse_agent_event(_payload(
        event="turn_start", event_id="evt-start", tool=None, tool_use_id=None,
    ))
    assert event.event == "turn_start"
    assert event.summary == "用户发起新任务"
    assert "prompt" not in event.model_dump()
    assert "content" not in event.model_dump()
