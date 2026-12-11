"""Persistent, privacy-safe security alerts for relay and Gateway failures.

This module is intentionally standalone and stdlib-only: the installed Claude
Code relay copies it next to itself. Raw commands, paths, prompts, tool input,
tokens and exception text must never enter an alert or its spool.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

ALERT_SCHEMA_VERSION = 1
SECURITY_ALERT_PATH = "/hook/security-alert"
SECURITY_ALERT_SPOOL_FILENAME = ".agent_deskmate-security-alerts.jsonl"
MAX_ALERT_BODY_BYTES = 16 * 1024
MAX_SPOOL_BYTES = 1024 * 1024
MAX_ALERTS = 2000
MAX_OPEN_ALERTS = 256
ACKNOWLEDGED_RETENTION_SECONDS = 7 * 86400

KIND_RELAY = "relay_local_rejection"
KIND_DANGEROUS = "dangerous_operation"
SOURCE_RELAY = "input_guard_relay"
SOURCE_GATEWAY = "approval_gateway"
STATE_OPEN = "open"
STATE_ACKNOWLEDGED = "acknowledged"

REASON_DETECTOR_UNAVAILABLE = "detector_unavailable"
REASON_GATEWAY_UNAVAILABLE = "gateway_unavailable"
REASON_INVALID_RESPONSE = "invalid_response"
REASON_SKILL_BLOCKED = "skill_command_blocked"
REASON_INVALID_PAYLOAD = "invalid_payload"
REASON_LOCAL_ERROR = "local_error"
REASON_SPOOL_OVERFLOW = "spool_overflow"
REASON_DANGEROUS_DELETE = "dangerous_delete"
REASON_PROTECTED_TARGET = "protected_target"
REASON_INPUT_CONTROL = "input_control"
REASON_CRITICAL_OPERATION = "critical_operation"

_REASONS = frozenset({
    REASON_DETECTOR_UNAVAILABLE, REASON_GATEWAY_UNAVAILABLE,
    REASON_INVALID_RESPONSE, REASON_SKILL_BLOCKED, REASON_INVALID_PAYLOAD,
    REASON_LOCAL_ERROR, REASON_SPOOL_OVERFLOW, REASON_DANGEROUS_DELETE,
    REASON_PROTECTED_TARGET, REASON_INPUT_CONTROL, REASON_CRITICAL_OPERATION,
})
_TOOL_CLASSES = frozenset({"shell", "write", "mcp", "unknown"})
_AGENT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_TOKEN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ALERT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")

_ALLOWED_FIELDS = frozenset({
    "schema_version", "alert_id", "operation_id", "source", "kind",
    "reason_code", "severity", "agent", "session_digest", "tool_class",
    "input_digest", "rule", "risk_tier", "occurred_at", "delivery",
})

_SUMMARIES = {
    REASON_DETECTOR_UNAVAILABLE: "输入防护检测器不可用，操作已在本地被拒绝",
    REASON_GATEWAY_UNAVAILABLE: "输入防护服务不可用，操作已在本地被拒绝",
    REASON_INVALID_RESPONSE: "输入防护应答无效，操作已在本地被拒绝",
    REASON_SKILL_BLOCKED: "技能加载时的键鼠命令已被输入防护阻止",
    REASON_INVALID_PAYLOAD: "输入防护请求格式无效，操作已在本地被拒绝",
    REASON_LOCAL_ERROR: "输入防护发生本地异常，操作已在拒绝后停止本轮",
    REASON_SPOOL_OVERFLOW: "安全告警暂存区已轮转，部分较早告警可能未被保留",
    REASON_DANGEROUS_DELETE: "检测到危险删除操作，已进入高危审批流程",
    REASON_PROTECTED_TARGET: "检测到根盘、系统盘或其它高危目标操作",
    REASON_INPUT_CONTROL: "检测到键鼠接管操作，已进入高危审批流程",
    REASON_CRITICAL_OPERATION: "检测到高危操作，已进入审批流程",
}


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def _tool_class(tool_name: str) -> str:
    name = str(tool_name or "").lower()
    if name in {"bash", "powershell", "pwsh", "shell"}:
        return "shell"
    if name in {"write", "edit", "multiedit", "notebookedit"}:
        return "write"
    if "__" in name or name.startswith("mcp"):
        return "mcp"
    return "unknown"


def validate_alert_payload(payload: Any) -> dict[str, Any]:
    """Validate and copy the strict wire whitelist; reject unknown fields."""

    if not isinstance(payload, dict) or set(payload) != _ALLOWED_FIELDS:
        raise ValueError("security alert fields are invalid")
    if payload.get("schema_version") != ALERT_SCHEMA_VERSION:
        raise ValueError("security alert schema is unsupported")
    if payload.get("source") not in {SOURCE_RELAY, SOURCE_GATEWAY}:
        raise ValueError("security alert source is invalid")
    if payload.get("kind") not in {KIND_RELAY, KIND_DANGEROUS}:
        raise ValueError("security alert kind is invalid")
    if payload.get("reason_code") not in _REASONS:
        raise ValueError("security alert reason is invalid")
    if payload.get("severity") != "critical":
        raise ValueError("security alert severity is invalid")
    if payload.get("delivery") not in {"direct", "spool"}:
        raise ValueError("security alert delivery is invalid")
    if payload.get("tool_class") not in _TOOL_CLASSES:
        raise ValueError("security alert tool class is invalid")
    if not _AGENT.fullmatch(str(payload.get("agent") or "")):
        raise ValueError("security alert agent is invalid")
    if not _ALERT_ID.fullmatch(str(payload.get("alert_id") or "")):
        raise ValueError("security alert identity is invalid")
    if not _TOKEN.fullmatch(str(payload.get("operation_id") or "")):
        raise ValueError("security alert identity is invalid")
    for key in ("session_digest", "input_digest"):
        value = str(payload.get(key) or "")
        if value and not _DIGEST.fullmatch(value):
            raise ValueError("security alert digest is invalid")
    for key in ("rule", "risk_tier"):
        value = str(payload.get(key) or "")
        if value and not _TOKEN.fullmatch(value):
            raise ValueError("security alert classification is invalid")
    occurred = payload.get("occurred_at")
    if isinstance(occurred, bool) or not isinstance(occurred, int) or occurred <= 0:
        raise ValueError("security alert timestamp is invalid")
    return dict(payload)


def build_relay_alert(
    payload: Any,
    reason_code: str,
    *,
    rule: str = "",
    input_digest: str = "",
    delivery: str = "direct",
    occurred_at: int | None = None,
) -> dict[str, Any]:
    """Build a deterministic alert from safe identity fields only."""

    source = payload if isinstance(payload, dict) else {}
    agent = str(source.get("agent") or "claude-code")
    session = str(source.get("session_id") or "")
    tool_use_id = str(source.get("tool_use_id") or "")
    hook_event = str(source.get("hook_event_name") or "")
    session_digest = _digest(session) if session else ""
    operation_id = _digest(
        SOURCE_RELAY, agent, session_digest, tool_use_id or input_digest,
        hook_event, reason_code,
    )
    return validate_alert_payload({
        "schema_version": ALERT_SCHEMA_VERSION,
        "alert_id": f"relay-{operation_id}",
        "operation_id": operation_id,
        "source": SOURCE_RELAY,
        "kind": KIND_RELAY,
        "reason_code": reason_code,
        "severity": "critical",
        "agent": agent,
        "session_digest": session_digest,
        "tool_class": _tool_class(str(source.get("tool_name") or "")),
        "input_digest": input_digest,
        "rule": rule,
        "risk_tier": "",
        "occurred_at": int(occurred_at or time.time() * 1000),
        "delivery": delivery,
    })


def build_overflow_alert(*, occurred_at: int | None = None) -> dict[str, Any]:
    operation_id = _digest(
        SOURCE_RELAY, REASON_SPOOL_OVERFLOW,
        str(int(occurred_at or time.time() * 1000)),
    )
    return validate_alert_payload({
        "schema_version": ALERT_SCHEMA_VERSION,
        "alert_id": f"relay-{operation_id}",
        "operation_id": operation_id,
        "source": SOURCE_RELAY,
        "kind": KIND_RELAY,
        "reason_code": REASON_SPOOL_OVERFLOW,
        "severity": "critical",
        "agent": "claude-code",
        "session_digest": "",
        "tool_class": "unknown",
        "input_digest": "",
        "rule": "",
        "risk_tier": "",
        "occurred_at": int(occurred_at or time.time() * 1000),
        "delivery": "spool",
    })


def summary_for(row: dict[str, Any]) -> str:
    return _SUMMARIES.get(str(row.get("reason_code") or ""), "检测到安全告警")


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Small cross-platform advisory lock for the one-shot relay writer."""

    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":  # pragma: no cover - exercised on Windows CI
            import msvcrt
            os.lseek(handle, 0, os.SEEK_SET)
            msvcrt.locking(handle, msvcrt.LK_LOCK, 1)
        else:  # pragma: no cover - exercised on Linux CI
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":  # pragma: no cover
                os.lseek(handle, 0, os.SEEK_SET)
                msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover
                fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            os.close(handle)


