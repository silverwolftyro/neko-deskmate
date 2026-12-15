"""Persistent A2619 incident snapshots.

Only safe metadata is stored: rule, tool, session, digest, state and timestamps.
Raw commands, file contents and user prompts never enter this file.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any


class InputControlStore:
    """Small atomic JSON store for unresolved and recent input-control events."""

    def __init__(self, path: Any) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._incidents: dict[str, dict[str, Any]] = {}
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
            incidents = data.get("incidents") if isinstance(data, dict) else None
            if not isinstance(incidents, dict):
                raise ValueError("incidents is not an object")
            clean: dict[str, dict[str, Any]] = {}
            for key, value in incidents.items():
                if isinstance(key, str) and isinstance(value, dict):
                    clean[key] = value
            self._incidents = clean
        except (ValueError, TypeError) as exc:
            self.load_error = f"{type(exc).__name__}: {exc}"

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"version": 1, "incidents": self._incidents},
            ensure_ascii=False, indent=2, allow_nan=False,
        ).encode("utf-8") + b"\n"
        if self.load_error and self.path.exists():
            backup = self.path.with_name(
                f"{self.path.name}.corrupt-{int(time.time())}")
            try:
                os.replace(self.path, backup)
            except OSError:
                pass
            self.load_error = ""
        temporary: str | None = None
        try:
            fd, temporary = tempfile.mkstemp(
                prefix=self.path.name + ".", suffix=".tmp",
                dir=self.path.parent,
            )
            with os.fdopen(fd, "wb") as handle:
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

    def upsert(self, incident: dict[str, Any]) -> None:
        incident_id = str(incident.get("incident_id") or "")
        if not incident_id:
            raise ValueError("incident_id is required")
        with self._lock:
            self._incidents[incident_id] = dict(incident)
            self._save_locked()

    def update(self, incident_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            incident = self._incidents.get(str(incident_id))
            if incident is None:
                return None
            incident.update(fields)
            incident["updated_at"] = float(fields.get("updated_at") or time.time())
            self._save_locked()
            return dict(incident)

    def get(self, incident_id: str) -> dict[str, Any] | None:
        with self._lock:
            incident = self._incidents.get(str(incident_id))
            return dict(incident) if incident is not None else None

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(value) for value in self._incidents.values()]
        rows.sort(key=lambda row: float(row.get("created_at") or 0), reverse=True)
        return rows

    def prune(self, *, keep: int = 256, max_age_seconds: float = 7 * 86400) -> None:
        """Bound disk growth; unresolved incidents are never pruned."""

        now = time.time()
        with self._lock:
            rows = sorted(
                self._incidents.values(),
                key=lambda row: float(row.get("created_at") or 0),
                reverse=True,
            )
            kept = 0
            remove: list[str] = []
            for row in rows:
                incident_id = str(row.get("incident_id") or "")
                unresolved = (
                    row.get("state") in {"pending", "active", "unconfirmed"}
                    or (
                        row.get("state") == "revoked"
                        and row.get("cancel_result") != "not_started"
                    )
                )
                too_old = now - float(row.get("created_at") or now) > max_age_seconds
                if unresolved or (kept < keep and not too_old):
                    kept += 1
                else:
                    remove.append(incident_id)
            for incident_id in remove:
                self._incidents.pop(incident_id, None)
            if remove:
                self._save_locked()
