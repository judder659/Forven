from __future__ import annotations

import json

import pytest

from forven import scanner
from forven.db import get_db
from forven.evidence_quality import stop_issue
from forven.strategies.paper_reconcile import ReconcileAction


@pytest.mark.parametrize("coins", [("ADA", "DOGE"), ("DOGE", "ADA")])
def test_backfill_cannot_close_sibling_on_same_bar(
    forven_db: object, coins: tuple[str, str]
) -> None:
    t = "2026-06-01 04:00:00+00:00"
    strat = {"asset": coins[0], "container_coins": list(coins), "params": {}}
    action = ReconcileAction(
        "open",
        "short",
        t,
        position={
            "entry_price": 12.0,
            "size_fraction": 0.1,
            "entry_bar": 1,
            "stop_price": 13.0,
        },
    )
    scanner._kernel_open_paper_trade(
        "S-TEST", strat, action, sizing_equity=1000, leverage=1.0
    )
    close = ReconcileAction(
        "close",
        "short",
        t,
        trade={
            "entry_price": 2.0,
            "size_fraction": 0.1,
            "exit_price": 2.1,
            "exit_reason": "stop_loss",
            "exit_time": "2026-06-01 08:00:00+00:00",
        },
    )
    leg = {**strat, "asset": coins[1]}
    assert scanner._kernel_close_paper_trade("S-TEST", leg, close)
    assert not scanner._kernel_close_paper_trade("S-TEST", leg, close)
    with get_db() as conn:
        rows = {
            r["asset"]: dict(r)
            for r in conn.execute("SELECT * FROM trades WHERE strategy_id='S-TEST'")
        }
    assert rows[coins[0]]["status"] == "OPEN"
    assert rows[coins[0]]["fill_exit_price"] is None
    assert rows[coins[1]]["fill_exit_price"] == 2.1
    assert json.loads(rows[coins[1]]["signal_data"])["close_reason"] == "stop_loss"


def test_stop_screen_symmetric() -> None:
    info = {
        "close_reason": "stop_loss",
        "late_entry": True,
        "container_coins": ["A", "B"],
        "stop_loss_price": 11.0,
    }
    for exit_price in (1.0, 100.0):
        assert (
            stop_issue(dict(entry_price=10.0, exit_price=exit_price), info)
            == "extreme_stop_price"
        )
    row = dict(entry_price=10.0, exit_price=9.0, direction="short")
    assert stop_issue(row, info) == "inverted_stop"
    assert not stop_issue(row, {**info, "kernel_trail_pct": 0.1})


def test_archived_drawdown_review_is_read_only_and_reproduces_the_event(forven_db: object) -> None:
    from datetime import datetime, timezone

    from forven.forward_audit import recalculate

    with get_db() as conn:
        conn.execute("""INSERT INTO strategies(id,name,symbol,stage,status,created_at)
                        VALUES ('audit','example','BTC/USDT','archived','archived','2026-06-01')""")
        conn.executemany(
            "INSERT INTO strategy_events(strategy_id, from_state, to_state, created_at, reason) "
            "VALUES ('audit',?,?,?,?)",
            [("gauntlet", "paper", "2026-06-02", "started"),
             ("paper", "archived", "2026-06-06", "forward drawdown 50.5% reached 15%")],
        )
        for tid, loss, reason in (("X", -1.0, "stop_loss"), ("Y", -.01, "signal")):
            data = {"pnl_is_equity_fraction": True, "close_reason": reason, "container_weight": .5}
            conn.execute("""INSERT INTO trades(id,strategy,strategy_id,asset,direction,status,execution_type,
                              opened_at,closed_at,pnl_pct,net_pnl_pct,signal_data,entry_price,exit_price,size,pnl_usd)
                         VALUES (?,'audit','audit','BTC','long','CLOSED','paper','2026-06-03','2026-06-04',
                                 ?,?,?,100,?,1,?)""", (tid, loss, loss, json.dumps(data), 1 if tid=="X" else 99, loss*100))
        before = conn.total_changes
        review = recalculate(conn, datetime(2026, 6, 10, tzinfo=timezone.utc))
        assert conn.total_changes == before
        [event] = review["retirement_reviews"]
        assert event["flagged"] == ["X"] and event["reproduced"] is True
        assert event["disposition"] == "review_drawdown" and event["sensitivity_pct"] == .5
        [report] = review["affected_paper_history_all_time"]
        assert report["measured_count"] == 1 and report["gross_pnl_usd"] is None
        assert review["performance_feedback"]["family_decay"] == {}
        assert conn.execute("SELECT stage FROM strategies WHERE id='audit'").fetchone()[0] == "archived"
        conn.execute("UPDATE strategy_events SET reason='forward drawdown 95.0% reached 15%' WHERE to_state='archived'")
        from forven.paper_integrity import retirement_reviews

        [changed] = retirement_reviews(conn, {"X"})
        assert not changed["reproduced"] and changed["disposition"] == "unresolved"
