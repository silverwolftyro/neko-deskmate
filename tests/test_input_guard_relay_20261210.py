"""A2619 input_guard_relay fail-closed 中继单测。

覆盖：
- _alive 身份核对（服务名/token）
- _valid_pre_response 合法/非法/超长应答
- _route PreToolUse：检测器不可用/服务不可用/验证失败
- _route PreSkill：always deny
- _route PostToolUse / UserPromptSubmit：no-op 无副作用
- _read_stdin 失败留痕
- main() 入口：--selfcheck、缺端口、无效 JSON
- _fallback_deny 独立可用
- relay 与 approval.py 常量一致

全部 mock：不发送真实键鼠、不注册热键、不杀进程。

NOTE: _emit 用 os.write(1, ...) 绕过 Python stdout，测试通过 mock os.write
或检查逻辑返回值来验证，不用 capsys。
"""

from __future__ import annotations

import importlib
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

# relay 从根目录 import input_guard（standalone），需加路径
_PLUGIN_ROOT = str(
    Path(__file__).resolve().parent.parent
)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)

# CI runs Ruff with --ignore-noqa, so load path-dependent modules explicitly
# instead of placing from-imports after the sys.path mutation.
_approval = importlib.import_module("plugin.plugins.agent_deskmate.approval")
INPUT_MAX_BODY_BYTES = _approval.INPUT_MAX_BODY_BYTES
GW_INPUT_PRE_PATH = _approval.INPUT_PRE_PATH
GW_INPUT_SKILL_PATH = _approval.INPUT_SKILL_PATH

_relay = importlib.import_module("input_guard_relay")
HEALTH_PATH = _relay.HEALTH_PATH
HEALTH_SERVICE = _relay.HEALTH_SERVICE
INPUT_PRE_PATH = _relay.INPUT_PRE_PATH
INPUT_SKILL_PATH = _relay.INPUT_SKILL_PATH
MAX_BODY_BYTES = _relay.MAX_BODY_BYTES
_alive = _relay._alive
_fallback_deny = _relay._fallback_deny
_post = _relay._post
_read_stdin = _relay._read_stdin
_route = _relay._route
_valid_pre_response = _relay._valid_pre_response
main = _relay.main

BASE_PAYLOAD = {
    "hook_event_name": "PreToolUse",
    "session_id": "s1",
    "tool_name": "Bash",
    "tool_input": {"command": "xdotool key ctrl+c"},
    "agent": "claude-code",
    "turn": "t1",
    "tool_use_id": "tu-1",
}


# ── _FakeServer ────────────────────────────────────────────────────────

class _FakeServer:
    """可配置的 HTTP 假对端。"""

    def __init__(self, *, health=None, reply=None, delay=0.0, token_check=True):
        self.health = health
        self.reply = reply
        self.delay = delay
        self.token_check = token_check
        self.seen_paths: list[str] = []
        self.seen_headers: list[dict] = []
        self.seen_bodies: list[bytes] = []

    def serve(self) -> tuple[ThreadingHTTPServer, int]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None:
                return

            def _send(self, payload: Any, status: int = 200) -> None:
                body = (payload if isinstance(payload, bytes)
                        else json.dumps(payload, ensure_ascii=False).encode("utf-8"))
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                outer.seen_paths.append(self.path)
                outer.seen_headers.append(dict(self.headers))
                if outer.token_check and self.headers.get("X-Deskmate-Token") != "test-token":
                    self._send({"ok": False}, 403)
                    return
                if self.path.split("?", 1)[0] != HEALTH_PATH:
                    self._send({"ok": False}, 404)
                    return
                if outer.health is None:
                    self._send({"ok": False}, 503)
                    return
                self._send(outer.health if outer.health is not None
                           else {"ok": True, "service": HEALTH_SERVICE})

            def do_POST(self) -> None:
                outer.seen_paths.append(self.path)
                outer.seen_headers.append(dict(self.headers))
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                outer.seen_bodies.append(body)
                if outer.token_check and self.headers.get("X-Deskmate-Token") != "test-token":
                    self._send({"ok": False}, 403)
                    return
                if outer.reply is None:
                    self._send({"ok": False}, 503)
                    return
                if outer.delay:
                    import time
                    time.sleep(outer.delay)
                self._send(outer.reply)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, int(server.server_address[1])


