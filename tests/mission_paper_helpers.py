"""Deterministic, disposable paper book for Phase 3 observation and proposal tests."""

import json
import sqlite3
from datetime import datetime, timedelta

from forven.strategies.execution_kernel import cost_breakdown_usd

A, B, C = "S81001", "S81002", "S81003"


def fill_terms(size: float, side: str, net: float, funding: float = 0) -> tuple[float, dict]:
    """Solve for a fill at the requested net return, including both cost legs."""
    sign = 1 if side == "long" else -1
    drag = (4.5 + 2) / 10_000
    exit_price = 100 * (sign + drag + (net - funding) / size) / (sign - drag)
    return exit_price, {
        "direction": side, "source": "scanner.kernel", "kernel_size_fraction": size,
        "sizing_filled_units": size, "sizing_notional_usd": size * 100, "sizing_margin_usd": size * 100,
        "sizing": {"method": "kernel", "units": size, "size_fraction": size, "portfolio_equity": 100, "leverage": 1},
        "funding_cost_pct": funding,
        **cost_breakdown_usd(equity_at_entry=100, leverage=1, size_fraction=size, fee_bps=4.5, slippage_bps=2,
                             net_pnl_usd=round(net * 100, 4), funding_gain_pct=funding,
                             exit_notional_ratio=exit_price / 100),
    }


def change_fills(
    conn: sqlite3.Connection, sid: str, start: str = "", *, direction: str | None = None,
    size: float | None = None, returns: list[float] | None = None, funding: float = 0,
) -> None:
    rows = conn.execute(
        "SELECT id,direction,size,net_pnl_pct,signal_data FROM trades "
        "WHERE strategy_id=? AND opened_at>=? ORDER BY opened_at", (sid, start),
    ).fetchall()
    if returns is not None:
        assert len(returns) == len(rows)
    for i, (tid, side, units, net, raw) in enumerate(rows):
        side = direction or side
        units = units if size is None else size
        net = net if returns is None else returns[i]
        exit_price, terms = fill_terms(units, side, net, funding)
        conn.execute(
            "UPDATE trades SET direction=?,size=?,net_pnl_pct=?,pnl_usd=?,exit_price=?,fill_exit_price=?,"
            "signal_data=? WHERE id=?",
            (side, units, net, round(net * 100, 4), round(exit_price, 8), exit_price,
             json.dumps({**json.loads(raw), **terms}), tid),
        )


def seed_book(conn: sqlite3.Connection, as_of: str, windows: int = 2) -> None:
    """Two profitable near-duplicates plus a third strategy with distinct coverage."""
    start = datetime.fromisoformat(as_of) - timedelta(weeks=windows)
    admission = (start - timedelta(days=1)).isoformat()
    costs = {"fee_bps": 4.5, "slippage_bps": 2.0, "include_funding": True}
    base = [3, 2, -4, -1, 3, -1, 5, 1, -2, -1, 1, 2, 1, 3]
    hedge = [-1, 1, 5, 2, -2, 0, -2, -1, 4, 3, 0, -2, 1, -1]
    for sid, symbol, size, side in [
        (A, "BTC", 0.375, "long"), (B, "BTC", 0.375, "long"), (C, "ETH", 0.25, "short"),
    ]:
        conn.execute(
            "INSERT INTO strategies(id,name,symbol,timeframe,status,stage,created_at) "
            "VALUES(?,?,?,'1h','paper','paper',?)", (sid, sid, symbol, admission),
        )
        result_id = f"confirmed-{sid}"
        confirmation = {
            "verified": True, "result_id": result_id,
            "contract": {**costs, "timeframe": "1h", "asset": symbol, "engine_version": 14,
                         "leverage": 1, "trade_mode": "both"},
        }
        conn.execute(
            "INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at,details_json) "
            "VALUES(?,'gauntlet','paper',?,?)",
            (sid, admission, json.dumps({"execution_validation": confirmation})),
        )
        regime = "volatile" if sid == C else "trend_up"
        for hour in range(7 * 24 * windows):
            ts = (start + timedelta(hours=hour)).isoformat()
            entry = hour % 12 == 1
            conn.execute(
                "INSERT INTO scanner_signal_results(strategy_id,ts,symbol,signal_type,matched,"
                "executed,price,block_reason,metrics_json) VALUES(?,?,?,?,?,?,100,?,?)",
                (sid, ts, symbol, "entry" if entry else "evaluate", int(entry), int(entry),
                 None if entry else "no_signal", json.dumps({
                     "timeframe": "1h", "environment": "paper", "price_source": "candle_close",
                     "simulation": False, "paper_test_simulation": False, "forced_test_signal": False,
                     "bar_time": (start + timedelta(hours=hour - 1)).isoformat(),
                     **({"regime": regime} if entry else {}),
                 })),
            )
            if not entry:
                continue
            index = (hour // 12) % 14
            net = (hedge if sid == C else base)[index] / 1000
            opened = start + timedelta(hours=hour, minutes=20 if sid == B else 0)
            closed = opened + timedelta(hours=3)
            exit_price, terms = fill_terms(size, side, net)
            signal = {
                "kernel_managed": True, "kernel_regime": regime, "pnl_is_equity_fraction": True,
                "kernel_entry_time": opened.isoformat(), "kernel_equity_at_entry": 100.0,
                "validation_result_id": result_id, "validation_timeframe": "1h", "funding_complete": True,
                "execution_assumptions": costs, **terms,
            }
            conn.execute(
                "INSERT INTO trades(id,strategy_id,strategy,asset,direction,entry_price,size,leverage,"
                "pnl_usd,net_pnl_pct,status,execution_type,timeframe,source,signal_data,"
                "opened_at,closed_at,created_at,fill_entry_price,exit_price,fill_exit_price) "
                "VALUES(?,?,?,?,?,100,?,1,?,?,'CLOSED','paper','1h','scanner',?,?,?,?,100,?,?)",
                (f"{sid}-{ts}", sid, sid, symbol, side, size, net * 100, net, json.dumps(signal),
                 opened.isoformat(), closed.isoformat(), opened.isoformat(), round(exit_price, 8), exit_price),
            )
