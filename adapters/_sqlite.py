"""Shared read-only SQLite connection policy for observation adapters."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import quote


def sqlite_uri(path: Path, query: str) -> str:
    """Build a SQLite file URI, including Windows UNC and reserved characters."""
    uri_path = quote(path.as_posix(), safe="/:")
    if uri_path.startswith("//"):
        # SQLite treats file://server as an authority; Windows UNC needs an
        # empty authority so the server remains part of the path.
        uri_path = "//" + uri_path
    return f"file:{uri_path}?{query}"


def connect_readonly(path: Path) -> sqlite3.Connection:
    """Open without creating side files, then forbid writes at the connection.

    A non-empty WAL must be read with ``mode=ro`` so uncheckpointed rows remain
    visible. Without WAL, ``immutable=1`` avoids SQLite creating ``-wal``/``-shm``
    in someone else's data directory. ``query_only`` is a second guard against
    accidental writes regardless of the selected mode.
    """
    wal = path.with_name(path.name + "-wal")
    try:
        has_wal = wal.is_file() and wal.stat().st_size > 0
    except OSError:
        has_wal = False
    mode = "mode=ro" if has_wal else "immutable=1"
    connection = sqlite3.connect(sqlite_uri(path, mode), uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
    except Exception:
        connection.close()
        raise
    return connection
