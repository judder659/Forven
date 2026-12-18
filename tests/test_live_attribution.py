"""Tests for Phase 3 read-only live attribution and exit-lag diagnostics."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from forven import live_attribution
from forven.db import SCHEMA_SQL, get_db, kv_get
from forven.routers import analytics as analytics_router

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)


def _iso(delta_hours: float = 0.0, *, delta_minutes: float = 0.0) -> str:
    return (NOW - timedelta(hours=delta_hours, minutes=delta_minutes)).isoformat()


def _insert_strategy(
    conn: sqlite3.Connection,
    sid: str,
    *,
    stype: str = "orb_v1",
    stage: str = "live_graduated",
) -> None:
    conn.execute(
        """INSERT INTO strategies (id, name, type, runtime_type, symbol, timeframe, stage, status)
           VALUES (?, ?, ?, ?, 'BTC/USDT', '1h', ?, ?)""",
        (sid, f"Strat {sid}", stype, stype, stage, stage),
    )


def _insert_backtest(
    conn: sqlite3.Connection,
    result_id: str,
    strategy_id: str,
    metrics: dict,
    *,
    result_type: str = "backtest",
    config: dict | None = None,
    created_hours_ago: float = 48.0,
) -> None:
    conn.execute(
        """INSERT INTO backtest_results
               (result_id, strategy_id, result_type, symbol, timeframe,
                start_date, end_date, metrics_json, config_json, created_at)
           VALUES (?, ?, ?, 'BTC/USDT', '1h', '2026-01-01', '2026-10-01', ?, ?, ?)""",
        (
            result_id,
            strategy_id,
            result_type,
            json.dumps(metrics),
            json.dumps(config or {}),
            _iso(created_hours_ago),
        ),
    )


def _insert_trade(
    conn: sqlite3.Connection,
    tid: str,
    strategy_id: str,
    *,
    asset: str = "BTC",
    direction: str = "long",
    status: str = "CLOSED",
    execution_type: str = "live",
    net_pnl_pct: float | None = 0.01,
    pnl_usd: float | None = 10.0,
    fees_pct: float | None = 0.001,
    entry_lag_bps: float | None = 5.0,
    exit_lag_bps: float | None = 10.0,
    entry_slippage_bps: float | None = 8.0,
    exit_slippage_bps: float | None = 12.0,
    regime: str | None = "trending",
    close_reason: str | None = "signal",
    opened_at: str | None = None,
    closed_at: str | None = None,
    extra_signal_data: dict | None = None,
) -> None:
    sd = dict(extra_signal_data or {})
    if close_reason is not None:
        sd["close_reason"] = close_reason
    opened = opened_at or _iso(24.0)
    closed = closed_at if closed_at is not None else (_iso(20.0) if status == "CLOSED" else None)
    conn.execute(
        """INSERT INTO trades
               (id, strategy, strategy_id, asset, direction, status, execution_type,
                net_pnl_pct, pnl_usd, fees_pct,
                entry_lag_bps, exit_lag_bps, entry_slippage_bps, exit_slippage_bps,
                regime, signal_data, opened_at, closed_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            tid,
            strategy_id,
            strategy_id,
            asset,
            direction,
            status,
            execution_type,
            net_pnl_pct,
            pnl_usd,
            fees_pct,
            entry_lag_bps,
            exit_lag_bps,
            entry_slippage_bps,
            exit_slippage_bps,
            regime,
            json.dumps(sd) if sd else None,
            opened,
            closed,
        ),
    )


