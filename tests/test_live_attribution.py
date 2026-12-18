"""Tests for Phase 3 read-only live attribution and exit-lag diagnostics."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from forven import live_attribution, probation_costs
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
    sd = {
        "validation_result_id": f"bt-{strategy_id.lower()}",
        "validation_timeframe": "1h",
        "kernel_managed": True,
        "kernel_backtest_size_fraction": 1,
        "kernel_size_fraction": 1,
        "funding_complete": True,
        "funding_usd": 0.0,
        "pnl_is_equity_fraction": execution_type == "paper",
        **(extra_signal_data or {}),
    }
    # One unit at 1x, $1,000 margin. Live net must reconcile to both fills and costs.
    sign = 1 if direction == "long" else -1
    exit_price = 1000 + sign * (1000 * ((net_pnl_pct or 0) + (fees_pct or 0)) + (sd["funding_usd"] or 0))
    if close_reason is not None:
        sd["close_reason"] = close_reason
    opened = opened_at or _iso(24.0)
    closed = closed_at if closed_at is not None else (_iso(20.0) if status == "CLOSED" else None)
    conn.execute(
        """INSERT INTO trades
               (id, strategy, strategy_id, asset, direction, status, execution_type,
                net_pnl_pct, pnl_usd, fees_pct,
                entry_lag_bps, exit_lag_bps, entry_slippage_bps, exit_slippage_bps,
                regime, signal_data, opened_at, closed_at,
                timeframe, fill_entry_price, fill_exit_price, size, leverage)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '1h', 1000, ?, 1, 1)""",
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
            exit_price,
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

        for kind, opened, extra in (
            ("future", _iso(-2), {}),
            ("sim", _iso(15), {"paper_test_simulation": True}),
            ("forced", _iso(17), {"forced_test_signal": 1}),
        ):
            for sid in ("A", "B"):
                _insert_trade(conn, f"{sid}-{kind}", sid, asset="ATOM", opened_at=opened,
                              status="OPEN" if kind == "future" else "CLOSED", extra_signal_data=extra)

        pairs = live_attribution.compute_overlap_pairs(conn, days=90, now=NOW)

    assert len(pairs) == 1
    pair = pairs[0]
    assert pair["strategy_a"] == "A"
    assert pair["strategy_b"] == "B"
    assert pair["family_a"] == pair["family_b"] == "orb"
    assert pair["co_entries"] == 2
    # A has 5 entries, B has 5 entries, 2 matched -> union = 8 -> jaccard = 0.25
    assert pair["jaccard_overlap"] == pytest.approx(0.25, abs=1e-4)


def test_refresh_daily_summary_on_empty_db_and_plain_connection(forven_db) -> None:
    """refresh_daily_summary persists JSON on an empty DB; plain connections work without row_factory."""
    summary = live_attribution.refresh_daily_summary(days=30, now=NOW)
    assert summary["schema_version"] == live_attribution.SUMMARY_SCHEMA_VERSION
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


def test_missing_or_conflicting_costs_are_excluded_and_gross_is_never_summed(forven_db) -> None:
    with get_db() as conn:
        _insert_strategy(conn, "S1")
        _insert_trade(conn, "good", "S1", pnl_usd=12, extra_signal_data={"funding_usd": 1})
        _insert_trade(conn, "bad-funding", "S1", extra_signal_data={"funding_complete": False})
        _insert_trade(conn, "missing-funding", "S1", extra_signal_data={"funding_usd": None})
        _insert_trade(conn, "incomplete", "S1", extra_signal_data={"close_incomplete": True})
        _insert_trade(conn, "partial", "S1", extra_signal_data={"partial_close": True})
        _insert_trade(conn, "unverified", "S1", extra_signal_data={"netting": True})
        _insert_trade(conn, "conflict", "S1")
        conn.execute("UPDATE trades SET fill_exit_price=1234 WHERE id='conflict'")
        report = live_attribution.build_attribution_report_from_conn(conn, now=NOW)
    assert report["overall"]["count"] == 1
    assert report["overall"]["exclusion_counts"] == {
        "incomplete_funding": 1, "unresolved_execution": 2, "unverified_costs": 3,
    }
    assert report["overall"]["cost_basis_counts"] == {"reconciled_modeled_fees": 1}
    assert report["overall"]["total_pnl_usd"] == report["by_strategy"]["S1"]["pnl_usd"] == 10
    assert report["by_family"]["orb"]["total_pnl_usd"] == 10


def test_netted_receipts_must_match_the_current_trade_and_account(
    forven_db, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(probation_costs, "_account", lambda: (True, "a"))
    with get_db() as conn:
        _insert_strategy(conn, "S1")
        _insert_trade(conn, "net", "S1", net_pnl_pct=None, fees_pct=None, pnl_usd=50, extra_signal_data={
            "netting": True, "netting_account": "a", "netting_close_account": "a",
            "entry_exchange_order_id": "123", "exit_exchange_order_id": "456",
        })
        conn.execute("UPDATE trades SET fill_exit_price=1050 WHERE id='net'")
        trade = dict(conn.execute("SELECT * FROM trades WHERE id='net'").fetchone())
        probation_costs.attach(conn, "S1", [trade])
        source = trade["cost_source"]
        costs = {"ok": True, "net_usd": 42, "fees_usd": 3, "funding_usd": 5}
        receipt = {"source": source, "costs": costs, "checksum": probation_costs._digest([source, costs])}
        conn.execute("INSERT INTO kv(key,value) VALUES (?,?)",
                     (probation_costs._KEY + "S1", json.dumps({"net": receipt})))

        def overall() -> dict:
            return live_attribution.build_attribution_report_from_conn(conn, now=NOW)["overall"]

        valid = overall()
        assert valid["cost_basis_counts"] == {"verified_venue_costs": 1}
        assert valid["total_pnl_usd"] == 42
        assert valid["mean_net_pnl_pct"] == pytest.approx(0.042)
        assert valid["mean_fees_pct"] == pytest.approx(0.003)
        monkeypatch.setattr(probation_costs, "_account", lambda: (True, "other"))
        assert overall()["count"] == 0
        monkeypatch.setattr(probation_costs, "_account", lambda: (True, "a"))
        conn.execute("UPDATE trades SET fill_exit_price=1051 WHERE id='net'")
        assert overall()["total_pnl_usd"] is None


def test_decay_pairs_original_confirmations_at_backtest_size_only(forven_db) -> None:
    with get_db() as conn:
        _insert_strategy(conn, "S1")
        _insert_backtest(conn, "first", "S1", {"avg_trade_pct": 0.01}, created_hours_ago=100)
        _insert_backtest(conn, "second", "S1", {"avg_trade_pct": 0.04})
        _insert_backtest(conn, "future", "S1", {"avg_trade_pct": 0.09}, created_hours_ago=1)
        _insert_backtest(conn, "private", "S1", {"avg_trade_pct": 0.20}, result_type="holdout")
        _insert_trade(conn, "old", "S1", net_pnl_pct=0.08, extra_signal_data={
            "validation_result_id": "first", "kernel_backtest_size_fraction": 0.25,
            "kernel_size_fraction": 0.0625, "kernel_requested_size_fraction": 0.5,
        })
        _insert_trade(conn, "new", "S1", net_pnl_pct=0.03, extra_signal_data={"validation_result_id": "second"})
        for rid in ("future", "private", "missing", None):
            _insert_trade(conn, f"ignored-{rid}", "S1", net_pnl_pct=-0.5, extra_signal_data={"validation_result_id": rid})
        _insert_trade(conn, "old-sizing", "S1", net_pnl_pct=-0.5, extra_signal_data={
            "validation_result_id": "first", "kernel_backtest_size_fraction": None,
            "kernel_requested_size_fraction": 0.5,
        })
        report = live_attribution.build_attribution_report_from_conn(conn, now=NOW)
    for group in (report["by_strategy"]["S1"], report["by_family"]["orb"]):
        assert group["count"] == 7
        assert group["decay_count"] == 2
        assert group["bt_avg_trade_pct"] == pytest.approx(0.025)
        assert group["live_at_backtest_size_pct"] == pytest.approx(0.025)
        assert group["decay_bps"] == 0


def test_paper_matching_requires_coin_timeframe_and_version_and_normalizes_equity(forven_db) -> None:
    with get_db() as conn:
        _insert_strategy(conn, "S1")
        _insert_trade(conn, "live", "S1")
        _insert_trade(conn, "right", "S1", asset="BTC/USDT", execution_type="paper",
                      extra_signal_data={"kernel_size_fraction": 0.25})
        _insert_trade(conn, "coin", "S1", asset="ETH", execution_type="paper")
        _insert_trade(conn, "tf", "S1", execution_type="paper", extra_signal_data={"validation_timeframe": "4h"})
        conn.execute("UPDATE trades SET timeframe='4h' WHERE id='tf'")
        _insert_trade(conn, "other", "S1", execution_type="paper", extra_signal_data={"validation_result_id": "old"})
        _insert_trade(conn, "incomplete", "S1", execution_type="paper", extra_signal_data={"funding_complete": False})
        matched = live_attribution.build_attribution_report_from_conn(conn, now=NOW)["paper_matched"]
    assert matched["count"] == 1
    assert matched["unmatched_count"] == 3
    assert matched["exclusion_counts"] == {"incomplete_funding": 1}
    assert matched["mean_net_pnl_pct"] == pytest.approx(0.04)


def test_decay_preserves_historical_confirmation_and_rejects_unpassed_or_conflicting_results(forven_db) -> None:
    from forven.gauntlet.store import init_gauntlet_schema

    with get_db() as conn:
        init_gauntlet_schema(conn)
        _insert_strategy(conn, "S1")
        for version, rid in enumerate(("old", "new"), start=1):
            _insert_backtest(conn, rid, "S1", {"avg_trade_pct": 0.01 * version})
            conn.execute(
                """INSERT INTO gauntlet_workflows (id, strategy_id, definition_version, created_at, updated_at)
                   VALUES (?, 'S1', ?, ?, ?)""", (rid, version, _iso(48), _iso(48)),
            )
            conn.execute(
                """INSERT INTO gauntlet_steps
                       (id, workflow_id, step_key, status, order_index, result_id, updated_at)
                   VALUES (?, ?, 'confirmation_backtest', 'passed', 1, ?, ?)""", (rid, rid, rid, _iso(48)),
            )
        _insert_trade(conn, "observed", "S1", extra_signal_data={"validation_result_id": "old"})

        def stats() -> dict:
            return live_attribution.build_attribution_report_from_conn(conn, now=NOW)["by_strategy"]["S1"]

        assert stats()["bt_avg_trade_pct"] == 0.01
        conn.execute("UPDATE gauntlet_steps SET status='failed' WHERE id='old'")
        assert stats()["decay_count"] == 0
        conn.execute("UPDATE gauntlet_steps SET status='passed', output_json=? WHERE id='old'",
                     (json.dumps({"result_id": "new"}),))
        assert stats()["decay_bps"] is None
