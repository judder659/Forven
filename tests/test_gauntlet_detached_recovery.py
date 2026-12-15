"""Keep detached pre-upgrade evidence out of the live retry queues, without discarding it."""

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest
from fastapi import HTTPException

from forven.db import get_db
from forven.gauntlet import engine
from forven.gauntlet.store import create_or_get_workflow
from forven.routers.gauntlet import retry_gauntlet_step

_OLD = "2020-01-01T00:00:00+00:00"


def _claimed(strategy_id: str) -> tuple[str, str]:
    with get_db() as db:
        db.execute(
            "INSERT INTO strategies (id, name, stage, status) VALUES (?, ?, 'quick_screen', 'quick_screen')",
            (strategy_id, strategy_id),
        )
    workflow_id = create_or_get_workflow(strategy_id=strategy_id)["id"]
    step_id = engine.claim_next_step(workflow_id)["id"]
    with get_db() as db:
        db.execute("UPDATE gauntlet_steps SET started_at=?, updated_at=? WHERE id=?", (_OLD, _OLD, step_id))
        db.execute(
            """INSERT INTO gauntlet_artifacts (workflow_id,step_id,artifact_type,created_at)
               VALUES (?, ?, 'observation', ?)""", (workflow_id, step_id, _OLD),
        )
    return workflow_id, step_id


def _disconnect(path: Path, target: str, workflow_id: str) -> None:
    # Reproduce a historical partial restore outside the application's FK-enforced writer.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        if target == "workflow":
            db.execute("DELETE FROM gauntlet_workflows WHERE id=?", (workflow_id,))
        else:
            db.execute("DELETE FROM strategies WHERE id=(SELECT strategy_id FROM gauntlet_workflows WHERE id=?)",
                       (workflow_id,))


def _evidence(workflow_id: str) -> list[tuple]:
    with get_db() as db:
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        return [
            tuple(row)
            for table in ("gauntlet_steps", "gauntlet_events", "gauntlet_artifacts")
            for row in db.execute(f"SELECT * FROM {table} WHERE workflow_id=? ORDER BY rowid", (workflow_id,))
        ]


@pytest.mark.parametrize("target", ["workflow", "strategy"])
@pytest.mark.parametrize("refund", [True, False])
def test_detached_history_never_rolls_back_recovery_of_an_owned_step(
    forven_db: Path, caplog: pytest.LogCaptureFixture, target: str, refund: bool,
) -> None:
    good, step = _claimed("S00031")
    broken, _ = _claimed("S00032")
    _disconnect(forven_db, target, broken)
    before = _evidence(broken)

    result = engine.recover_stale_running_steps(refund_restart_attempt=refund)

    assert result["blocked_runtime"] == 1
    assert result["detached_steps"] == 1
    assert result.get("attempts_refunded", 0) == int(refund)
    if refund:
        assert "matching profile backup" in caplog.text
    assert _evidence(broken) == before
    with get_db() as db:
        assert tuple(db.execute(
            "SELECT status,attempt_count FROM gauntlet_steps WHERE id=?", (step,),
        ).fetchone()) == ("blocked_runtime", 0 if refund else 1)
        assert db.execute("SELECT status FROM gauntlet_workflows WHERE id=?", (good,)).fetchone()[0] == "blocked_runtime"
        assert db.execute("SELECT COUNT(*) FROM gauntlet_workflows").fetchone()[0] == (1 if target == "workflow" else 2)


@pytest.mark.parametrize("target", ["workflow", "strategy"])
@pytest.mark.parametrize("attempts", [1, 10])
def test_detached_block_is_not_retried_or_drained(forven_db: Path, target: str, attempts: int) -> None:
    broken, step = _claimed("S00032")
    with get_db() as db:
        db.execute("UPDATE gauntlet_steps SET status='blocked_runtime', attempt_count=? WHERE id=?", (attempts, step))
    _disconnect(forven_db, target, broken)
    before = _evidence(broken)

    with pytest.raises(HTTPException) as error:
        retry_gauntlet_step(step)
    assert error.value.status_code == 404
    assert "matching profile backup" in error.value.detail
    with pytest.raises(ValueError, match="not found"):
        engine.claim_next_step(broken)
    assert engine.requeue_retryable_blocked_steps() == 0
    assert engine.drain_exhausted_blocked_steps() == 0
    assert _evidence(broken) == before
