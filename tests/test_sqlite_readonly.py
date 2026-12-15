"""Shared SQLite read-only policy regressions."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
from plugin.plugins.agent_deskmate.adapters._sqlite import connect_readonly, sqlite_uri


def _database(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('ok')")
        connection.commit()
    finally:
        connection.close()


def test_no_wal_uses_immutable_and_creates_no_side_files(tmp_path: Path) -> None:
    database = tmp_path / "sample.sqlite"
    _database(database)
    before = set(tmp_path.iterdir())

    connection = connect_readonly(database)
    try:
        assert connection.execute("PRAGMA query_only").fetchone() == (1,)
        assert connection.execute("SELECT value FROM sample").fetchone() == ("ok",)
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("INSERT INTO sample VALUES ('bad')")
    finally:
        connection.close()

    assert set(tmp_path.iterdir()) == before


def test_nonempty_wal_is_visible_and_connection_stays_read_only(tmp_path: Path) -> None:
    database = tmp_path / "live.sqlite"
    writer = sqlite3.connect(database)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE sample (value TEXT)")
        writer.commit()
        writer.execute("INSERT INTO sample VALUES ('wal-row')")
        writer.commit()
        assert database.with_name(database.name + "-wal").stat().st_size > 0

        connection = connect_readonly(database)
        try:
            assert connection.execute("PRAGMA query_only").fetchone() == (1,)
            assert connection.execute("SELECT value FROM sample").fetchone() == ("wal-row",)
            with pytest.raises(sqlite3.OperationalError):
                connection.execute("INSERT INTO sample VALUES ('bad')")
        finally:
            connection.close()
    finally:
        writer.close()


def test_sqlite_uri_escapes_reserved_path_characters() -> None:
    uri = sqlite_uri(Path("C:/demo/a?b#c.db"), "immutable=1")
    assert uri == "file:C:/demo/a%3Fb%23c.db?immutable=1"


@pytest.mark.skipif(os.name != "nt", reason="Windows UNC path semantics")
def test_sqlite_uri_uses_empty_authority_for_unc() -> None:
    uri = sqlite_uri(Path(r"\\server\share\db.sqlite"), "mode=ro")
    assert uri.startswith("file:////server/share/db.sqlite?")
