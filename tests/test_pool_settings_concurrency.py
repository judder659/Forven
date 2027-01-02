"""An overlapping pool edit must preserve the operator's wallet routing."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from threading import Event

import pytest

from forven import db, live_netting
from forven.routers.live_netting import SharedPoolSettingsBody, update_shared_pool_settings


def test_pool_save_merges_after_pending_network_change(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "forven:settings"
    db.kv_set(key, {"hyperliquid_testnet": False})
    changed = {"hyperliquid_testnet": True, "max_drawdown_pct": 12}
    write_attempted = Event()
    connect = db._connect_db

    def trace(timeout: float, isolation_level: str | None = "") -> sqlite3.Connection:
        conn = connect(timeout, isolation_level)
        conn.set_trace_callback(lambda sql: write_attempted.set() if sql.startswith("BEGIN") else None)
        return conn

    def status() -> dict:
        # A separate writer must be able to see the committed edit before
        # status lookup does any potentially slow work.
        with db.kv_write_scope(timeout_seconds=0.25):
            return {"observed": db.kv_get(key)}

    monkeypatch.setattr(live_netting, "status", status)
    with ThreadPoolExecutor(max_workers=1) as worker:
        with db.kv_write_scope():
            db.kv_set(key, changed)
            # The first writer is still open. A read before taking the pool
            # writer would see the old network and later overwrite this save.
            monkeypatch.setattr(db, "_connect_db", trace)
            pending = worker.submit(
                update_shared_pool_settings,
                SharedPoolSettingsBody(sizing_share_pct=8, max_total_risk_pct=3),
            )
            assert write_attempted.wait(5)
        result = pending.result(timeout=5)

    edits = {"live_pool_sizing_share_pct": 8.0, "live_pool_max_total_risk_pct": 3.0}
    assert result["updated"] == edits
    expected = {**changed, **edits, "live_max_total_open_risk_pct": 3.0}
    assert result["observed"] == db.kv_get(key) == expected