def test_attribution_excludes_incomplete_and_computes_breakdowns(forven_db) -> None:
    """Incomplete NULL emergency closes are counted separately; breakdowns & decay match."""
    with get_db() as conn:
        _insert_strategy(conn, "S1", stype="orb_v1", stage="live_graduated")
        _insert_strategy(conn, "S2", stype="rsi_momentum_v2", stage="probation")
        # S1 confirmation backtest (OOS preferred over top-level)
        _insert_backtest(
            conn,
            "bt-s1",
            "S1",
            {"avg_trade_pct": 0.005, "out_of_sample": {"avg_trade_pct": 0.025}},
        )
        # Newer holdout row MUST be ignored completely
        _insert_backtest(
            conn,
            "bt-s1-holdout",
            "S1",
            {"avg_trade_pct": 0.99, "out_of_sample": {"avg_trade_pct": 0.99}},
            result_type="holdout",
            created_hours_ago=1.0,
        )
        # S2 confirmation backtest (top-level only)
        _insert_backtest(conn, "bt-s2", "S2", {"avg_trade_pct": 0.01})

        # S1: 2 complete closed trades + 1 incomplete emergency close (net_pnl_pct=NULL)
        _insert_trade(
            conn,
            "t1",
            "S1",
            net_pnl_pct=0.01,
            pnl_usd=10.0,
            fees_pct=0.001,
            entry_lag_bps=10.0,
            exit_lag_bps=20.0,
            entry_slippage_bps=15.0,
            exit_slippage_bps=25.0,
            regime="trending",
            close_reason="signal",
        )
        _insert_trade(
            conn,
            "t2",
            "S1",
            net_pnl_pct=0.03,
            pnl_usd=30.0,
            fees_pct=0.002,
            entry_lag_bps=30.0,
            exit_lag_bps=40.0,
            entry_slippage_bps=35.0,
            exit_slippage_bps=45.0,
            regime="trending",
            close_reason="take_profit",
        )
        _insert_trade(
            conn,
            "t3-incomplete",
            "S1",
            net_pnl_pct=None,
            pnl_usd=None,
            fees_pct=None,
            entry_lag_bps=999.0,
            exit_lag_bps=999.0,
            regime="volatile",
            close_reason="kill_switch",
        )

        # S2: 1 complete losing trade
        _insert_trade(
            conn,
            "t4",
            "S2",
            net_pnl_pct=-0.01,
            pnl_usd=-10.0,
            fees_pct=0.003,
            entry_lag_bps=20.0,
            exit_lag_bps=60.0,
            entry_slippage_bps=25.0,
            exit_slippage_bps=65.0,
            regime="range_bound",
            close_reason="stop_loss",
        )

        # Matched paper trade for S1 (must not leak into live overall)
        _insert_trade(
            conn,
            "t5-paper",
            "S1",
            execution_type="paper",
            net_pnl_pct=0.05,
            pnl_usd=50.0,
            regime="trending",
            close_reason="signal",
        )
        # Paper simulation trade MUST be excluded from paper_matched
        _insert_trade(
            conn,
            "t6-paper-sim",
            "S1",
            execution_type="paper",
            net_pnl_pct=-0.50,
            pnl_usd=-500.0,
            extra_signal_data={"paper_test_simulation": 1},
        )
        # Trade outside the 90-day window MUST be excluded
        _insert_trade(
            conn,
            "t7-old",
            "S1",
            net_pnl_pct=0.50,
            pnl_usd=500.0,
            opened_at=_iso(24.0 * 100),
            closed_at=_iso(24.0 * 95),
        )

        report = live_attribution.build_attribution_report_from_conn(conn, days=90, now=NOW)

    overall = report["overall"]
    assert overall["count"] == 3
    assert overall["incomplete_or_unreconciled"] == 1
    assert overall["win_rate"] == pytest.approx(2 / 3, abs=1e-4)
    # (-0.01, 0.01, 0.03) -> mean 0.01, median 0.01
    assert overall["mean_net_pnl_pct"] == pytest.approx(0.01, abs=1e-6)
    assert overall["median_net_pnl_pct"] == pytest.approx(0.01, abs=1e-6)
    assert overall["total_pnl_usd"] == pytest.approx(30.0, abs=1e-2)
    # exit_lag_bps = [20, 40, 60] -> mean 40, median 40, p75 50
    assert overall["mean_exit_lag_bps"] == pytest.approx(40.0)
    assert overall["median_exit_lag_bps"] == pytest.approx(40.0)
    assert overall["p75_exit_lag_bps"] == pytest.approx(50.0)
    assert overall["mean_entry_lag_bps"] == pytest.approx(20.0)
    assert overall["mean_fees_pct"] == pytest.approx(0.002)

    # paper_matched has only t5-paper
    assert report["paper_matched"]["count"] == 1
    assert report["paper_matched"]["mean_net_pnl_pct"] == pytest.approx(0.05)

    # by_close_reason
    assert report["by_close_reason"]["signal"]["count"] == 1
    assert report["by_close_reason"]["signal"]["mean_net_pnl_pct"] == pytest.approx(0.01)
    assert report["by_close_reason"]["stop_loss"]["max_exit_lag_bps"] == pytest.approx(60.0)
    assert report["by_close_reason"]["kill_switch"]["count"] == 0
    assert report["by_close_reason"]["kill_switch"]["incomplete_count"] == 1
    assert report["by_close_reason"]["kill_switch"]["mean_net_pnl_pct"] is None

    # by_regime
    assert report["by_regime"]["trending"]["count"] == 2
    assert report["by_regime"]["trending"]["mean_net_pnl_pct"] == pytest.approx(0.02)
    assert report["by_regime"]["volatile"]["count"] == 0
    assert report["by_regime"]["volatile"]["incomplete_count"] == 1

    # by_strategy
    s1 = report["by_strategy"]["S1"]
    assert s1["count"] == 2
    assert s1["incomplete_count"] == 1
    assert s1["mean_net_pnl_pct"] == pytest.approx(0.02)
    assert s1["median_net_pnl_pct"] == pytest.approx(0.02)
    assert s1["pnl_usd"] == pytest.approx(40.0)
    # round-trip lag: (10+20)=30 and (30+40)=70 -> median 50
    assert s1["median_round_trip_lag_bps"] == pytest.approx(50.0)
    assert s1["bt_avg_trade_pct"] == pytest.approx(0.025)
    assert s1["decay_bps"] == pytest.approx(-50.0)

    s2 = report["by_strategy"]["S2"]
    assert s2["count"] == 1
    assert s2["bt_avg_trade_pct"] == pytest.approx(0.01)
    # (-0.01 - 0.01) * 1e4 = -200 bps
    assert s2["decay_bps"] == pytest.approx(-200.0)

    # by_family (resolve_strategy_family maps orb_v1 -> orb)
    orb = report["by_family"]["orb"]
    assert orb["count"] == 2
    assert orb["incomplete_count"] == 1
    assert orb["bt_avg_trade_pct"] == pytest.approx(0.025)
    assert orb["decay_bps"] == pytest.approx(-50.0)