# ── 1. _fallback_deny ────────────────────────────────────────────────────

class TestFallbackDeny:
    def test_fallback_deny_schema(self):
        r = _fallback_deny("reason")
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert r["hookSpecificOutput"]["permissionDecisionReason"] == "reason"
        assert r["continue"] is False
        assert "stopReason" in r

    def test_fallback_deny_default_reason(self):
        r = _fallback_deny()
        assert "输入防护" in r["hookSpecificOutput"]["permissionDecisionReason"]

    def test_fallback_deny_always_produces_valid_deny(self):
        """无论参数如何，输出都是合法 deny 响应。"""
        r = _fallback_deny("")
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny"
        r2 = _fallback_deny("unicode: 日本語")
        assert r2["hookSpecificOutput"]["permissionDecision"] == "deny"


# ── 2. _alive 身份核对 ──────────────────────────────────────────────────

class TestAliveIdentityCheck:
    def test_alive_with_correct_token_and_service(self):
        fake = _FakeServer(health={"ok": True, "service": HEALTH_SERVICE})
        server, port = fake.serve()
        try:
            assert _alive(str(port), "test-token") is True
        finally:
            server.shutdown()
            server.server_close()

    def test_alive_rejects_wrong_token(self):
        fake = _FakeServer(health={"ok": True, "service": HEALTH_SERVICE})
        server, port = fake.serve()
        try:
            assert _alive(str(port), "wrong-token") is False
        finally:
            server.shutdown()
            server.server_close()

    def test_alive_rejects_wrong_service_name(self):
        fake = _FakeServer(health={"ok": True, "service": "other-service"})
        server, port = fake.serve()
        try:
            assert _alive(str(port), "test-token") is False
        finally:
            server.shutdown()
            server.server_close()

    def test_alive_rejects_ok_only_health(self):
        """旧格式只有 ok，不认——防止把命令发给未升级的任意程序。"""
        fake = _FakeServer(health={"ok": True})
        server, port = fake.serve()
        try:
            assert _alive(str(port), "test-token") is False
        finally:
            server.shutdown()
            server.server_close()

    def test_alive_rejects_none_health(self):
        fake = _FakeServer(health=None)
        server, port = fake.serve()
        try:
            assert _alive(str(port), "test-token") is False
        finally:
            server.shutdown()
            server.server_close()

    def test_alive_no_forward_on_rejection(self):
        """被拒绝时根本不转发到 INPUT_PRE_PATH。"""
        fake = _FakeServer(health={"ok": True})
        server, port = fake.serve()
        try:
            _alive(str(port), "wrong-token")
        finally:
            server.shutdown()
            server.server_close()
        assert INPUT_PRE_PATH not in fake.seen_paths


# ── 3. _valid_pre_response 应答形状校验 ──────────────────────────────────

class TestValidPreResponse:
    def test_explicit_empty_response_abstains(self):
        assert _valid_pre_response({}) == {}

    def test_valid_allow_response(self):
        resp = {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
        }}
        r = _valid_pre_response(resp)
        assert r is not None
        assert r["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_valid_deny_response(self):
        resp = {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "用户拒绝",
        }}
        r = _valid_pre_response(resp)
        assert r is not None
        assert r["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_wrong_event_name_returns_none(self):
        r = _valid_pre_response({"hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "permissionDecision": "allow",
        }})
        assert r is None

    def test_non_dict_returns_none(self):
        assert _valid_pre_response("string") is None
        assert _valid_pre_response(None) is None
        assert _valid_pre_response(42) is None

    def test_missing_hook_specific_output_returns_none(self):
        assert _valid_pre_response({"decision": "allow"}) is None

    def test_decision_not_allow_or_deny_returns_none(self):
        r = _valid_pre_response({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "maybe",
        }})
        assert r is None

    def test_deny_with_stopReason_fallback(self):
        resp = {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
        }, "stopReason": "reason"}
        r = _valid_pre_response(resp)
        assert r is not None
        assert "reason" in r["hookSpecificOutput"]["permissionDecisionReason"]

    def test_extra_fields_tolerated_in_allow(self):
        resp = {"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "extra": "ignored",
        }}
        r = _valid_pre_response(resp)
        assert r is not None


