"""Even a confirmed factory reset cannot discard unresolved execution evidence."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

from forven import db
from forven.control_plane.ops import post_factory_reset
from forven.live_netting import SCHEMA_SQL


@pytest.fixture
def profile(forven_db: object, tmp_path: Path) -> Path:
    assert db.FORVEN_DB.is_relative_to(tmp_path)
    with db.get_db() as conn:
        conn.executescript(SCHEMA_SQL)
        conn.execute("INSERT INTO strategies(id,name) VALUES('S00001','Fixture')")
    return tmp_path


@pytest.mark.parametrize(("mode", "signal"), [
    ("live", "{}"), ("unknown", "{}"), ("paper", "broken"),
    ("paper", '{"entry_exchange_order_id":"42"}'),
    ("paper_challenger", '{"entry_exchange_client_order_id":"correlation"}'),
    ("paper", '{"pending_open_reconcile":true}'),
    ("paper", '{"pending_close_reconcile":true}'),
    ("paper", '{"entry_finalization_state":"order_pending"}'),
    ("paper", '{"fill_persistence_failed":true}'),
])
def test_operator_confirmation_cannot_discard_an_unresolved_open_trade(profile: Path, mode: str, signal: str) -> None:
    with db.get_db() as conn:
        conn.execute("""INSERT INTO trades(id,strategy,asset,direction,execution_type,signal_data)
                        VALUES('T1','S00001','BTC','long',?,?)""", (mode, signal))
    with pytest.raises(HTTPException) as exc:
        post_factory_reset({"keep": [], "allow_credentials_wipe": True})
    assert exc.value.status_code == 409 and "reconcile" in str(exc.value.detail).lower()
    with db.get_db() as conn:
        assert conn.execute("SELECT id FROM trades").fetchone()[0] == "T1"
        assert conn.execute("SELECT id FROM strategies").fetchone()[0] == "S00001"


@pytest.mark.parametrize("sql", [
    "INSERT INTO portfolio_positions(trade_id,asset,direction,strategy,risk_pct) VALUES('T','BTC','long','S',1)",
    "INSERT INTO agent_tasks(agent_id,type,status) VALUES('execution-trader','execution','interrupted')",
    "INSERT INTO live_netting_stops(coin,oid,direction,size,price) VALUES('BTC','1','long',1,20)",
    "INSERT INTO live_netting_carry(coin,units) VALUES('BTC',0.02)",
    "INSERT INTO live_netting_closing(trade_id,at) VALUES('T',:now)",
    "INSERT INTO live_netting_mismatch(coin,book_units,exchange_units) VALUES('BTC',1,2)",
    """INSERT INTO kv(key,value) VALUES('daemon_state','{"recovery_status":"checking"}')""",
    """INSERT INTO kv(key,value) VALUES('daemon_state','{"recovery_requires_operator":true}')""",
    """INSERT INTO kv(key,value) VALUES('daemon_state','{"recovery_open_order_count":1}')""",
    """INSERT INTO kv(key,value) VALUES('forven:live_netting:stop:BTC','{}')""",
])
def test_live_reservations_and_recovery_holds_block_sensitive_resets(profile: Path, sql: str) -> None:
    with db.get_db() as conn:
        conn.execute(sql, {"now": time.time()})
    for category in ("pipeline_data", "trade_history", "agent_task_history", "settings", "credentials"):
        keep = [key for key in db.FACTORY_RESET_CATEGORIES if key != category]
        with pytest.raises(ValueError, match="reconcile"):
            db.factory_reset(keep, allow_credentials_wipe=True)
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM strategies").fetchone()[0] == 1


def test_local_paper_and_closed_history_allow_reset_preserving_risk_state(profile: Path) -> None:
    keys = ("risk_state", "daily_risk", "forven:live:asset_ceilings")
    with db.get_db() as conn:
        conn.executemany("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", [(k, json.dumps({"keep": True})) for k in keys])
        conn.execute("""INSERT INTO trades(id,strategy,asset,direction,execution_type,status) VALUES
                     ('T1','S','BTC','long','live','CLOSED'), ('T2','S','ETH','long','paper','OPEN')""")
        conn.execute("INSERT INTO live_netting_closing(trade_id,at) VALUES('old',0)")
    assert db.factory_reset([])["status"] == "ok"
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0
        for key in keys:
            assert json.loads(conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()[0]) == {"keep": True}