def test_overlap_pairs_filters_direction_window_coin_and_stage(forven_db) -> None:
    """Only active live/probation same-coin same-direction entries within 60m match."""
    with get_db() as conn:
        _insert_strategy(conn, "A", stage="live_graduated")
        _insert_strategy(conn, "B", stage="probation")
        _insert_strategy(conn, "C_paper", stage="paper")
        _insert_strategy(conn, "D_single", stage="live_graduated")

        # Match 1: BTC long within 30m (BTC vs BTC/USDT normalized)
        _insert_trade(conn, "a1", "A", asset="BTC", direction="long", opened_at=_iso(10, delta_minutes=0))
        _insert_trade(conn, "b1", "B", asset="BTC/USDT", direction="long", opened_at=_iso(10, delta_minutes=30))
        # Match 2: ETH short exactly 60m apart
        _insert_trade(conn, "a2", "A", asset="ETH", direction="short", opened_at=_iso(20, delta_minutes=0))
        _insert_trade(conn, "b2", "B", asset="ETH", direction="short", opened_at=_iso(21, delta_minutes=0))
        # Non-match: opposite direction within 5m
        _insert_trade(conn, "a3", "A", asset="SOL", direction="long", opened_at=_iso(30, delta_minutes=0))
        _insert_trade(conn, "b3", "B", asset="SOL", direction="short", opened_at=_iso(30, delta_minutes=5))
        # Non-match: 61m apart
        _insert_trade(conn, "a4", "A", asset="AVAX", direction="long", opened_at=_iso(40, delta_minutes=0))
        _insert_trade(conn, "b4", "B", asset="AVAX", direction="long", opened_at=_iso(41, delta_minutes=1))
        # Non-match: different coins within 5m
        _insert_trade(conn, "a5", "A", asset="DOGE", direction="long", opened_at=_iso(50, delta_minutes=0))
        _insert_trade(conn, "b5", "B", asset="ARB", direction="long", opened_at=_iso(50, delta_minutes=5))
        # Paper-stage strategy C_paper matching A twice must be ignored
        _insert_trade(conn, "c1", "C_paper", asset="BTC", direction="long", opened_at=_iso(10, delta_minutes=5))
        _insert_trade(conn, "c2", "C_paper", asset="ETH", direction="short", opened_at=_iso(20, delta_minutes=5))
        # Active strategy D_single with only 1 co-entry is below default min_co_entries=2
        _insert_trade(conn, "d1", "D_single", asset="BTC", direction="long", opened_at=_iso(10, delta_minutes=1))
        # Failed live order must be ignored
        _insert_trade(
            conn, "d2", "D_single", asset="ETH", direction="short", status="FAILED", opened_at=_iso(20, delta_minutes=1)
        )

        pairs = live_attribution.compute_overlap_pairs(conn, days=90, now=NOW)

    assert len(pairs) == 1
    pair = pairs[0]
    assert pair["strategy_a"] == "A"
    assert pair["strategy_b"] == "B"
    assert pair["co_entries"] == 2
    # A has 5 entries, B has 5 entries, 2 matched -> union = 8 -> jaccard = 0.25
    assert pair["jaccard_overlap"] == pytest.approx(0.25, abs=1e-4)