# ── 4. _route PreToolUse 分支 ───────────────────────────────────────────

class TestRoutePreToolUse:
    def test_no_input_control_match_returns_empty(self):
        """无输入控制命令 → 直接放行（返回 {}）。"""
        result = _route("9999", "t", {
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "echo hello"},
        })
        assert result == {}

    def test_detector_unavailable_denies(self):
        """检测器不可用 → fail closed。"""
        import input_guard_relay as relay_mod
        orig_detect = relay_mod.detect_input_control
        relay_mod.detect_input_control = None
        try:
            result = _route("9999", "t", {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "xdotool key ctrl+c"},
            })
            assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
            assert "检测器" in result["hookSpecificOutput"]["permissionDecisionReason"]
        finally:
            relay_mod.detect_input_control = orig_detect

    def test_service_unavailable_denies(self):
        """alive=False → fail closed。"""
        import input_guard_relay as relay_mod
        orig_alive = relay_mod._alive
        orig_post = relay_mod._post

        def fake_alive(*_a, **_k):
            return False

        relay_mod._alive = fake_alive
        try:
            result = _route("9999", "test-token", dict(BASE_PAYLOAD))
            assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
            assert "不可用" in result["hookSpecificOutput"]["permissionDecisionReason"]
        finally:
            relay_mod._alive = orig_alive
            relay_mod._post = orig_post

    def test_valid_response_passed_through(self):
        import input_guard_relay as relay_mod
        orig_alive = relay_mod._alive
        orig_post = relay_mod._post

        def fake_alive(*_a, **_k):
            return True

        def fake_post(*_a, **_k):
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow",
            }}

        relay_mod._alive = fake_alive
        relay_mod._post = fake_post
        try:
            result = _route("9999", "test-token", dict(BASE_PAYLOAD))
            assert result["hookSpecificOutput"]["permissionDecision"] == "allow"
        finally:
            relay_mod._alive = orig_alive
            relay_mod._post = orig_post

    def test_invalid_post_response_falls_back_to_deny(self):
        import input_guard_relay as relay_mod
        orig_alive = relay_mod._alive
        orig_post = relay_mod._post

        def fake_alive(*_a, **_k):
            return True

        def fake_post(*_a, **_k):
            return {"bad": "schema"}

        relay_mod._alive = fake_alive
        relay_mod._post = fake_post
        try:
            result = _route("9999", "test-token", dict(BASE_PAYLOAD))
            assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
            assert "应答无效" in result["hookSpecificOutput"]["permissionDecisionReason"]
        finally:
            relay_mod._alive = orig_alive
            relay_mod._post = orig_post

    def test_post_returns_none_falls_back_to_deny(self):
        import input_guard_relay as relay_mod
        orig_alive = relay_mod._alive
        orig_post = relay_mod._post

        def fake_alive(*_a, **_k):
            return True

        def fake_post(*_a, **_k):
            return None

        relay_mod._alive = fake_alive
        relay_mod._post = fake_post
        try:
            result = _route("9999", "test-token", dict(BASE_PAYLOAD))
            assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        finally:
            relay_mod._alive = orig_alive
            relay_mod._post = orig_post


# ── 5. _route PreSkillShellCommand 分支 ─────────────────────────────────

