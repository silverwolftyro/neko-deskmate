"""A2619 InputControlGuard 状态机单测。

覆盖：
- 禁用放行、无匹配放行、缺标识拒绝
- PreToolUse：授权单次/摘要绑定/重复/超时/等待队列上限
- PreSkill：Always deny
- PostToolUse：状态流转 + 审计
- 会话结束清理 + 未结束 incident 不变为已停止
- Tick：pending 超时 → expired；active 租约到期 → unconfirmed
- 恢复：重启后 unresolved incident 重建 _by_tool index
- 审计：不存原文、audit_callback 异常不影响授权流
- 撤销/撤销所有/通知

全部 mock：不发送键鼠、不注册热键、不杀进程、不访问真实用户配置。
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock

from plugin.plugins.agent_deskmate.input_control_guard import (
    InputControlGuard,
    NullCancellationBackend,
    _Waiter,
)
from plugin.plugins.agent_deskmate.input_guard import (
    detect_input_control,
)

# ── fixtures ────────────────────────────────────────────────────────────

def _make_store():
    """返回一个最小可用 fake store。"""
    class FakeStore:
        def __init__(self):
            self._data: dict[str, dict] = {}
            self._lock = threading.RLock()

        def upsert(self, inc: dict) -> None:
            with self._lock:
                self._data[inc["incident_id"]] = dict(inc)

        def update(self, iid: str, **fields):
            with self._lock:
                row = self._data.get(iid)
                if row is None:
                    return None
                row.update(fields)
                row["updated_at"] = float(fields.get("updated_at") or time.time())
                return dict(row)

        def get(self, iid: str):
            with self._lock:
                row = self._data.get(iid)
                return dict(row) if row is not None else None

        def snapshot(self):
            with self._lock:
                return [dict(v) for v in self._data.values()]

    return FakeStore()


def _make_guard(store=None, *, enabled=True, timeout=None, now_fn=None,
                audit_callback=None, cancellation=None):
    if store is None:
        store = _make_store()
    return InputControlGuard(
        store,
        enabled=enabled,
        timeout_seconds=timeout or 2.0,
        active_lease_seconds=1.0,
        audit_callback=audit_callback,
        cancellation_backend=cancellation,
        now_fn=now_fn or time.monotonic,
    )


def _payload(tool_name="Bash", tool_input=None, session="s1", tool_use_id="tu-1",
             agent="claude-code"):
    return {
        "agent": agent,
        "session_id": session,
        "tool_use_id": tool_use_id,
        "tool_name": tool_name,
        "tool_input": tool_input or {"command": "xdotool key ctrl+c"},
        "turn": "turn-1",
        "hook_event_name": "PreToolUse",
    }


def _match_payload(tool_input=None):
    return detect_input_control("Bash", tool_input or {"command": "xdotool key ctrl+c"})


# ── 1. 基础放行 / 拒绝 ─────────────────────────────────────────────────

class TestBasicGate:
    def test_disabled_always_allows(self):
        guard = _make_guard(enabled=False)
        result = guard.pre_tool(_payload())
        assert result["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_no_match_allows(self):
        guard = _make_guard()
        result = guard.pre_tool(_payload(tool_input={"command": "echo hello"}))
        assert result["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_non_dict_payload_is_denied(self):
        guard = _make_guard()
        result = guard.pre_tool("not a dict")
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_missing_session_id_is_denied(self):
        guard = _make_guard()
        p = _payload()
        p["session_id"] = ""
        result = guard.pre_tool(p)
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_missing_tool_use_id_is_denied(self):
        guard = _make_guard()
        p = _payload()
        p["tool_use_id"] = ""
        result = guard.pre_tool(p)
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


# ── 2. PreToolUse 授权单次 ──────────────────────────────────────────────

class TestPreToolAuthorizeOnce:
    def test_authorize_once_returns_resolved(self):
        guard = _make_guard()
        payload = _payload()
        # pre_tool blocks waiting; run in thread
        result_holder: list = []

        def run_pre():
            result_holder.append(guard.pre_tool(payload))

        t = threading.Thread(target=run_pre)
        t.start()
        time.sleep(0.2)  # let it block

        # Find the incident
        rows = guard.store.snapshot()
        assert len(rows) == 1
        iid = rows[0]["incident_id"]

        # Authorize
        result = guard.authorize_once(iid, expected_digest=rows[0]["input_digest"])
        t.join(timeout=5)

        assert result == "resolved"
        assert result_holder[0]["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_authorize_once_wrong_digest_rejected(self):
        guard = _make_guard()
        payload = _payload()
        result_holder = []

        def run_pre():
            result_holder.append(guard.pre_tool(payload))

        t = threading.Thread(target=run_pre)
        t.start()
        time.sleep(0.2)

        rows = guard.store.snapshot()
        iid = rows[0]["incident_id"]
        result = guard.authorize_once(iid, expected_digest="wrong-digest")
        t.join(timeout=5)

        assert result == "unknown"
        assert result_holder[0]["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_authorize_twice_same_incident_is_already_resolved(self):
        guard = _make_guard()
        payload = _payload()
        result_holder = []

        def run_pre():
            result_holder.append(guard.pre_tool(payload))

        t = threading.Thread(target=run_pre)
        t.start()
        time.sleep(0.2)
        rows = guard.store.snapshot()
        iid = rows[0]["incident_id"]
        guard.authorize_once(iid, expected_digest=rows[0]["input_digest"])
        t.join(timeout=5)

        # Second authorize
        result = guard.authorize_once(iid, expected_digest=rows[0]["input_digest"])
        assert result == "already-resolved"


# ── 3. 重复 tool_use_id 拒绝 ───────────────────────────────────────────

class TestDuplicateRejection:
    def test_duplicate_tool_use_id_is_denied(self):
        guard = _make_guard()
        payload = _payload()
        guard.store.upsert({
            "incident_id": "existing",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "pending",
            "input_digest": "abcd",
        })
        # Need to populate _by_tool for the guard to detect duplicate
        guard._by_tool[("claude-code", "s1", "tu-1")] = "existing"
        result = guard.pre_tool(payload)
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "重复" in result["hookSpecificOutput"]["permissionDecisionReason"]


# ── 4. 超时拒绝 ────────────────────────────────────────────────────────

class TestTimeout:
    def test_pending_timeout_denies(self):
        now = [100.0]

        def frozen_now():
            return now[0]

        guard = _make_guard(timeout=2.0, now_fn=frozen_now)
        payload = _payload()

        result_holder = []

        def run_pre():
            result_holder.append(guard.pre_tool(payload))

        t = threading.Thread(target=run_pre)
        t.start()
        time.sleep(0.1)

        guard.store.snapshot()
        # Advance past timeout
        now[0] = 200.0
        guard.tick()
        t.join(timeout=5)

        assert result_holder[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "超时" in result_holder[0]["hookSpecificOutput"]["permissionDecisionReason"]

    def test_authorize_after_timeout_returns_expired(self):
        """授权时 incident 已超期 → authorize_once 返回 'expired'。"""
        now = [100.0]

        def frozen_now():
            return now[0]

        guard = InputControlGuard(
            _make_store(),
            timeout_seconds=1.0,
            active_lease_seconds=1.0,
            now_fn=frozen_now,
        )
        # 手工建一个 pending incident
        inc = {
            "incident_id": "to1",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "pending",
            "input_digest": "abcd" * 16,
            "summary": "test",
            "rule": "send_keys",
            "created_at": 100.0,
            "updated_at": 100.0,
            "expires_at": 101.0,  # 将在 now=102 时过期
            "active_started_at": 0.0,
            "active_expires_at": 0.0,
            "revocation_epoch": 0,
            "cancel_result": "",
        }
        guard.store.upsert(inc)
        guard._by_tool[("claude-code", "s1", "tu-1")] = "to1"
        w = _Waiter()
        guard._waiters["to1"] = w

        # 推进时间到过期之后
        now[0] = 102.0
        result = guard.authorize_once("to1", expected_digest=inc["input_digest"])
        assert result == "expired"
        row = guard.store.get("to1")
        assert row["state"] == "expired"


# ── 5. PreSkill 永远拒绝 ────────────────────────────────────────────────

class TestPreSkillRejection:
    def test_pre_skill_always_denies(self):
        guard = _make_guard()
        payload = {
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "tool_name": "Bash",
            "tool_input": {"command": "pyautogui.click(0, 0)"},
            "hook_event_name": "PreSkillShellCommand",
        }
        result = guard.pre_skill(payload)
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "技能" in result["hookSpecificOutput"]["permissionDecisionReason"]

    def test_pre_skill_no_match_returns_empty(self):
        guard = _make_guard()
        payload = {
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "tool_name": "Bash",
            "tool_input": {"command": "echo hello"},
            "hook_event_name": "PreSkillShellCommand",
        }
        result = guard.pre_skill(payload)
        assert result == {}

    def test_pre_skill_disabled_returns_empty(self):
        guard = _make_guard(enabled=False)
        payload = {
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "tool_name": "Bash",
            "tool_input": {"command": "xdotool key ctrl+c"},
            "hook_event_name": "PreSkillShellCommand",
        }
        result = guard.pre_skill(payload)
        assert result == {}


# ── 6. PostToolUse 流转 ────────────────────────────────────────────────

class TestPostToolUse:
    def test_post_tool_ends_active_incident(self):
        guard = _make_guard()
        # Manually create an active incident
        inc = {
            "incident_id": "act1",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "active",
            "input_digest": "abcd",
            "summary": "test",
            "rule": "send_keys",
            "created_at": time.time(),
            "updated_at": time.time(),
            "expires_at": time.time() + 120,
            "active_started_at": time.time(),
            "active_expires_at": time.time() + 600,
            "revocation_epoch": 0,
            "cancel_result": "",
        }
        guard.store.upsert(inc)
        guard._by_tool[("claude-code", "s1", "tu-1")] = "act1"

        guard.post_tool(_payload())

        row = guard.store.get("act1")
        assert row["state"] == "ended"
        assert row["cancel_result"] == "confirmed_by_post_tool"

    def test_post_tool_no_match_does_nothing(self):
        guard = _make_guard()
        guard.post_tool(_payload())  # no incident exists
        assert guard.store.snapshot() == []

    def test_post_tool_pending_is_ignored(self):
        guard = _make_guard()
        inc = {
            "incident_id": "pend1",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "pending",
            "input_digest": "abcd",
            "summary": "test",
            "rule": "send_keys",
            "created_at": time.time(),
            "updated_at": time.time(),
            "expires_at": time.time() + 120,
            "active_started_at": 0.0,
            "active_expires_at": 0.0,
            "revocation_epoch": 0,
            "cancel_result": "",
        }
        guard.store.upsert(inc)
        guard._by_tool[("claude-code", "s1", "tu-1")] = "pend1"

        guard.post_tool(_payload())
        row = guard.store.get("pend1")
        assert row["state"] == "pending"  # unchanged


# ── 7. deny 显式拒绝 ───────────────────────────────────────────────────

class TestExplicitDeny:
    def test_deny_transitions_to_revoked(self):
        guard = _make_guard()
        inc = {
            "incident_id": "deny1",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "pending",
            "input_digest": "abcd",
            "summary": "test",
            "rule": "send_keys",
            "created_at": time.time(),
            "updated_at": time.time(),
            "expires_at": time.time() + 120,
            "active_started_at": 0.0,
            "active_expires_at": 0.0,
            "revocation_epoch": 0,
            "cancel_result": "",
        }
        guard.store.upsert(inc)
        guard._by_tool[("claude-code", "s1", "tu-1")] = "deny1"
        guard._waiters["deny1"] = type("W", (), {"event": threading.Event(),
                                                      "decision": "", "reason": ""})()

        result = guard.deny("deny1")
        assert result == "resolved"
        row = guard.store.get("deny1")
        assert row["state"] == "revoked"
        assert row["decision"] == "deny"

    def test_deny_already_resolved(self):
        guard = _make_guard()
        result = guard.deny("missing")
        assert result == "unknown"


# ── 8. revoke 撤销授权 ─────────────────────────────────────────────────

class TestRevoke:
    def test_revoke_active_incident(self):
        backend = MagicMock()
        backend.revoke.return_value = "cancelled"
        guard = _make_guard(cancellation=backend)
        now = time.time()
        inc = {
            "incident_id": "rev1",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "active",
            "input_digest": "abcd",
            "summary": "test",
            "rule": "send_keys",
            "created_at": now,
            "updated_at": now,
            "expires_at": now + 120,
            "active_started_at": now,
            "active_expires_at": now + 600,
            "revocation_epoch": 0,
            "cancel_result": "",
        }
        guard.store.upsert(inc)
        guard._by_tool[("claude-code", "s1", "tu-1")] = "rev1"
        guard._waiters["rev1"] = type("W", (), {"event": threading.Event(),
                                                     "decision": "", "reason": ""})()

        result = guard.revoke("rev1")
        assert result == "resolved"
        row = guard.store.get("rev1")
        assert row["state"] == "revoked"
        assert row["cancel_result"] == "cancelled"
        assert row["revocation_epoch"] == 1

    def test_revoke_already_resolved_incident(self):
        guard = _make_guard()
        now = time.time()
        # Add an ended incident (terminal state, not in _UNRESOLVED)
        inc = {
            "incident_id": "ended1",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "ended",
            "cancel_result": "confirmed_by_post_tool",
            "input_digest": "abcd",
            "summary": "test",
            "rule": "send_keys",
            "created_at": now,
            "updated_at": now,
            "expires_at": now + 120,
            "active_started_at": 0.0,
            "active_expires_at": 0.0,
            "revocation_epoch": 0,
        }
        guard.store.upsert(inc)
        result = guard.revoke("ended1")
        assert result == "already-resolved"


# ── 9. revoke_all ──────────────────────────────────────────────────────

class TestRevokeAll:
    def test_revoke_all_counts_resolved(self):
        backend = MagicMock()
        backend.revoke.return_value = "cancelled"
        guard = _make_guard(cancellation=backend)
        now = time.time()
        for i in range(3):
            inc = {
                "incident_id": f"ra{i}",
                "agent": "claude-code",
                "session_id": "s1",
                "tool_use_id": f"tu-{i}",
                "state": "active",
                "input_digest": f"d{i}",
                "summary": "test",
                "rule": "send_keys",
                "created_at": now,
                "updated_at": now,
                "expires_at": now + 120,
                "active_started_at": now,
                "active_expires_at": now + 600,
                "revocation_epoch": 0,
                "cancel_result": "",
            }
            guard.store.upsert(inc)
            guard._by_tool[("claude-code", "s1", f"tu-{i}")] = f"ra{i}"

        count = guard.revoke_all()
        assert count == 3


# ── 10. session_end ─────────────────────────────────────────────────────

class TestSessionEnd:
    def test_session_end_transitions_active_to_ended(self):
        guard = _make_guard()
        now = time.time()
        inc = {
            "incident_id": "se1",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "active",
            "input_digest": "abcd",
            "summary": "test",
            "rule": "send_keys",
            "created_at": now,
            "updated_at": now,
            "expires_at": now + 120,
            "active_started_at": now,
            "active_expires_at": now + 600,
            "revocation_epoch": 0,
            "cancel_result": "",
        }
        guard.store.upsert(inc)

        guard.session_end("claude-code", "s1")

        row = guard.store.get("se1")
        assert row["state"] == "ended"
        assert row["cancel_result"] == "confirmed_by_session_end"

    def test_session_end_denies_pending(self):
        guard = _make_guard()
        now = time.time()
        inc = {
            "incident_id": "se2",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-2",
            "state": "pending",
            "input_digest": "abcd",
            "summary": "test",
            "rule": "send_keys",
            "created_at": now,
            "updated_at": now,
            "expires_at": now + 120,
            "active_started_at": 0.0,
            "active_expires_at": 0.0,
            "revocation_epoch": 0,
            "cancel_result": "",
        }
        guard.store.upsert(inc)
        guard._waiters["se2"] = type("W", (), {"event": threading.Event(),
                                                     "decision": "", "reason": ""})()

        guard.session_end("claude-code", "s1")

        row = guard.store.get("se2")
        assert row["state"] == "revoked"
        assert row["decision"] == "deny"


# ── 11. tick 超时流转 ──────────────────────────────────────────────────

class TestTickTimeout:
    def test_tick_marks_pending_as_expired(self):
        guard = _make_guard(timeout=1.0)
        now = [100.0]

        def frozen_now():
            return now[0]

        # Recreate guard with frozen now
        guard = InputControlGuard(
            _make_store(),
            timeout_seconds=1.0,
            active_lease_seconds=1.0,
            now_fn=frozen_now,
        )
        payload = _payload()
        result_holder = []

        def run_pre():
            result_holder.append(guard.pre_tool(payload))

        t = threading.Thread(target=run_pre)
        t.start()
        time.sleep(0.1)
        rows = guard.store.snapshot()
        iid = rows[0]["incident_id"]
        # Advance past timeout
        now[0] = 200.0
        guard.tick()
        t.join(timeout=5)

        assert result_holder[0]["hookSpecificOutput"]["permissionDecision"] == "deny"
        row = guard.store.get(iid)
        assert row["state"] == "expired"

    def test_tick_marks_active_as_unconfirmed(self):
        backend = MagicMock()
        backend.revoke.return_value = "unconfirmed"
        now = [100.0]

        def frozen_now():
            return now[0]

        guard = InputControlGuard(
            _make_store(),
            timeout_seconds=10.0,
            active_lease_seconds=1.0,
            now_fn=frozen_now,
            cancellation_backend=backend,
        )
        # Manually set up an active incident
        inc = {
            "incident_id": "tick1",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "active",
            "input_digest": "abcd",
            "summary": "test",
            "rule": "send_keys",
            "created_at": 100.0,
            "updated_at": 100.0,
            "expires_at": 200.0,
            "active_started_at": 100.0,
            "active_expires_at": 101.0,  # expired
            "revocation_epoch": 0,
            "cancel_result": "",
        }
        guard.store.upsert(inc)
        guard._by_tool[("claude-code", "s1", "tu-1")] = "tick1"

        now[0] = 200.0
        guard.tick()

        row = guard.store.get("tick1")
        assert row["state"] == "unconfirmed"
        assert row["cancel_result"] == "unconfirmed"


# ── 12. 恢复重建 index ─────────────────────────────────────────────────

class TestRestoreIndex:
    def test_unresolved_incidents_restore_by_tool_index(self):
        """重启后 pending/active/unconfirmed 重建 _by_tool 映射。"""
        store = _make_store()
        now = time.time()
        inc = {
            "incident_id": "restore1",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "pending",
            "input_digest": "abcd",
            "summary": "test",
            "rule": "send_keys",
            "created_at": now,
            "updated_at": now,
            "expires_at": now + 120,
            "active_started_at": 0.0,
            "active_expires_at": 0.0,
            "revocation_epoch": 0,
            "cancel_result": "",
        }
        store.upsert(inc)
        # Create a new guard (simulates restart)
        guard = _make_guard(store=store)
        key = ("claude-code", "s1", "tu-1")
        assert key in guard._by_tool
        assert guard._by_tool[key] == "restore1"

    def test_active_becomes_unconfirmed_on_restore(self):
        """重启时 active incident → unconfirmed（需要重新授权）。"""
        store = _make_store()
        now = time.time()
        inc = {
            "incident_id": "restore2",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "active",
            "input_digest": "abcd",
            "summary": "test",
            "rule": "send_keys",
            "created_at": now,
            "updated_at": now,
            "expires_at": now + 120,
            "active_started_at": now,
            "active_expires_at": now + 600,
            "revocation_epoch": 0,
            "cancel_result": "",
        }
        store.upsert(inc)
        guard = _make_guard(store=store)
        row = guard.store.get("restore2")
        assert row["state"] == "unconfirmed"
        assert row["cancel_result"] == "unconfirmed"


# ── 13. 审计：callback 异常不影响授权 ─────────────────────────────────

class TestAuditFailureIsolation:
    def test_audit_callback_exception_does_not_break_authorization(self):
        """审计回调抛错时，authorize_once 返回 audit-failed，状态不进入 active。

        协调员要求：audit 失败时 pre_tool 必须 deny，或授权返回 audit-failed。
        """
        bad_callback = MagicMock(side_effect=RuntimeError("disk full"))
        guard = _make_guard(audit_callback=bad_callback, timeout=5.0)

        # 直接构造一个 pending incident 和 waiter，绕过 pre_tool 线程
        inc = {
            "incident_id": "aud1",
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "tu-1",
            "state": "pending",
            "input_digest": "abcd" * 16,
            "summary": "test",
            "rule": "send_keys",
            "created_at": time.time(),
            "updated_at": time.time(),
            "expires_at": time.time() + 120,
            "active_started_at": 0.0,
            "active_expires_at": 0.0,
            "revocation_epoch": 0,
            "cancel_result": "",
        }
        guard.store.upsert(inc)
        guard._by_tool[("claude-code", "s1", "tu-1")] = "aud1"
        w = _Waiter()
        guard._waiters["aud1"] = w

        # 授权 → 审计失败 → 返回 audit-failed，状态不进 active
        result = guard.authorize_once("aud1", expected_digest=inc["input_digest"])
        assert result == "audit-failed", f"authorize_once returned '{result}'"
        row = guard.store.get("aud1")
        # audit-failed: state 不进 active
        assert row["state"] != "active"
        # 审计异常被吞掉，notice 记录
        notices = guard.drain_notices()
        assert any("审计" in n for n in notices), f"expected audit notice, got: {notices}"


# ── 14. 审计不存原文 ───────────────────────────────────────────────────

class TestAuditNoRawInput:
    def test_audit_callback_never_receives_raw_tool_input(self):
        received_kwargs: list = []

        def audit_spy(**kwargs):
            received_kwargs.append(kwargs)

        guard = _make_guard(audit_callback=audit_spy)
        payload = _payload(tool_input={"command": "xdotool key --clearmodifiers ctrl+v"})

        result_holder = []

        def run_pre():
            result_holder.append(guard.pre_tool(payload))

        t = threading.Thread(target=run_pre)
        t.start()
        time.sleep(0.1)
        rows = guard.store.snapshot()
        iid = rows[0]["incident_id"]
        guard.authorize_once(iid, expected_digest=rows[0]["input_digest"])
        t.join(timeout=5)

        # Check audit calls
        for call in received_kwargs:
            assert "tool_input" not in call, f"审计不应包含 tool_input: {call.keys()}"
            # Only safe metadata should be present
            assert "tool_summary" in call or "kind" in call


# ── 15. 通知 ───────────────────────────────────────────────────────────

class TestNotices:
    def test_drain_notices_clears_queue(self):
        guard = _make_guard()
        guard._notices.append("notice 1")
        guard._notices.append("notice 2")
        notices = guard.drain_notices()
        assert len(notices) == 2
        assert guard.drain_notices() == []

    def test_pre_tool_adds_notice_on_detection(self):
        guard = _make_guard()
        payload = _payload()
        result_holder = []

        def run_pre():
            result_holder.append(guard.pre_tool(payload))

        t = threading.Thread(target=run_pre)
        t.start()
        time.sleep(0.1)
        rows = guard.store.snapshot()
        iid = rows[0]["incident_id"]
        guard.authorize_once(iid, expected_digest=rows[0]["input_digest"])
        t.join(timeout=5)

        notices = guard.drain_notices()
        assert any("键鼠接管" in n for n in notices)


# ── 16. 待决上限 ───────────────────────────────────────────────────────

class TestPendingCap:
    def test_too_many_pending_denies_new(self):
        guard = _make_guard()
        now = time.time()
        # Pre-fill with MAX pending incidents
        for i in range(8):
            inc = {
                "incident_id": f"cap{i}",
                "agent": "claude-code",
                "session_id": f"s{i}",
                "tool_use_id": f"tu-{i}",
                "state": "pending",
                "input_digest": f"d{i}",
                "summary": "test",
                "rule": "send_keys",
                "created_at": now,
                "updated_at": now,
                "expires_at": now + 120,
                "active_started_at": 0.0,
                "active_expires_at": 0.0,
                "revocation_epoch": 0,
                "cancel_result": "",
            }
            guard.store.upsert(inc)
            guard._by_tool[("claude-code", f"s{i}", f"tu-{i}")] = f"cap{i}"

        # 9th request should be denied
        payload = _payload(session="s_new", tool_use_id="tu_new")
        result = guard.pre_tool(payload)
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "待决" in result["hookSpecificOutput"]["permissionDecisionReason"]


# ── 17. NullCancellationBackend ────────────────────────────────────────

class TestNullCancellationBackend:
    def test_revoke_returns_unconfirmed(self):
        backend = NullCancellationBackend()
        result = backend.revoke({})
        assert result == "unconfirmed"


# ── 18. prompt_mentions_input_control 集成 ─────────────────────────────

class TestPromptNoteIntegration:
    def test_note_prompt_records_context(self):
        guard = _make_guard()
        payload = {"prompt": "我想用 pyautogui 操作桌面", "session_id": "s1", "agent": "claude-code"}
        guard.note_prompt(payload)
        key = ("claude-code", "s1")
        assert key in guard._prompt_context

    def test_note_prompt_ignores_irrelevant(self):
        guard = _make_guard()
        payload = {"prompt": "写个 Python 脚本分析日志", "session_id": "s1", "agent": "claude-code"}
        guard.note_prompt(payload)
        key = ("claude-code", "s1")
        assert key not in guard._prompt_context

    def test_prompt_context_capped_at_256(self):
        guard = _make_guard()
        for i in range(300):
            guard.note_prompt({
                "prompt": f"use pyautogui session{i}",
                "session_id": f"s{i}",
                "agent": "claude-code",
            })
        assert len(guard._prompt_context) <= 256


# ── 19. deny_stop_response / allow_once_response 通过 guard 返回 ──────

class TestGuardResponseOutput:
    def test_pre_tool_deny_has_correct_schema(self):
        guard = _make_guard()
        payload = _payload()
        result = guard.pre_tool(payload)
        out = result["hookSpecificOutput"]
        assert out["hookEventName"] == "PreToolUse"
        assert out["permissionDecision"] == "deny"
        assert out["permissionDecisionReason"]
        assert result.get("continue") is False
        assert "stopReason" in result

    def test_pre_tool_allow_has_correct_schema(self):
        guard = _make_guard()
        payload = _payload()
        result_holder = []

        def run_pre():
            result_holder.append(guard.pre_tool(payload))

        t = threading.Thread(target=run_pre)
        t.start()
        time.sleep(0.1)
        rows = guard.store.snapshot()
        iid = rows[0]["incident_id"]
        guard.authorize_once(iid, expected_digest=rows[0]["input_digest"])
        t.join(timeout=5)

        out = result_holder[0]["hookSpecificOutput"]
        assert out["hookEventName"] == "PreToolUse"
        assert out["permissionDecision"] == "allow"
