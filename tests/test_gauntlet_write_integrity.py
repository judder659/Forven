"""Gauntlet writers must never add to detached historical evidence."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

import pytest

from forven import db
from forven.gauntlet import engine, store
from tests.test_gauntlet_detached_recovery import _claimed, _disconnect, _evidence


@pytest.mark.parametrize("writer", [db.get_db, db.get_db_best_effort, db.get_db_immediate])
def test_all_gauntlet_writers_refuse_new_detached_history(
    forven_db: Path, writer: Callable[[], AbstractContextManager[sqlite3.Connection]],
) -> None:
    broken, _ = _claimed("S-LEGACY")
    _disconnect(forven_db, "workflow", broken)
    snapshot = _evidence(broken)
    with db.get_db() as conn:
        violations = {tuple(row) for row in conn.execute("PRAGMA foreign_key_check")}
        assert {row[0] for row in violations} == {"gauntlet_steps", "gauntlet_events", "gauntlet_artifacts"}

    attempts = (
        """INSERT INTO gauntlet_steps(id, workflow_id, step_key, order_index, updated_at)
           VALUES('late-step', ?, 'step', 1, datetime('now'))""",
        """INSERT INTO gauntlet_events(workflow_id, event_type, created_at)
           VALUES(?, 'late', datetime('now'))""",
        """INSERT INTO gauntlet_artifacts(workflow_id, artifact_type, created_at)
           VALUES(?, 'late', datetime('now'))""",
    )
    for insert in attempts:
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            with writer() as conn:
                assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
                conn.execute(insert, (broken,))
    assert _evidence(broken) == snapshot
    with db.get_db() as conn:
        assert {tuple(row) for row in conn.execute("PRAGMA foreign_key_check")} == violations


@pytest.mark.parametrize("removed", ["strategy", "workflow"])
def test_owner_deletion_closes_all_children_and_a_late_worker_cannot_recreate_them(
    forven_db: Path, removed: str,
) -> None:
    current, step = _claimed("S-CURRENT")
    other, _ = _claimed("S-OTHER")
    preserved = _evidence(other)
    with db.get_db_immediate() as conn:
        if removed == "strategy":
            conn.execute("DELETE FROM strategies WHERE id='S-CURRENT'")
        else:
            conn.execute("DELETE FROM gauntlet_workflows WHERE id=?", (current,))
    assert _evidence(current) == []
    with pytest.raises(ValueError, match="not found"):
        engine.complete_step(step, {"result_id": "too-late"})
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        store.add_artifact(workflow_id=current, step_id=step, artifact_type="late")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        with db.get_db() as conn:
            store._insert_event(conn, workflow_id=current, event_type="late")
    assert not _evidence(current) and _evidence(other) == preserved
    with db.get_db() as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
