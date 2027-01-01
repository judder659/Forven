"""The private FTS5 index must be disposable and never decide visibility."""

from collections.abc import Iterator
from contextlib import closing
import sqlite3

import pytest

from forven.research_missions import finding_index as index


def _item(claim: str = "Volume filter") -> dict:
    return {
        "claim": claim, "control": "Standard rule", "scope": "Unadjusted bars",
        "summary": 'A “Straße” or a "QUEUE" +2.19% | _ * : NEAR',
        "subject": "strategy", "source": "synthetic", "conclusion": "supported_in_scope",
        "limitations": ["Synthetic data", "No fresh sample"], "holds": ["No endorsement"],
        "private_reason": "zzzz", "prompt": "xxxxx", "evidence_ids": ["jjj"],
    }


def _row(conn: sqlite3.Connection, sequence: int = 1) -> sqlite3.Row:
    return conn.execute("SELECT ? AS sequence", (sequence,)).fetchone()


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        yield db


def _postings(conn: sqlite3.Connection, trigram: str) -> list[int]:
    return [row[0] for row in conn.execute(
        "SELECT rowid FROM research_finding_fts WHERE research_finding_fts MATCH ? ORDER BY rowid", (trigram,),
    )]


def test_only_searchable_fields_have_postings_and_no_content_is_returned(conn: sqlite3.Connection) -> None:
    assert index.add(conn, 1, _item())
    assert index.install_schema(conn)
    assert _postings(conn, "vol") and _postings(conn, "que")
    for private in ("zzz", "xxx", "jjj"):
        assert not _postings(conn, private)
    assert all(row[0] is None for row in conn.execute("SELECT terms FROM research_finding_fts"))


def test_literal_matches_in_one_verified_field_only_even_in_query_only_mode(conn: sqlite3.Connection) -> None:
    item = _item()
    assert index.add(conn, 1, item)
    conn.commit()
    conn.execute("PRAGMA query_only=1")
    before = conn.total_changes
    trace: list[str] = []
    conn.set_trace_callback(trace.append)
    for text in (
        "Vol", "RUL", "ARS", "straße", '"queue"', "+2.19%", "| _ * : NEAR", "supported in",
        "fresh", "ENDORSE", "é", "X", "z", "or", "OR", '"', '" OR ', '"qu', 'e" ', "vol*",
        "queue\x00", "filter standard", "synthetic data no fresh", "zzzz", "xxxxx", "jjj", '"""',
    ):
        phrase = text.casefold()
        expected = index.contains(item, phrase)
        assert index.matches(conn, phrase)(_row(conn), item) == expected, text
    assert any("research_finding_fts MATCH" in sql for sql in trace)
    assert conn.total_changes == before


def test_old_or_missing_postings_never_affect_current_text(conn: sqlite3.Connection) -> None:
    before = _item("Withdrawn result")
    current = _item("Revised comparison")
    current["holds"].append("The review deadline passed.")
    assert index.add(conn, 1, before)
    assert index.add(conn, 2, current)
    for state in ("stale", "cleared", "absent"):
        if state == "cleared":
            conn.execute("INSERT INTO research_finding_fts(research_finding_fts) VALUES('delete-all')")
        elif state == "absent":
            conn.execute("DROP TABLE research_finding_fts")
        for phrase in ("revised", "deadline", "withdrawn", "no fresh"):
            assert index.matches(conn, phrase)(_row(conn), current) == index.contains(current, phrase)
    assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='research_finding_fts'").fetchone()


def test_rebuild_supersede_withdraw_restore_and_reset(conn: sqlite3.Connection) -> None:
    assert index.add(conn, 1, _item("Old version"))
    assert index.add(conn, 2, _item("New version"))
    conn.commit()
    with closing(sqlite3.connect(":memory:")) as restored:
        conn.backup(restored)
        for _ in range(2):
            assert index.rebuild(restored, [(2, _item("New version"))])
            assert not _postings(restored, "old")
            assert len(_postings(restored, "new")) == 1
        assert index.rebuild(restored, [])
        assert not _postings(restored, "new")
        assert _postings(conn, "old") and _postings(conn, "new")


def test_failed_rebuild_preserves_previous_postings_and_outer_transaction(conn: sqlite3.Connection) -> None:
    assert index.add(conn, 1, _item("Original"))
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("CREATE TABLE other(value INTEGER)")

    def interrupted() -> Iterator[tuple[int, dict]]:
        yield 2, _item("Interrupted")
        raise RuntimeError("interruption")

    with pytest.raises(RuntimeError, match="interruption"):
        index.rebuild(conn, interrupted())
    assert conn.in_transaction
    assert _postings(conn, "ori") and not _postings(conn, "int")
    assert index.add(conn, 3, _item("Pending"))
    conn.rollback()
    assert _postings(conn, "ori") and not _postings(conn, "pen")
    assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='other'").fetchone()


def test_disabled_virtual_tables_and_ordinary_lookalike_use_structured_search(conn: sqlite3.Connection) -> None:
    def no_fts(op: int, *args: object) -> int:
        return sqlite3.SQLITE_DENY if op == sqlite3.SQLITE_CREATE_VTABLE else sqlite3.SQLITE_OK

    conn.set_authorizer(no_fts)
    assert not index.add(conn, 1, _item())
    assert index.matches(conn, "filter")(_row(conn), _item())
    assert not index.rebuild(conn, [(1, _item())])
    conn.execute("CREATE TABLE research_finding_fts(terms TEXT)")
    assert not index.add(conn, 1, _item())
    assert not conn.execute("SELECT terms FROM research_finding_fts").fetchall()
    assert index.matches(conn, "filter")(_row(conn), _item())


def test_write_failure_does_not_drop_previous_index_and_large_sequences_remain_searchable(
    conn: sqlite3.Connection,
) -> None:
    sequence = 2**63 - 1
    assert index.add(conn, 1, _item("Original"))
    assert not index.rebuild(conn, [(2, _item("New")), (sequence, _item("Overflow"))])
    assert not _postings(conn, "new") and _postings(conn, "ori")
    assert index.matches(conn, "overflow")(_row(conn, sequence), _item("Overflow"))
