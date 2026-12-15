"""A2619 persistent input-control alerts without automatic blocking.

Matched calls are recorded as unresolved warnings.  The plugin never denies or
stops a tool call automatically; the warning stays until the user acknowledges
it.  Legacy authorization methods remain for compatibility with old incidents.
"""

from __future__ import annotations

import hashlib
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .input_guard import (
    InputControlMatch,
    canonical_tool_input_digest,
    detect_input_control,
    prompt_mentions_input_control,
)

DEFAULT_INPUT_GUARD_TIMEOUT_SECONDS = 120.0
DEFAULT_INPUT_GUARD_ACTIVE_LEASE_SECONDS = 600.0
MAX_INPUT_GUARD_PENDING = 8

_UNRESOLVED = frozenset({"pending", "active", "revoked", "unconfirmed"})


class InputGuardCancellationBackend(Protocol):
    """Trusted cancellation hook; returning a string never means success unless confirmed."""

    def revoke(self, incident: dict[str, Any]) -> str: ...


class NullCancellationBackend:
    """Revoke future authorization only; cannot stop an already-running external tool."""

    def revoke(self, incident: dict[str, Any]) -> str:
        return "unconfirmed"


@dataclass
class _Waiter:
    event: threading.Event = field(default_factory=threading.Event)
    decision: str = ""
    reason: str = ""