class TestRoutePreSkill:
    def test_pre_skill_always_denies(self):
        payload = dict(BASE_PAYLOAD)
        payload["hook_event_name"] = "PreSkillShellCommand"
        payload["tool_input"] = {"command": "xdotool key ctrl+c"}
        result = _route("9999", "test-token", payload)
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "技能" in result["hookSpecificOutput"]["permissionDecisionReason"]

    def test_pre_skill_no_match_returns_empty(self):
        payload = dict(BASE_PAYLOAD)
        payload["hook_event_name"] = "PreSkillShellCommand"
        payload["tool_input"] = {"command": "echo hello"}
        result = _route("9999", "test-token", payload)
        assert result == {}


# ── 6. _route PostToolUse / UserPromptSubmit ────────────────────────────

class TestRouteNonPreTool:
    def test_post_tool_returns_empty(self):
        import input_guard_relay as relay_mod
        orig_alive = relay_mod._alive
        orig_post = relay_mod._post
        relay_mod._alive = lambda *a, **k: True
        relay_mod._post = lambda *a, **k: {}
        try:
            payload = dict(BASE_PAYLOAD)
            payload["hook_event_name"] = "PostToolUse"
            result = _route("9999", "test-token", payload)
            assert result == {}
        finally:
            relay_mod._alive = orig_alive
            relay_mod._post = orig_post

    def test_post_tool_failure_returns_empty(self):
        import input_guard_relay as relay_mod
        orig_alive = relay_mod._alive
        orig_post = relay_mod._post
        relay_mod._alive = lambda *a, **k: True
        relay_mod._post = lambda *a, **k: {}
        try:
            payload = dict(BASE_PAYLOAD)
            payload["hook_event_name"] = "PostToolUseFailure"
            result = _route("9999", "test-token", payload)
            assert result == {}
        finally:
            relay_mod._alive = orig_alive
            relay_mod._post = orig_post

    def test_user_prompt_submit_no_mention_returns_empty(self):
        payload = dict(BASE_PAYLOAD)
        payload["hook_event_name"] = "UserPromptSubmit"
        payload["prompt"] = "写个 Python 脚本"
        result = _route("9999", "test-token", payload)
        assert result == {}

    def test_user_prompt_submit_mention_but_not_alive_returns_empty(self):
        import input_guard_relay as relay_mod
        orig_alive = relay_mod._alive
        relay_mod._alive = lambda *a, **k: False
        try:
            payload = dict(BASE_PAYLOAD)
            payload["hook_event_name"] = "UserPromptSubmit"
            payload["prompt"] = "用 pyautogui 操作桌面"
            result = _route("9999", "test-token", payload)
            assert result == {}
        finally:
            relay_mod._alive = orig_alive

    def test_unknown_event_returns_empty(self):
        payload = dict(BASE_PAYLOAD)
        payload["hook_event_name"] = "UnknownEvent"
        result = _route("9999", "test-token", payload)
        assert result == {}


# ── 7. _read_stdin 失败留痕 ─────────────────────────────────────────────

