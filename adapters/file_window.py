"""Shared fairness and ordering helpers for file-tail adapters."""
from __future__ import annotations

import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from ..events import UnifiedEvent


@dataclass(frozen=True)
class FileSnapshot:
    """One stat result shared by discovery, dirty detection and baselines."""

    path: Path
    size: int
    mtime_ns: int


def iter_file_snapshots(root: Any, pattern: str) -> list[FileSnapshot]:
    """Enumerate matching regular files, newest first, with one stat each."""
    base = Path(root)
    try:
        candidates = list(base.rglob(pattern))
    except OSError:
        return []
    found: list[FileSnapshot] = []
    for path in candidates:
        try:
            info = path.stat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            found.append(FileSnapshot(path, info.st_size, info.st_mtime_ns))
    found.sort(key=lambda item: item.mtime_ns, reverse=True)
    return found


def prune_missing_file_state(
    paths: Iterable[str], present: set[str], *, offsets: dict[str, int],
    prefixes: dict[str, bytes], mtimes: dict[str, int], initialized: set[str],
) -> None:
    """Drop state only for paths confirmed deleted, not transient stat failures."""
    for key in set(paths) - present:
        try:
            Path(key).stat()
        except FileNotFoundError:
            offsets.pop(key, None)
            prefixes.pop(key, None)
            mtimes.pop(key, None)
            initialized.discard(key)
        except OSError:
            # Permission/lock/transient enumeration failures must not turn into
            # a cold reread of the file's history on the next successful poll.
            continue


class FileWindow:
    """Deterministic round-robin window over a changing file set.

    ``max_files`` must not mean "the newest N files forever": older sessions
    would never be read again. The cursor advances only when the caller commits
    its poll batch, so a failed downstream commit retries the same window.
    """

    def __init__(self, cursor: str = "") -> None:
        self.cursor = cursor

    def copy(self) -> "FileWindow":
        return FileWindow(self.cursor)

    def select(self, paths: Iterable[Path], max_files: int) -> list[Path]:
        if max_files <= 0:
            return []
        ordered = sorted({str(path): Path(path) for path in paths}.values(),
                         key=lambda path: str(path))
        if not ordered:
            return []
        start = 0
        if self.cursor:
            for index, path in enumerate(ordered):
                if str(path) == self.cursor:
                    start = (index + 1) % len(ordered)
                    break
        count = min(max_files, len(ordered))
        selected = [ordered[(start + offset) % len(ordered)]
                    for offset in range(count)]
        self.cursor = str(selected[-1])
        return selected


def parse_timestamp(text: str) -> float | None:
    value = str(text or "").strip()
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def event_timestamp(event: UnifiedEvent) -> float | None:
    return parse_timestamp(str(event.ts or ""))


def sort_events_chronologically(events: list[UnifiedEvent]) -> list[UnifiedEvent]:
    """Stable timestamp order; invalid timestamps keep their order at the end."""
    def key(item: tuple[int, UnifiedEvent]) -> tuple[int, float, int]:
        index, event = item
        timestamp = event_timestamp(event)
        if timestamp is None:
            return (1, 0.0, index)
        return (0, timestamp, index)

    return [event for _index, event in sorted(enumerate(events), key=key)]
