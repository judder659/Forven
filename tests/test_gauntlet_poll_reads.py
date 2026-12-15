"""Repeated runner and status reads must stay independent of past artifacts."""

from __future__ import annotations

import sqlite3

import pytest

from forven import db
from forven.gauntlet import engine, status, store, tasks


@pytest.mark.parametrize("reader", ["runner", "status", "gate", "output"])
def test_poll_reads_exclude_history(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, reader: str,
) -> None:
    with db.get_db() as conn:
        sid, _, _ = db.create_strategy_container(
            conn=conn, name="Queue history", type_="rsi_momentum",
            symbol="ETH/USDT", timeframe="1h", params={}, stage="quick_screen",
        )
    wid = store.create_or_get_workflow(strategy_id=sid, created_by="pytest")["id"]
    result = {"status": "running", "result_id": "first"}
    engine.resume_workflow(wid, runner=lambda *_: result)
    store.add_artifact(workflow_id=wid, step_id=None, artifact_type="old", payload={"sample": "x" * 65536})
    statements: list[str] = []
    connect = db._connect_db

    def traced_connect(timeout: float, isolation_level: str | None = "") -> sqlite3.Connection:
        conn = connect(timeout=timeout, isolation_level=isolation_level)
        conn.set_trace_callback(lambda sql: statements.append(" ".join(sql.lower().split())))
        return conn

    monkeypatch.setattr(db, "_connect_db", traced_connect)
    if reader == "runner":
        visit = engine.resume_workflow(wid, runner=lambda *_: result)
        assert visit["last_outcome"] == result
        assert "begin immediate" not in statements
    elif reader == "status":
        assert status.get_strategy_gauntlet_status(sid)["workflow_id"] == wid
    elif reader == "gate":
        assert tasks._step_output(tasks._detail_for_workflow(wid), "quick_screen") == result
    else:
        assert tasks._latest_step_output(wid, "quick_screen") == result
        assert not any("select * from gauntlet_steps" in sql for sql in statements)
    assert not any("from gauntlet_artifacts" in sql or "from gauntlet_events" in sql for sql in statements)
    # An explicit operator request still returns full history.
    assert len(store.get_workflow_detail(wid)["artifacts"]) == 1
