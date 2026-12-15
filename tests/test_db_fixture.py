"""Each database fixture must behave like a fresh, fully migrated profile."""

from pathlib import Path

import pytest

from forven import db
from forven.migrations import pending_migrations


@pytest.mark.parametrize("value", ["first", "second"])
def test_database_copies_are_independent(
    forven_db: Path, _empty_db_image: bytes, tmp_path: Path, value: str,
) -> None:
    assert forven_db == tmp_path / ".forven" / "forven.db"
    assert forven_db.read_bytes() == _empty_db_image
    assert db._database_identity() in db._INITIALIZED_DATABASES
    with db.get_db() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == db.SCHEMA_VERSION
        assert not pending_migrations(conn)
        assert not conn.execute("SELECT 1 FROM kv WHERE key=?", (db._WORKER_SCHEMA_KEY,)).fetchone()
    assert db.kv_get("fixture_write") is None
    db.kv_set("fixture_write", value)
    assert db.kv_get("fixture_write") == value


def test_existing_database_is_preserved(request: pytest.FixtureRequest) -> None:
    db.init_db()
    db.kv_set("fixture_write", "seeded")
    request.getfixturevalue("forven_db")
    assert db.kv_get("fixture_write") == "seeded"