class InputControlGuard:
    """Owns input-control incidents; deliberately separate from ApprovalGateway."""

    def __init__(
        self,
        store: Any,
        *,
        timeout_seconds: float = DEFAULT_INPUT_GUARD_TIMEOUT_SECONDS,
        active_lease_seconds: float = DEFAULT_INPUT_GUARD_ACTIVE_LEASE_SECONDS,
        enabled: bool = True,
        audit_callback: Callable[..., None] | None = None,
        cancellation_backend: InputGuardCancellationBackend | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.active_lease_seconds = max(1.0, float(active_lease_seconds))
        self.enabled = bool(enabled)
        self._audit_callback = audit_callback
        self._cancellation = cancellation_backend or NullCancellationBackend()
        self._now = now_fn
        self._lock = threading.RLock()
        self._waiters: dict[str, _Waiter] = {}
        self._by_tool: dict[tuple[str, str, str], str] = {}
        self._prompt_context: dict[tuple[str, str], float] = {}
        self._notices: deque[str] = deque(maxlen=32)
        self._last_prune = self._now()
        self._restore_index()

    def _restore_index(self) -> None:
        for incident in self.store.snapshot():
            incident_id = str(incident.get("incident_id") or "")
            state = str(incident.get("state") or "")
            if state not in _UNRESOLVED:
                continue
            rule = str(incident.get("rule") or "")
            created_at = float(incident.get("created_at") or 0.0)
            # 0.6.249 removed browser CDP and narrowed UI Automation to actual
            # Invoke/SetValue calls. Retire unresolved incidents created before
            # that release without deleting audit; new real UI alerts survive.
            if rule == "cdp_input" or (
                rule == "ui_automation" and created_at <= 1797206400.0
            ):
                now = self._now()
                fields = dict(incident)
                fields.pop("incident_id", None)
                fields.update({
                    "state": "acknowledged",
                    "decision": "abstain",
                    "cancel_result": "unconfirmed",
                    "acknowledged_at": now,
                    "updated_at": now,
                })
                self.store.update(incident_id, **fields)
                continue
            if state != "pending":
                incident["state"] = "unconfirmed"
                incident["cancel_result"] = "unconfirmed"
                incident["updated_at"] = self._now()
                fields = dict(incident)
                fields.pop("incident_id", None)
                self.store.update(incident_id, **fields)
            else:
                incident["state"] = "unconfirmed"
                incident["decision"] = "abstain"
                incident["cancel_result"] = "unconfirmed"
                incident["updated_at"] = self._now()
                fields = dict(incident)
                fields.pop("incident_id", None)
                self.store.update(incident_id, **fields)
            key = self._tool_key(incident)
            if key[2]:
                self._by_tool[key] = incident_id

    @staticmethod
    def _tool_key(row: dict[str, Any]) -> tuple[str, str, str]:
        return (
            str(row.get("agent") or "claude-code"),
            str(row.get("session_id") or ""),
            str(row.get("tool_use_id") or ""),
        )

    @staticmethod
    def _operation_id(agent: str, session: str, tool_use_id: str, digest: str) -> str:
        raw = f"{agent}\0{session}\0{tool_use_id}\0{digest}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    def _audit(self, **fields: Any) -> bool:
        if self._audit_callback is None:
            return True
        try:
            self._audit_callback(**fields)
            return True
        except Exception:
            # Authorization callers abstain when this returns False.
            self._notices.append("同桌猫：输入防护审计写入失败，请检查审计服务。")
            return False

    def _audit_incident(
        self, incident: dict[str, Any], *, decision: str | None,
        decided_by: str, reason: str,
    ) -> bool:
        return self._audit(
            kind="input_control",
            request_id=str(incident.get("incident_id") or ""),
            session_id=str(incident.get("session_id") or ""),
            agent=str(incident.get("agent") or "claude-code"),
            tool_summary=str(incident.get("summary") or ""),
            decision=decision,
            decided_by=decided_by,
            reason=reason,
            rule=str(incident.get("rule") or ""),
            severity="critical",
            action_class="irreversible",
        )

    def _cancel(self, incident: dict[str, Any]) -> str:
        try:
            return str(self._cancellation.revoke(dict(incident)) or "unconfirmed")
        except Exception:
            self._notices.append("同桌猫：可信取消失败，已撤销后续授权并标记结束状态未确认。")
            return "unconfirmed"

    def _transition(self, incident_id: str, state: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            current = self.store.get(incident_id)
            if current is None:
                return None
            current.update(fields)
            current["state"] = state
            current["updated_at"] = self._now()
            current.pop("incident_id", None)
            self.store.update(incident_id, **current)
            return current

    def _new_incident(self, payload: dict[str, Any], match: InputControlMatch) -> dict[str, Any]:
        agent = str(payload.get("agent") or "claude-code")
        session = str(payload.get("session_id") or "")
        tool_use_id = str(payload.get("tool_use_id") or "")
        tool_name = str(payload.get("tool_name") or "")
        digest = canonical_tool_input_digest(payload.get("tool_input"))
        now = self._now()
        incident_id = uuid.uuid4().hex
        return {
            "incident_id": incident_id,
            "operation_id": self._operation_id(agent, session, tool_use_id, digest),
            "agent": agent,
            "session_id": session,
            "turn": str(payload.get("turn") or ""),
            "hook_event": str(payload.get("hook_event_name") or "PreToolUse"),
            "tool_use_id": tool_use_id,
            "tool_name": tool_name,
            "input_digest": digest,
            "rule": match.rule,
            "summary": match.summary,
            "action": match.action,
            "target": match.target,
            "state": "pending",
            "decision": "",
            "created_at": now,
            "updated_at": now,
            "expires_at": now + self.timeout_seconds,
            "active_started_at": 0.0,
            "active_expires_at": 0.0,
            "revocation_epoch": 0,
            "cancel_result": "",
        }

    def pre_tool(self, payload: Any) -> dict[str, Any]:
        """Record a persistent alert without blocking the tool call."""

        if not isinstance(payload, dict):
            return {}
        if not self.enabled:
            return {}
        match = detect_input_control(
            str(payload.get("tool_name") or ""), payload.get("tool_input"))
        if match is None:
            return {}
        session = str(payload.get("session_id") or "")
        tool_use_id = str(payload.get("tool_use_id") or "")
        if not session or not tool_use_id:
            return {}

        with self._lock:
            key = (str(payload.get("agent") or "claude-code"), session, tool_use_id)
            if key in self._by_tool:
                return {}
            unresolved = sum(
                1 for row in self.snapshot(unresolved_only=True)
            )
            if unresolved >= MAX_INPUT_GUARD_PENDING:
                return {}
            incident = self._new_incident(payload, match)
            incident["state"] = "unconfirmed"
            incident["decision"] = "abstain"
            incident["cancel_result"] = "unconfirmed"
            self.store.upsert(incident)
            self._by_tool[key] = incident["incident_id"]
        self._audit(
            kind="input_control",
            request_id=incident["incident_id"],
            session_id=session,
            agent=incident["agent"],
            tool_summary=match.summary,
            decision="abstain",
            decided_by="system",
            reason="检测到键鼠相关调用；插件只告警，不阻断",
            rule=match.rule,
            severity=match.severity,
            action_class="irreversible",
        )
        self._notices.append("N.E.K.O 同桌猫输入防护告警：检测到键鼠相关调用；插件只告警，不自动阻断。")
        return {}

    def pre_skill(self, payload: Any) -> dict[str, Any]:
        """PreSkillShellCommand cannot be approved; abstain instead of blocking."""

        if not isinstance(payload, dict):
            return {}
        if not self.enabled:
            return {}
        match = detect_input_control(
            str(payload.get("tool_name") or ""), payload.get("tool_input"))
        if match is None:
            return {}
        incident = self._new_incident(payload, match)
        incident["state"] = "unconfirmed"
        incident["decision"] = "abstain"
        incident["cancel_result"] = "unconfirmed"
        self.store.upsert(incident)
        self._audit(
            kind="input_control",
            request_id=incident["incident_id"],
            session_id=incident["session_id"],
            agent=incident["agent"],
            tool_summary=match.summary,
            decision="abstain",
            decided_by="system",
            reason="技能命令无法当场授权，本次不检查",
            rule=match.rule,
            severity=match.severity,
            action_class="irreversible",
        )
        self._notices.append("同桌猫：技能命令涉及键鼠控制；插件只告警，不自动阻断。")
        return {}

    def post_tool(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        key = (
            str(payload.get("agent") or "claude-code"),
            str(payload.get("session_id") or ""),
            str(payload.get("tool_use_id") or ""),
        )
        with self._lock:
            incident_id = self._by_tool.get(key)
            if incident_id is None:
                return
            incident = self.store.get(incident_id)
            if incident is None or incident.get("state") not in {
                "active", "revoked",
            }:
                return
            self._transition(
                incident_id, "ended",
                cancel_result="confirmed_by_post_tool",
                ended_at=self._now(),
            )
        self._audit(
            kind="input_control",
            request_id=incident_id,
            session_id=key[1],
            agent=key[0],
            tool_summary=str((incident or {}).get("summary") or ""),
            decision="allow",
            decided_by="system",
            reason="宿主确认工具调用已结束",
            rule=str((incident or {}).get("rule") or ""),
            severity="critical",
            action_class="irreversible",
        )
        self._notices.append("同桌猫：这一次键鼠操作已由宿主确认结束。")

    def authorize_once(self, incident_id: str, *, expected_digest: str = "") -> str:
        with self._lock:
            incident = self.store.get(incident_id)
            if incident is None:
                return "unknown"
            if incident.get("state") != "pending":
                return "already-resolved"
            if float(incident.get("expires_at") or 0) <= self._now():
                waiter = self._waiters.get(incident_id)
                if waiter is not None:
                    waiter.decision = "abstain"
                    waiter.reason = "等待授权超时，本次不检查；已交还原生权限流程。"
                    waiter.event.set()
                self._transition(incident_id, "expired", decision="abstain",
                                 cancel_result="not_started")
                result = "expired"
            elif expected_digest and expected_digest != incident.get("input_digest"):
                return "unknown"
            elif self._waiters.get(incident_id) is None:
                return "unknown"
            else:
                waiter = self._waiters[incident_id]
                audit_ok = self._audit_incident(
                    dict(incident), decision="allow", decided_by="user",
                    reason="用户允许这一次",
                )
                if audit_ok:
                    waiter.decision = "allow"
                    waiter.reason = "用户允许这一次"
                    self._transition(
                        incident_id, "active",
                        decision="allow",
                        active_started_at=self._now(),
                        active_expires_at=self._now() + self.active_lease_seconds,
                    )
                    result = "resolved"
                else:
                    waiter.decision = "abstain"
                    waiter.reason = "输入防护审计不可用，本次不检查；已交还原生权限流程。"
                    self._transition(incident_id, "expired", decision="abstain",
                                     cancel_result="not_started")
                    result = "audit-failed"
                waiter.event.set()
        if result == "resolved":
            self._notices.append("同桌猫：用户已允许这一次键鼠操作。")
        elif result == "expired":
            self._notices.append("同桌猫：键鼠操作授权已超时，本次不检查，交还原生权限流程。")
        return result

    def deny(self, incident_id: str) -> str:
        with self._lock:
            incident = self.store.get(incident_id)
            if incident is None:
                return "unknown"
            if incident.get("state") != "pending":
                return "already-resolved"
            waiter = self._waiters.get(incident_id)
            if waiter is not None:
                waiter.decision = "deny"
                waiter.reason = "用户拒绝，已停止本轮"
                waiter.event.set()
            self._transition(incident_id, "revoked", decision="deny", cancel_result="not_started")
        self._audit_incident(
            dict(incident), decision="deny", decided_by="user",
            reason="用户拒绝，已停止本轮",
        )
        self._notices.append("同桌猫：用户已拒绝本次键鼠操作，未执行。")
        return "resolved"

    def revoke(self, incident_id: str, *, reason: str = "用户撤销授权") -> str:
        with self._lock:
            incident = self.store.get(incident_id)
            if incident is None:
                return "unknown"
            state = str(incident.get("state") or "")
            if state not in _UNRESOLVED:
                return "already-resolved"
            result = self._cancel(incident)
            waiter = self._waiters.get(incident_id)
            if waiter is not None:
                waiter.decision = "deny"
                waiter.reason = reason
                waiter.event.set()
            self._transition(
                incident_id, "revoked",
                decision="deny",
                cancel_result=str(result or "unconfirmed"),
                revocation_epoch=int(incident.get("revocation_epoch") or 0) + 1,
            )
        self._audit(
            kind="input_control",
            request_id=incident_id,
            session_id=str(incident.get("session_id") or ""),
            agent=str(incident.get("agent") or "claude-code"),
            tool_summary=str(incident.get("summary") or ""),
            decision="deny",
            decided_by="user",
            reason=reason,
            rule=str(incident.get("rule") or ""),
            severity="critical",
            action_class="irreversible",
        )
        self._notices.append("同桌猫：键鼠授权已撤销；未收到可信停止确认时不会宣称已停止。")
        return "resolved"

    def acknowledge(self, incident_id: str, *, reason: str = "用户已知晓并收起警示") -> str:
        """Hide a resolved warning without claiming the operation stopped."""

        with self._lock:
            incident = self.store.get(incident_id)
            if incident is None:
                return "unknown"
            state = str(incident.get("state") or "")
            if state not in {"revoked", "unconfirmed"}:
                return "not-acknowledgeable"
            self._transition(
                incident_id,
                "acknowledged",
                acknowledged_at=self._now(),
                decision=str(incident.get("decision") or "deny"),
            )
        self._audit(
            kind="input_control",
            request_id=incident_id,
            session_id=str(incident.get("session_id") or ""),
            agent=str(incident.get("agent") or "claude-code"),
            tool_summary=str(incident.get("summary") or ""),
            decision="acknowledge",
            decided_by="user",
            reason=reason,
            rule=str(incident.get("rule") or ""),
            severity="critical",
            action_class="irreversible",
        )
        self._notices.append("同桌猫：警示已收起；审计记录保留，停止状态仍以可信层确认为准。")
        return "acknowledged"

    def revoke_all(self, *, reason: str = "F11 紧急收权") -> int:
        count = 0
        for incident in self.snapshot(unresolved_only=True):
            if self.revoke(str(incident.get("incident_id") or ""), reason=reason) == "resolved":
                count += 1
        return count

    def session_end(self, agent: str, session: str, reason: str = "") -> None:
        with self._lock:
            for incident in self.store.snapshot():
                if incident.get("agent") != agent or incident.get("session_id") != session:
                    continue
                state = str(incident.get("state") or "")
                if state == "active":
                    self._transition(
                        str(incident.get("incident_id")), "ended",
                        cancel_result="confirmed_by_session_end",
                        ended_at=self._now(),
                    )
                # A revoked/unconfirmed operation may outlive the Agent
                # session. SessionEnd must not erase the missing trusted stop
                # confirmation; only a matching Post signal can close it.
                elif state == "pending":
                    incident_id = str(incident.get("incident_id") or "")
                    waiter = self._waiters.get(incident_id)
                    if waiter is not None:
                        waiter.decision = "abstain"
                        waiter.reason = "会话已结束，本次不检查"
                        waiter.event.set()
                    self._transition(incident_id, "unconfirmed", decision="abstain",
                                     cancel_result="unconfirmed")

    def note_prompt(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        if not prompt_mentions_input_control(payload.get("prompt")):
            return
        key = (str(payload.get("agent") or "claude-code"), str(payload.get("session_id") or ""))
        with self._lock:
            self._prompt_context[key] = self._now()
            if len(self._prompt_context) > 256:
                self._prompt_context.pop(next(iter(self._prompt_context)))

    def tick(self) -> None:
        now = self._now()
        with self._lock:
            if now - self._last_prune >= 3600.0:
                self.store.prune()
                self._last_prune = now
            for incident in self.store.snapshot():
                incident_id = str(incident.get("incident_id") or "")
                state = str(incident.get("state") or "")
                if state == "pending" and float(incident.get("expires_at") or 0) <= now:
                    waiter = self._waiters.get(incident_id)
                    if waiter is not None:
                        waiter.decision = "abstain"
                        waiter.reason = "授权等待已结束，本次不检查"
                        waiter.event.set()
                    self._transition(incident_id, "unconfirmed", decision="abstain",
                                     cancel_result="unconfirmed")
                elif state == "active" and float(incident.get("active_expires_at") or 0) <= now:
                    result = self._cancel(incident)
                    self._transition(
                        incident_id, "unconfirmed",
                        decision="deny",
                        cancel_result=str(result or "unconfirmed"),
                    )
                    self._notices.append("同桌猫：键鼠操作超过授权时限，已撤销后续授权并标记结束状态未确认。")

    def snapshot(self, *, unresolved_only: bool = False) -> list[dict[str, Any]]:
        rows = self.store.snapshot()
        if unresolved_only:
            rows = [
                row for row in rows
                if row.get("state") in _UNRESOLVED
                and not (
                    row.get("state") == "revoked"
                    and row.get("cancel_result") == "not_started"
                )
            ]
        else:
            cutoff = self._now() - 300.0
            rows = [
                row for row in rows
                if row.get("state") in _UNRESOLVED
                or float(row.get("updated_at") or row.get("created_at") or 0) >= cutoff
            ]
        return rows

    def get(self, incident_id: str) -> dict[str, Any] | None:
        return self.store.get(incident_id)

    def drain_notices(self) -> list[str]:
        with self._lock:
            rows = list(self._notices)
            self._notices.clear()
            return rows
