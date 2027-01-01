"""Tests for the daily P&L calendar backend aggregation and day drill-down."""

from __future__ import annotations

import json

import pytest

from forven.api_domains.trading import read_daily_pnl, read_daily_pnl_trades
from forven.db import get_db


def _insert_trade(
    trade_id: str,
    *,
    closed_at: str | None,
    opened_at: str = "2026-12-01T00:00:00+00:00",
    status: str = "CLOSED",
    execution_type: str = "paper",
    asset: str = "BTC",
    direction: str = "long",
    strategy: str = "S0001",
    entry_price: float = 100.0,
    size: float = 10.0,
    leverage: float = 1.0,
    pnl_usd: float | None = 0.0,
    fees_pct: float | None = None,
    signal_data: dict | None = None,
) -> None:
    # The grouping fixtures use measured, zero-cost paper fills.
    if execution_type.startswith("paper") and fees_pct is None and signal_data is None:
        fees_pct, signal_data = 0, {"funding_usd": 0}
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO trades
            (id, strategy, strategy_id, asset, symbol, direction, entry_price, fill_entry_price,
             size, leverage, status, execution_type, pnl, pnl_usd, fees_pct,
             opened_at, closed_at, created_at, signal_data)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                trade_id,
                strategy,
                strategy,
                asset,
                f"{asset}-USD",
                direction,
                entry_price,
                entry_price,
                size,
                leverage,
                status,
                execution_type,
                pnl_usd,
                pnl_usd,
                fees_pct,
                opened_at,
                closed_at,
                opened_at,
                json.dumps(signal_data) if signal_data is not None else None,
            ),
        )


def test_read_daily_pnl_groups_by_utc_close_date_and_summarizes(forven_db) -> None:
    # Two trades closing on 2026-12-03 UTC -> net +80
    _insert_trade("T1", closed_at="2026-12-03T10:00:00+00:00", pnl_usd=100.0)
    _insert_trade("T2", closed_at="2026-12-03T18:30:00Z", pnl_usd=-20.0)
    # Offset timestamp: 2026-12-04 22:00-04:00 == 2026-12-05 02:00 UTC
    _insert_trade("T3", closed_at="2026-12-04T22:00:00-04:00", pnl_usd=-45.0)
    # Flat (breakeven) day on 2026-12-06
    _insert_trade("T4", closed_at="2026-12-06T12:00:00+00:00", pnl_usd=0.0)
    # Excluded: OPEN, FAILED, and January next year (year-boundary check)
    _insert_trade("T_OPEN", closed_at=None, status="OPEN", pnl_usd=500.0)
    _insert_trade("T_FAIL", closed_at="2026-12-03T12:00:00+00:00", status="FAILED", pnl_usd=-99.0)
    _insert_trade("T_JAN", closed_at="2027-01-01T00:00:00+00:00", pnl_usd=250.0)

    res = read_daily_pnl(month="2026-12", execution_type="paper")
    assert res["month"] == "2026-12"
    assert res["timezone"] == "UTC"
    assert [d["date"] for d in res["days"]] == ["2026-12-03", "2026-12-05", "2026-12-06"]

    day3 = res["days"][0]
    assert day3["net_pnl"] == 80.0
    assert day3["trades"] == 2
    assert day3["wins"] == 1
    assert day3["losses"] == 1
    assert day3["best"] == 100.0
    assert day3["worst"] == -20.0

    summary = res["summary"]
    assert summary["net_pnl"] == 35.0
    assert summary["trades"] == 4
    assert summary["wins"] == 1
    assert summary["losses"] == 2
    assert summary["breakeven"] == 1
    assert summary["trading_days"] == 3
    assert summary["green_days"] == 1
    assert summary["red_days"] == 1
    assert summary["flat_days"] == 1
    assert summary["best_day"] == {"date": "2026-12-03", "net_pnl": 80.0, "trades": 2}
    assert summary["worst_day"] == {"date": "2026-12-05", "net_pnl": -45.0, "trades": 1}
    assert summary["max_abs_day_pnl"] == 80.0


def test_read_daily_pnl_respects_filters_and_net_costs(forven_db) -> None:
    _insert_trade("P1", closed_at="2026-12-10T08:00:00+00:00", execution_type="paper", asset="BTC", pnl_usd=10.0)
    _insert_trade(
        "P2",
        closed_at="2026-12-10T09:00:00+00:00",
        execution_type="paper_challenger",
        asset="SOL",
        direction="short",
        pnl_usd=15.0,
    )
    # Live trade: notional 1000, fees_pct 0.01 -> $10 fee, funding $5 -> net = 100 - 10 - 5 = 85
    _insert_trade(
        "L1",
        closed_at="2026-12-10T11:00:00+00:00",
        execution_type="live",
        asset="BTC",
        entry_price=100.0,
        size=10.0,
        pnl_usd=100.0,
        fees_pct=0.01,
        signal_data={"funding_usd": 5.0, "close_reason": "take_profit"},
    )

    paper = read_daily_pnl(month="2026-12", execution_type="paper")
    assert paper["summary"]["net_pnl"] == 25.0
    assert paper["summary"]["trades"] == 2

    paper_short = read_daily_pnl(month="2026-12", execution_type="paper", direction="short")
    assert paper_short["summary"]["net_pnl"] == 15.0

    live = read_daily_pnl(month="2026-12", execution_type="live")
    assert live["summary"]["gross_pnl"] == 100.0
    assert live["summary"]["net_pnl"] == 85.0

    drill = read_daily_pnl_trades("2026-12-10", execution_type="live")
    assert drill["total"] == 1
    assert drill["trades"][0]["id"] == "L1"
    assert drill["trades"][0]["net_pnl_usd"] == 85.0
    assert drill["trades"][0]["close_reason"] == "take_profit"


def test_daily_pnl_trade_detail_prefers_executed_prices_on_both_legs(forven_db: object) -> None:
    for trade in ("filled", "legacy"):
        _insert_trade(trade, closed_at="2026-12-10T11:30:00+00:00")
    with get_db() as conn:
        conn.execute("UPDATE trades SET exit_price=107, fill_entry_price=NULL WHERE id IN ('legacy','filled')")
        conn.execute("UPDATE trades SET fill_entry_price=101, fill_exit_price=106 WHERE id='filled'")
    rows = read_daily_pnl_trades("2026-12-10", execution_type="paper")["trades"]
    assert {row["id"]: (row["entry_price"], row["exit_price"]) for row in rows} == {
        "filled": (101.0, 106.0), "legacy": (100.0, 107.0),
    }


def test_read_daily_pnl_rejects_invalid_dates(forven_db) -> None:
    with pytest.raises(ValueError, match="YYYY-MM"):
        read_daily_pnl(month="2026-13")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        read_daily_pnl_trades("2026-02-30")
