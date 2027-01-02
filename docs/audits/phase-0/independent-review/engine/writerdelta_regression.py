"""Operator group renewals use the real local book and synthetic account evidence."""
from typing import Any

import pytest

from forven import db, shared_pool, system_pause
from forven.api_domains import trading
from forven.exchange import risk
from forven.portfolio import book, engine_replay, engine_review, pool_access
from forven.portfolio.book import read as read_book
from forven.portfolio.pool_access import equity as read_equity
from tests.test_live_engine_review import pool as pool


@pytest.fixture
def ready(pool: list[str], monkeypatch: pytest.MonkeyPatch) -> str:
    # Restore the local account checks mocked in the project's fixture.
    monkeypatch.setattr(book, "read", read_book)
    monkeypatch.setattr(pool_access, "equity", read_equity)
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: False)
    now = db._now()
    wallet = dict(accountValue=100, totalMarginUsed=0, totalNtlPos=0)
    account = dict(**wallet, network="mainnet", account_scope="fixture", source="exchange",
                   entry_wallets={"main": wallet}, exposure_verified=True, synced_at=now)
    db.kv_set("daemon_state", dict(
        running=True, exchange_account=account, account_equity=100, last_tick_ts=now,
        exchange_positions_synced_at=now, last_mark_check_at=now, last_reconcile=now,
        last_reconcile_scope="fixture", recovery_network="mainnet", recovery_status="ok",
        last_reconcile_status="ok", reconciliation_issues=0,
    ))
    grants = db.kv_get(pool_access.APPROVALS)
    with db.get_db() as conn:
        for sid in pool:
            grants[sid]["scope"] = pool_access.account(conn)
    db.kv_set(pool_access.APPROVALS, grants)
    db.kv_set("forven:settings", {"live_allocator": "pool", "live_netting_enabled": True})
    assert engine_replay.run_pass() == 2
    view = engine_review.overview()
    assert view["review_id"] and view["network"] == "mainnet", view
    return view["review_id"]


@pytest.mark.parametrize("case", ["unchanged", "armed", "tripped", "paused", "risk", "routing", "inventory"])
def test_operator_hold_and_stale_approval(ready: str, pool: list[str], case: str) -> None:
    before = db.kv_get(pool_access.APPROVALS)
    if case == "armed":
        assert risk.kill_switch_auto_enabled()
        risk.set_kill_switch_enabled(True)
        assert risk.kill_switch_auto_enabled()
    elif case == "tripped":
        db.kv_set("risk_state", {"kill_switch_active": True})
    elif case == "paused":
        system_pause.set_system_paused(True)
    elif case in ("risk", "routing"):
        updates: dict[str, Any] = ({"live_hard_max_order_notional_pct": 10}
                                   if case == "risk" else {"live_netting_enabled": False})
        db.kv_set("forven:settings", {**db.kv_get("forven:settings"), **updates})
    elif case == "inventory":
        state = db.kv_get("daemon_state")
        account = state["exchange_account"]
        account["totalNtlPos"] = account["entry_wallets"]["main"]["totalNtlPos"] = 10
        db.kv_set("daemon_state", state)
        with db.kv_read_scope() as conn:
            conn.execute("BEGIN")
            with pytest.raises(ValueError, match="inventory_incomplete"):
                shared_pool.reviewed_sizing(conn, pool[0], network="mainnet", account_scope="fixture",
                                           book="main", routed_equity=None, authorized_slice=20, netted=True)
    assert risk.is_trading_allowed()[0] is (case not in ("paused", "tripped"))
    view = engine_review.overview()
    if case == "armed":
        ready = view["review_id"] or ready  # A fresh review is also acceptable.
    try:
        count = engine_review.approve(ready, engine_review.CONFIRM)
    except ValueError:
        count = 0
    changed = sum(db.kv_get(pool_access.APPROVALS)[sid] != before[sid] for sid in pool)
    expected = 2 if case in ("unchanged", "armed") else 0
    assert (view["review_id"] == ready, count, changed) == (bool(expected), expected, expected)
