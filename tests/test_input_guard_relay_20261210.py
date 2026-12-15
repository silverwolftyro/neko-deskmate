"""Transport-only relay: no local semantics, decisions, notices or spooling."""

from __future__ import annotations

import importlib
import io
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

_PLUGIN_ROOT = str(Path(__file__).resolve().parent.parent)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)

_relay = importlib.import_module("input_guard_relay")
_approval = importlib.import_module("plugin.plugins.agent_deskmate.approval")

BASE_PAYLOAD = {
    "hook_event_name": "PreToolUse",
    "session_id": "s1",
    "tool_name": "Bash",
    "tool_input": {"command": "echo hello"},
    "agent": "claude-code",
    "turn": "t1",
    "tool_use_id": "tu-1",
    "cwd": "/workspace/project",
}


class _Server:
    def __init__(self, *, health: Any = None, reply: Any = None,
                 delay: float = 0.0) -> None:
        self.health = health if health is not None else {
            "ok": True, "service": _relay.HEALTH_SERVICE,
        }
        self.reply = reply
        self.delay = delay
        self.gets: list[tuple[str, dict[str, str]]] = []
        self.posts: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def serve(self) -> tuple[ThreadingHTTPServer, int]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args) -> None:
                return

            def _send(self, payload: Any, status: int = 200) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                outer.gets.append((self.path, dict(self.headers)))
                if self.headers.get(_relay.TOKEN_HEADER) != "test-token":
                    self._send({"ok": False}, 403)
                    return
                self._send(outer.health)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length))
                outer.posts.append((self.path, dict(self.headers), payload))
                if outer.delay:
                    import time
                    time.sleep(outer.delay)
                self._send(outer.reply if outer.reply is not None else {})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd = server
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return self, server.server_address[1]

    def close(self, _server: ThreadingHTTPServer | None = None) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.mark.parametrize("event,path", [
    ("PreToolUse", _relay.INPUT_PRE_PATH),
    ("PreSkillShellCommand", _relay.INPUT_SKILL_PATH),
    ("PostToolUse", _relay.INPUT_POST_PATH),
    ("PostToolUseFailure", _relay.INPUT_POST_PATH),
    ("UserPromptSubmit", _relay.INPUT_PROMPT_PATH),
])
def test_every_allowed_event_is_forwarded_without_local_classification(
        event: str, path: str) -> None:
    server, port = _Server().serve()
    try:
        payload = dict(BASE_PAYLOAD, hook_event_name=event, prompt="请点击按钮")
        assert _relay._route(str(port), "test-token", payload) == {}
        assert [item[0] for item in server.posts] == [path]
        forwarded = server.posts[0][2]
        assert forwarded["hook_event_name"] == event
        assert forwarded["session_id"] == "s1"
        assert forwarded["tool_use_id"] == "tu-1"
        assert forwarded["agent"] == "claude-code"
        assert forwarded["cwd"] == "/workspace/project"
        assert "tool_response" not in forwarded
        if event != "UserPromptSubmit":
            assert "prompt" not in forwarded
    finally:
        server.close(server)


@pytest.mark.parametrize("command", [
    "echo hello", "xdotool key ctrl+c", "Get-Process | Select-Object Name",
])
def test_local_command_semantics_never_change_forwarding(command: str) -> None:
    server, port = _Server().serve()
    try:
        payload = dict(BASE_PAYLOAD, tool_input={"command": command})
        assert _relay._route(str(port), "test-token", payload) == {}
        assert len(server.posts) == 1
        assert server.posts[0][2]["tool_input"] == {"command": command}
    finally:
        server.close(server)


@pytest.mark.parametrize("health", [
    {"ok": True, "service": "another-service"},
    {"ok": False, "service": _relay.HEALTH_SERVICE},
    "invalid",
])
def test_untrusted_health_endpoint_is_silent(health: Any) -> None:
    server, port = _Server(health=health).serve()
    try:
        assert _relay._route(str(port), "test-token", BASE_PAYLOAD) == {}
        assert server.posts == []
    finally:
        server.close(server)


def test_missing_token_and_wrong_token_never_post() -> None:
    server, port = _Server().serve()
    try:
        assert _relay._route(str(port), "", BASE_PAYLOAD) == {}
        assert _relay._route(str(port), "wrong-token", BASE_PAYLOAD) == {}
        assert server.posts == []
    finally:
        server.close(server)


@pytest.mark.parametrize("reply", [
    {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                            "permissionDecision": "deny"}},
    {"systemMessage": "插件拒绝"},
    "invalid-json-shape",
])
def test_plugin_response_can_never_become_a_hook_decision(reply: Any) -> None:
    server, port = _Server(reply=reply).serve()
    try:
        assert _relay._route(str(port), "test-token", BASE_PAYLOAD) == {}
    finally:
        server.close(server)


def test_unknown_event_is_ignored_without_health_request() -> None:
    server, port = _Server().serve()
    try:
        assert _relay._route(str(port), "test-token", {
            "hook_event_name": "SessionEnd",
        }) == {}
        assert server.gets == []
        assert server.posts == []
    finally:
        server.close(server)


def test_relay_has_no_detector_decision_or_alert_surface() -> None:
    for name in (
        "detect_input_control", "prompt_mentions_input_control", "_fallback_deny",
        "_valid_pre_response", "_report_local_denial", "append_spool",
    ):
        assert not hasattr(_relay, name)


def test_selfcheck_confirms_transport_only_contract() -> None:
    emitted: list[dict] = []
    with patch.object(_relay, "_emit", emitted.append):
        assert _relay.main(["--selfcheck"]) == 0
    assert emitted == [{"ok": True, "script": _relay.__file__,
                        "transport_only": True}]


@pytest.mark.parametrize("body", [
    b"not-json", b"[]", b'{"hook_event_name":"PreToolUse"',
])
def test_main_malformed_input_always_emits_empty_object(body: bytes) -> None:
    emitted: list[dict] = []
    stdin = SimpleNamespace(buffer=io.BytesIO(body))
    with patch.object(_relay.sys, "stdin", stdin), \
            patch.object(_relay, "_emit", emitted.append), \
            patch.object(_relay, "_route") as route:
        assert _relay.main(["48921"]) == 0
    route.assert_not_called()
    assert emitted == [{}]


def test_main_forwards_valid_input_and_ignores_route_exception() -> None:
    emitted: list[dict] = []
    stdin = SimpleNamespace(buffer=io.BytesIO(json.dumps(BASE_PAYLOAD).encode()))
    with patch.object(_relay.sys, "stdin", stdin), \
            patch.object(_relay, "_emit", emitted.append), \
            patch.object(_relay, "_route", side_effect=OSError("offline")):
        assert _relay.main(["48921"]) == 0
    assert emitted == [{}]


def test_constants_match_gateway_and_hook_failure_is_nonblocking() -> None:
    assert _relay.INPUT_PRE_PATH == _approval.INPUT_PRE_PATH
    assert _relay.INPUT_SKILL_PATH == _approval.INPUT_SKILL_PATH
    assert _relay.PRE_TIMEOUT == 3.0