def test_refresh_daily_summary_on_empty_db_and_plain_connection(forven_db) -> None:
    """refresh_daily_summary persists JSON on an empty DB; plain connections work without row_factory."""
    summary = live_attribution.refresh_daily_summary(days=30, now=NOW)
    assert summary["window_days"] == 30
    assert summary["overall"]["count"] == 0
    assert summary["overall"]["incomplete_or_unreconciled"] == 0
    assert summary["overall"]["mean_net_pnl_pct"] is None
    assert summary["overlap_pairs"] == []

    stored = kv_get(live_attribution.SUMMARY_KV_KEY)
    assert stored is not None
    assert stored["overall"]["count"] == 0
    assert stored["generated_at"] == NOW.isoformat()

    # Plain sqlite3.Connection with default tuple row_factory
    raw_conn = sqlite3.connect(":memory:")
    try:
        raw_conn.executescript(SCHEMA_SQL)
        report = live_attribution.build_attribution_report_from_conn(raw_conn, days=90, now=NOW)
        assert report["overall"]["count"] == 0
    finally:
        raw_conn.close()


def test_analytics_live_attribution_route_handler(forven_db) -> None:
    """GET /api/analytics/live-attribution is registered and returns the attribution report."""
    matching = [
        route
        for route in analytics_router.router.routes
        if getattr(route, "path", None) == "/api/analytics/live-attribution"
    ]
    assert len(matching) == 1
    assert "GET" in getattr(matching[0], "methods", set())

    payload = analytics_router.get_live_attribution(days=14)
    assert payload["window_days"] == 14
    for key in (
        "overall",
        "by_close_reason",
        "by_regime",
        "by_family",
        "overlap_pairs",
        "by_strategy",
    ):
        assert key in payload