class TestReadStdinFailure:
    def test_broken_stdin_raises_oserror(self):
        """_read_stdin 遇到无效 stdin 时抛 OSError（由 main() 上层捕获处理）。"""
        import input_guard_relay as relay_mod

        class _BrokenStdin:
            @property
            def buffer(self):
                raise OSError("handle is invalid")

        orig_stdin = relay_mod.sys.stdin
        relay_mod.sys.stdin = _BrokenStdin()
        try:
            with pytest.raises(OSError, match="handle is invalid"):
                _read_stdin()
        finally:
            relay_mod.sys.stdin = orig_stdin

    def test_main_handles_broken_stdin_for_pre_event(self):
        """main() 捕获 _read_stdin 的异常，Pre 事件输出 deny。"""
        import input_guard_relay as relay_mod
        written: list = []

        def fake_os_write(fd, data):
            if fd == 1:
                written.append(data)

        class _BrokenStdin:
            @property
            def buffer(self):
                raise OSError("handle is invalid")

        orig_stdin = relay_mod.sys.stdin
        orig_emit = relay_mod._emit
        relay_mod.sys.stdin = _BrokenStdin()
        relay_mod._emit = lambda p: fake_os_write(1, json.dumps(
            p, ensure_ascii=True).encode("ascii") + b"\n")
        try:
            with patch("os.write", fake_os_write), patch.object(
                    relay_mod, "_report_local_denial", return_value="spooled"):
                rc = main(["9999", "--event", "PreToolUse"])
            assert rc == 0
            combined = b"".join(written)
            result = json.loads(combined.decode("ascii"))
            assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        finally:
            relay_mod.sys.stdin = orig_stdin
            relay_mod._emit = orig_emit

    def test_normal_stdin_reads_content(self):
        import input_guard_relay as relay_mod

        fake_data = b'{"hook_event_name": "PreToolUse"}'

        class _FakeBuffer:
            def __init__(self, data):
                self._data = data
                self._idx = 0

            def read(self, n):
                chunk = self._data[self._idx:self._idx + n]
                self._idx += len(chunk)
                return chunk if chunk else b""

        class _FakeStdin:
            def __init__(self, buf):
                self.buffer = buf

        orig_stdin = relay_mod.sys.stdin
        relay_mod.sys.stdin = _FakeStdin(_FakeBuffer(fake_data))
        try:
            result = _read_stdin()
            assert result == fake_data
        finally:
            relay_mod.sys.stdin = orig_stdin


# ── 8. main() 入口 ──────────────────────────────────────────────────────

class TestMainEntry:
    def test_selfcheck_outputs_ok(self):
        """--selfcheck 输出 ok=true 并返回 0。"""
        import input_guard_relay as relay_mod
        written: list = []

        def fake_os_write(fd, data):
            if fd == 1:
                written.append(data)

        orig_emit = relay_mod._emit
        relay_mod._emit = lambda payload: fake_os_write(1, json.dumps(
            payload, ensure_ascii=True).encode("ascii") + b"\n")
        try:
            # Also mock os.write for the direct call in main()
            with patch("os.write", fake_os_write):
                rc = main(["--selfcheck"])
            assert rc == 0
            assert any(b'"ok": true' in w for w in written)
        finally:
            relay_mod._emit = orig_emit

    def test_no_port_returns_zero(self):
        rc = main([])
        assert rc == 0

    def test_non_digit_port_ignored(self):
        rc = main(["--event", "PreToolUse"])
        assert rc == 0

    def test_invalid_json_denies_for_pre_event(self):
        """PreToolUse 事件收到无效 JSON → 输出 deny 响应并返回 0。"""
        import input_guard_relay as relay_mod
        written: list = []

        def fake_os_write(fd, data):
            if fd == 1:
                written.append(data)

        orig_emit = relay_mod._emit
        relay_mod._emit = lambda payload: fake_os_write(1, json.dumps(
            payload, ensure_ascii=True).encode("ascii") + b"\n")
        try:
            class _BrokenStdin:
                @property
                def buffer(self):
                    return _StdinBytes(b"not json")

            orig_stdin = relay_mod.sys.stdin
            relay_mod.sys.stdin = _BrokenStdin()
            try:
                with patch("os.write", fake_os_write), patch.object(
                        relay_mod, "_report_local_denial", return_value="spooled"):
                    rc = main(["9999", "--event", "PreToolUse"])
                assert rc == 0
                combined = b"".join(written)
                result = json.loads(combined.decode("ascii"))
                assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
            finally:
                relay_mod.sys.stdin = orig_stdin
        finally:
            relay_mod._emit = orig_emit

    def test_invalid_json_returns_empty_for_non_pre_event(self):
        """非 PreToolUse 事件收到无效 JSON → 输出 {} 并返回 0。"""
        import input_guard_relay as relay_mod
        written: list = []

        def fake_os_write(fd, data):
            if fd == 1:
                written.append(data)

        orig_emit = relay_mod._emit
        relay_mod._emit = lambda payload: fake_os_write(1, json.dumps(
            payload, ensure_ascii=True).encode("ascii") + b"\n")
        try:
            class _BrokenStdin:
                @property
                def buffer(self):
                    return _StdinBytes(b"not json")

            orig_stdin = relay_mod.sys.stdin
            relay_mod.sys.stdin = _BrokenStdin()
            try:
                with patch("os.write", fake_os_write):
                    rc = main(["9999", "--event", "PostToolUse"])
                assert rc == 0
                combined = b"".join(written)
                assert combined.strip() == b"{}"
            finally:
                relay_mod.sys.stdin = orig_stdin
        finally:
            relay_mod._emit = orig_emit