def append_spool(path: Any, alert: dict[str, Any]) -> bool:
    """Append one validated alert, rotating before the hard size limit."""

    target = Path(path)
    try:
        row = validate_alert_payload(alert)
        line = (json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
        if len(line) > MAX_ALERT_BODY_BYTES:
            return False
        with _file_lock(target):
            size = target.stat().st_size if target.exists() else 0
            if size + len(line) > MAX_SPOOL_BYTES:
                overflow = build_overflow_alert()
                overflow_line = (
                    json.dumps(overflow, ensure_ascii=True, separators=(",", ":")) + "\n"
                ).encode("ascii")
                if size + len(overflow_line) <= MAX_SPOOL_BYTES:
                    _append_bytes(target, overflow_line)
                backup = target.with_name(target.name + ".1")
                os.replace(target, backup)
            _append_bytes(target, line)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _append_bytes(path: Path, data: bytes) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        view = memoryview(data)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short spool write")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def read_spool(path: Any) -> tuple[list[dict[str, Any]], int]:
    """Read both bounded spool generations; never return invalid raw lines."""

    target = Path(path)
    rows: list[dict[str, Any]] = []
    invalid = 0
    for candidate in (target.with_name(target.name + ".1"), target):
        try:
            with candidate.open("rb") as handle:
                raw = handle.read(MAX_SPOOL_BYTES + 1)
        except FileNotFoundError:
            continue
        except OSError:
            invalid += 1
            continue
        if len(raw) > MAX_SPOOL_BYTES:
            invalid += 1
            raw = raw[:MAX_SPOOL_BYTES]
        lines = raw.splitlines()
        if raw and not raw.endswith(b"\n"):
            lines = lines[:-1]
        for line in lines:
            if not line.strip():
                continue
            try:
                rows.append(validate_alert_payload(json.loads(line.decode("utf-8"))))
            except (UnicodeDecodeError, ValueError, TypeError):
                invalid += 1
    return rows, invalid


class SecurityAlertStore:
    """Atomic JSON persistence for open and acknowledged security alerts."""

    def __init__(self, path: Any) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._alerts: dict[str, dict[str, Any]] = {}
        self._aliases: dict[str, str] = {}
        self.load_error = ""
        self._load()

    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            self.load_error = f"{type(exc).__name__}: {exc}"
            return
        try:
            data = json.loads(raw)
            alerts = data.get("alerts") if isinstance(data, dict) else None
            if not isinstance(alerts, dict):
                raise ValueError("alerts is not an object")
            clean: dict[str, dict[str, Any]] = {}
            skipped = 0
            for key, value in alerts.items():
                if not isinstance(key, str) or not isinstance(value, dict):
                    skipped += 1
                    continue
                try:
                    row = validate_alert_payload({
                        field: value.get(field) for field in _ALLOWED_FIELDS
                    })
                    if key != row["alert_id"]:
                        raise ValueError("alert key mismatch")
                    row.update({
                        "state": (STATE_ACKNOWLEDGED
                                  if value.get("state") == STATE_ACKNOWLEDGED
                                  else STATE_OPEN),
                        "created_at": float(value.get("created_at") or 0),
                        "updated_at": float(value.get("updated_at") or 0),
                        "acknowledged_at": float(value.get("acknowledged_at") or 0),
                        "version": max(1, int(value.get("version") or 1)),
                        "count": max(1, int(value.get("count") or 1)),
                        "last_seen_at": float(value.get("last_seen_at") or 0),
                    })
                except (ValueError, TypeError):
                    skipped += 1
                    continue
                clean[key] = row
            self._alerts = clean
            aliases = data.get("aliases", {})
            self._aliases = {
                str(key): str(value) for key, value in aliases.items()
                if isinstance(key, str) and isinstance(value, str)
            } if isinstance(aliases, dict) else {}
            if skipped:
                self.load_error = f"invalid alert rows skipped: {skipped}"
        except (ValueError, TypeError) as exc:
            self.load_error = f"{type(exc).__name__}: {exc}"

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"version": 1, "alerts": self._alerts, "aliases": self._aliases},
            ensure_ascii=False, indent=2, allow_nan=False,
        ).encode("utf-8") + b"\n"
        temporary: str | None = None
        try:
            descriptor, temporary = tempfile.mkstemp(
                prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            temporary = None
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def upsert(self, row: dict[str, Any]) -> None:
        alert_id = str(row.get("alert_id") or "")
        if not alert_id:
            raise ValueError("alert_id is required")
        with self._lock:
            self._alerts[alert_id] = dict(row)
            self._save_locked()

    def update(self, alert_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            row = self._alerts.get(str(alert_id))
            if row is None:
                return None
            row.update(fields)
            row["updated_at"] = float(fields.get("updated_at") or time.time())
            self._save_locked()
            return dict(row)

    def get(self, alert_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._alerts.get(str(alert_id))
            return dict(row) if row is not None else None

    def alias_for(self, alert_id: str) -> str:
        with self._lock:
            return self._aliases.get(str(alert_id), "")

    def add_alias(self, alert_id: str, target_id: str) -> None:
        with self._lock:
            self._aliases[str(alert_id)] = str(target_id)
            while len(self._aliases) > MAX_ALERTS:
                self._aliases.pop(next(iter(self._aliases)))
            self._save_locked()

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(value) for value in self._alerts.values()]
        rows.sort(key=lambda row: float(row.get("created_at") or 0), reverse=True)
        return rows

    def prune(self, *, now: float | None = None) -> None:
        current = float(now if now is not None else time.time())
        with self._lock:
            remove: list[str] = []
            for alert_id, row in self._alerts.items():
                if row.get("state") != STATE_ACKNOWLEDGED:
                    continue
                if current - float(row.get("acknowledged_at") or row.get("updated_at") or 0) \
                        > ACKNOWLEDGED_RETENTION_SECONDS:
                    remove.append(alert_id)
            for alert_id in remove:
                self._alerts.pop(alert_id, None)
            if len(self._alerts) > MAX_ALERTS:
                acknowledged = sorted(
                    (row for row in self._alerts.values()
                     if row.get("state") == STATE_ACKNOWLEDGED),
                    key=lambda row: float(row.get("acknowledged_at") or 0),
                )
                for row in acknowledged:
                    if len(self._alerts) <= MAX_ALERTS:
                        break
                    self._alerts.pop(str(row.get("alert_id") or ""), None)
                    remove.append(str(row.get("alert_id") or ""))
            if remove:
                removed = set(remove)
                self._aliases = {
                    alias: target for alias, target in self._aliases.items()
                    if target not in removed
                }
                self._save_locked()


class SecurityAlertManager:
    """Idempotent alert ingestion, spool recovery and acknowledgement."""

    def __init__(
        self,
        store: SecurityAlertStore,
        *,
        audit_callback: Callable[..., None] | None = None,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self._audit_callback = audit_callback
        self._now = now_fn
        self._lock = threading.RLock()
        self._spool_signatures: dict[str, tuple[int, int]] = {}
        self.invalid_spool_lines = 0

    @staticmethod
    def _fingerprint(row: dict[str, Any]) -> str:
        safe = {
            key: row.get(key) for key in _ALLOWED_FIELDS
            if key not in {"occurred_at", "delivery"}
        }
        return hashlib.sha256(json.dumps(
            safe, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
        ).encode("ascii")).hexdigest()

    def _upsert(self, row: dict[str, Any]) -> tuple[dict[str, Any], bool, bool]:
        """Return (stored, duplicate, coalesced)."""

        alert_id = str(row["alert_id"])
        with self._lock:
            existing = self.store.get(alert_id)
            if existing is not None:
                if self._fingerprint(existing) != self._fingerprint(row):
                    raise ValueError("security alert identity conflict")
                return existing, True, False
            alias_target = self.store.alias_for(alert_id)
            if alias_target:
                aliased = self.store.get(alias_target)
                if aliased is not None:
                    return aliased, True, True
            open_rows = [item for item in self.store.snapshot()
                         if item.get("state") == STATE_OPEN]
            if len(open_rows) >= MAX_OPEN_ALERTS:
                group = (row.get("source"), row.get("kind"),
                         row.get("reason_code"), row.get("agent"))
                for item in open_rows:
                    if (item.get("source"), item.get("kind"),
                            item.get("reason_code"), item.get("agent")) == group:
                        count = int(item.get("count") or 1) + 1
                        self.store.add_alias(alert_id, str(item["alert_id"]))
                        updated = self.store.update(
                            str(item["alert_id"]), count=count,
                            last_seen_at=self._now(), updated_at=self._now(),
                        )
                        return updated or item, False, True
            now = self._now()
            stored = dict(row)
            stored.update({
                "state": STATE_OPEN,
                "created_at": now,
                "updated_at": now,
                "acknowledged_at": 0.0,
                "version": 1,
                "count": 1,
                "last_seen_at": now,
            })
            self.store.upsert(stored)
            self.store.prune(now=now)
            return stored, False, False

    def ingest_relay(self, payload: Any) -> tuple[dict[str, Any], bool, bool]:
        row = validate_alert_payload(payload)
        if row["source"] != SOURCE_RELAY or row["kind"] != KIND_RELAY:
            raise ValueError("relay alert source or kind is invalid")
        return self._upsert(row)

    def record_dangerous_operation(
        self,
        *,
        agent: str,
        session_id: str,
        request_id: str,
        tool_name: str,
        input_digest: str,
        rule: str,
        risk_tier: str,
        severity: str,
    ) -> tuple[dict[str, Any], bool, bool]:
        if severity != "critical" and risk_tier != "extreme":
            raise ValueError("dangerous operation alert requires critical or extreme")
        session_digest = _digest(str(session_id or "")) if session_id else ""
        operation_id = _digest(
            SOURCE_GATEWAY, str(agent or ""), session_digest, str(request_id or ""),
            str(rule or ""), str(risk_tier or ""),
        )
        rule_text = str(rule or "")
        if "input_control" in rule_text:
            reason = REASON_INPUT_CONTROL
        elif "delete" in rule_text or "discard" in rule_text:
            reason = REASON_DANGEROUS_DELETE
        elif any(token in rule_text for token in (
                "disk_root", "system_dir", "home", "outside")):
            reason = REASON_PROTECTED_TARGET
        else:
            reason = REASON_CRITICAL_OPERATION
        row = validate_alert_payload({
            "schema_version": ALERT_SCHEMA_VERSION,
            "alert_id": f"danger-{operation_id}",
            "operation_id": operation_id,
            "source": SOURCE_GATEWAY,
            "kind": KIND_DANGEROUS,
            "reason_code": reason,
            "severity": "critical",
            "agent": str(agent or "claude-code"),
            "session_digest": session_digest,
            "tool_class": _tool_class(tool_name),
            "input_digest": str(input_digest or ""),
            "rule": str(rule or ""),
            "risk_tier": str(risk_tier or ""),
            "occurred_at": int(self._now() * 1000),
            "delivery": "direct",
        })
        return self._upsert(row)

    def acknowledge(self, alert_id: str, *, expected_version: int) -> str:
        with self._lock:
            row = self.store.get(alert_id)
            if row is None:
                return "unknown"
            if row.get("state") == STATE_ACKNOWLEDGED:
                return "already-acknowledged"
            if int(row.get("version") or 0) != int(expected_version):
                return "version-mismatch"
            if self._audit_callback is not None:
                try:
                    self._audit_callback(
                        kind="security_alert",
                        request_id=alert_id,
                        session_id="",
                        agent=str(row.get("agent") or ""),
                        tool_summary=summary_for(row),
                        decision="acknowledge",
                        decided_by="user",
                        reason="用户确认已知晓安全告警",
                        rule=str(row.get("rule") or ""),
                        severity="critical",
                        action_class="irreversible",
                    )
                except Exception:
                    return "audit-failed"
            self.store.update(
                alert_id,
                state=STATE_ACKNOWLEDGED,
                acknowledged_at=self._now(),
                version=int(row.get("version") or 0) + 1,
                updated_at=self._now(),
            )
            return "acknowledged"

    def snapshot(self, *, open_only: bool = True) -> list[dict[str, Any]]:
        rows = self.store.snapshot()
        if open_only:
            rows = [row for row in rows if row.get("state") == STATE_OPEN]
        return rows

    def tick(self) -> None:
        self.store.prune(now=self._now())

    def replay_spool(self, path: Any) -> int:
        target = Path(path)
        candidates = (target.with_name(target.name + ".1"), target)
        signatures: dict[str, tuple[int, int]] = {}
        for candidate in candidates:
            try:
                stat = candidate.stat()
            except OSError:
                continue
            signatures[str(candidate)] = (stat.st_size, stat.st_mtime_ns)
        if signatures == self._spool_signatures:
            return 0
        self._spool_signatures = signatures
        rows, invalid = read_spool(target)
        self.invalid_spool_lines += invalid
        ingested = 0
        for row in rows:
            try:
                _stored, duplicate, coalesced = self.ingest_relay(row)
                if not duplicate and not coalesced:
                    ingested += 1
            except ValueError:
                self.invalid_spool_lines += 1
        return ingested
