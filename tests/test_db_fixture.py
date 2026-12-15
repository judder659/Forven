"""Each database fixture must behave like a fresh, fully migrated profile."""

import os
from pathlib import Path

import pytest

from forven import db
from forven.migrations import pending_migrations


@pytest.mark.parametrize("value", ["first", "second"])
def test_database_copies_are_independent(
    forven_db: Path, tmp_path: Path, value: str,
) -> None:
    assert forven_db == tmp_path / ".forven" / "forven.db"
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


@pytest.mark.parametrize("race", [True, False], ids=["concurrent-open", "unsupported-filesystem"])
def test_snapshot_publication_falls_back_to_sqlite(
    _empty_db_image: bytes, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, race: bool,
) -> None:
    """Force a second connection to win the create race, without relying on timing."""
    staged: list[Path] = []
    link = os.link

    def publish(source: str, destination: Path) -> None:
        assert destination == db.FORVEN_DB
        assert not destination.exists()
        staged.append(Path(source))
        assert Path(source).read_bytes() == _empty_db_image
        if not race:
            raise OSError("Hard links unavailable")
        with db.get_db() as conn:
            conn.execute("CREATE TABLE early_writer (id INTEGER PRIMARY KEY)")
        link(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", publish)
        request.getfixturevalue("forven_db")
    assert len(staged) == 1 and not staged[0].exists()
    with db.get_db() as conn:
        assert not pending_migrations(conn)
        conn.execute("SELECT 1 FROM activity_log")
        conn.execute("SELECT 1 FROM trades")
        if race:
            conn.execute("SELECT 1 FROM early_writer")