class _StdinBytes:
    def __init__(self, data: bytes):
        self._data = data
        self._idx = 0

    def read(self, n: int) -> bytes:
        chunk = self._data[self._idx:self._idx + n]
        self._idx += len(chunk)
        return chunk if chunk else b""


# ── 9. _post 超长响应截断 ─────────────────────────────────────────────

class TestPostMaxBody:
    def test_post_returns_none_for_oversize_response(self, monkeypatch):
        """超过 MAX_BODY_BYTES 的响应 → 返回 None（丢弃）。"""
        captured: list = []

        class FakeResponse:
            def read(self, n):
                return b"x" * (MAX_BODY_BYTES + 10)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

        def fake_urlopen(req, timeout=None):
            captured.append(req)
            return FakeResponse()

        # Patch urllib.request.urlopen in the input_guard_relay module
        import urllib.request
        orig_urlopen = urllib.request.urlopen
        urllib.request.urlopen = fake_urlopen
        try:
            result = _post("9999", "test-token", HEALTH_PATH, {"a": 1}, timeout=1.0)
            assert result is None
        finally:
            urllib.request.urlopen = orig_urlopen


# ── 10. 与 approval.py 常量一致 ───────────────────────────────────────

class TestConstantConsistency:
    def test_input_pre_path_matches_gateway(self):
        """中继与网关的 INPUT_PRE_PATH 必须一致。"""
        assert INPUT_PRE_PATH == GW_INPUT_PRE_PATH

    def test_input_skill_path_matches_gateway(self):
        """中继与网关的 INPUT_SKILL_PATH 必须一致。"""
        assert INPUT_SKILL_PATH == GW_INPUT_SKILL_PATH

    def test_max_body_bytes_exceeds_gateway_limit(self):
        """中继 MAX_BODY_BYTES (8MB) >= gateway INPUT_MAX_BODY_BYTES (4MB)。

        中继读取上限必须不小于网关发送上限，否则合法响应可能被截断。
        """
        assert MAX_BODY_BYTES >= INPUT_MAX_BODY_BYTES


# ── 11. 综合：fail-closed 端到端 ──────────────────────────────────────

class TestEndToEndFailClosed:
    """各种异常场景下 relay 必须拒绝，不转发给不可信对端。"""

    def test_detector_none_and_service_down_denies(self):
        import input_guard_relay as relay_mod
        orig_detect = relay_mod.detect_input_control
        orig_alive = relay_mod._alive
        relay_mod.detect_input_control = None
        relay_mod._alive = lambda *a, **k: False
        try:
            result = _route("9999", "t", dict(BASE_PAYLOAD))
            assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        finally:
            relay_mod.detect_input_control = orig_detect
            relay_mod._alive = orig_alive

    def test_no_match_returns_empty_even_when_service_up(self):
        """无输入控制命令时，即使服务可用也不打扰插件。"""
        import input_guard_relay as relay_mod
        orig_alive = relay_mod._alive
        relay_mod._alive = lambda *a, **k: True
        try:
            result = _route("9999", "test-token", {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "echo hello world"},
            })
            assert result == {}
        finally:
            relay_mod._alive = orig_alive

    def test_pre_skill_no_input_control_returns_empty(self):
        """PreSkill 无匹配 → 返回 {}（不 deny）。"""
        result = _route("9999", "test-token", {
            "hook_event_name": "PreSkillShellCommand",
            "tool_name": "Bash",
            "tool_input": {"command": "echo hello"},
        })
        assert result == {}
