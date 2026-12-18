"""Tests for Phase 8 paper-only, read-only maker-order shadow evaluator."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from forven import maker_shadow
from forven.db import SCHEMA_SQL
from forven.routers import paper as paper_router

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
REPO_ROOT = Path(__file__).resolve().parents[1]


def _iso(delta_hours: float = 0.0) -> str:
    return (NOW - timedelta(hours=delta_hours)).isoformat()


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    return conn


def _insert_trade(
    conn: sqlite3.Connection,
    tid: str,
    *,
    asset: str = "BTC",
    symbol: str | None = None,
    direction: str = "long",
    entry_price: float | None = 100.0,
    signal_entry_price: float | None = None,
    net_pnl_pct: float | None = 0.01,
    pnl_usd: float | None = 10.0,
    status: str = "CLOSED",
    execution_type: str = "paper",
    timeframe: str | None = "4h",
    opened_at: str | None = None,
    closed_at: str | None = None,
    signal_data: str | dict[str, Any] | None = None,
) -> None:
    sd_raw = json.dumps(signal_data) if isinstance(signal_data, dict) else signal_data
    opened = opened_at if opened_at is not None else _iso(24.0)
    closed = closed_at
    if closed is None and status == "CLOSED":
        closed = (datetime.fromisoformat(opened) + timedelta(hours=4)).isoformat()
    conn.execute(
        """INSERT INTO trades (
               id, strategy, strategy_id, asset, symbol, direction,
               entry_price, signal_entry_price, net_pnl_pct, pnl_usd,
               status, execution_type, timeframe, opened_at, closed_at, signal_data
           ) VALUES (?, 'S1', 'S1', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            tid,
            asset,
            symbol,
            direction,
            entry_price,
            signal_entry_price,
            net_pnl_pct,
            pnl_usd,
            status,
            execution_type,
            timeframe,
            opened,
            closed,
            sd_raw,
        ),
    )


class TestSimulateMakerEntry:
    def test_long_strict_cross_vs_touch_only(self) -> None:
        touch_bar = [{"low": 100.0, "high": 105.0}]
        cross_bar = [{"low": 99.99, "high": 105.0}]
        above_bar = [{"low": 100.01, "high": 105.0}]

        assert maker_shadow.simulate_maker_entry("long", 100.0, touch_bar, strict_cross=True) is False
        assert maker_shadow.simulate_maker_entry("long", 100.0, touch_bar, strict_cross=False) is True
        assert maker_shadow.simulate_maker_entry("long", 100.0, cross_bar, strict_cross=True) is True
        assert maker_shadow.simulate_maker_entry("long", 100.0, above_bar, strict_cross=False) is False

    def test_short_strict_cross_vs_touch_only(self) -> None:
        touch_bar = [{"low": 95.0, "high": 100.0}]
        cross_bar = [{"low": 95.0, "high": 100.01}]
        below_bar = [{"low": 95.0, "high": 99.99}]

        assert maker_shadow.simulate_maker_entry("short", 100.0, touch_bar, strict_cross=True) is False
        assert maker_shadow.simulate_maker_entry("short", 100.0, touch_bar, strict_cross=False) is True
        assert maker_shadow.simulate_maker_entry("short", 100.0, cross_bar, strict_cross=True) is True
        assert maker_shadow.simulate_maker_entry("short", 100.0, below_bar, strict_cross=False) is False

    def test_side_aliases_multiple_bars_and_invalid_inputs(self) -> None:
        bars = [{"low": 102.0, "high": 105.0}, {"low": 98.0, "high": 101.0}]
        assert maker_shadow.simulate_maker_entry("BUY", 100.0, bars) is True
        assert maker_shadow.simulate_maker_entry("SELL", 106.0, bars) is False
        assert maker_shadow.simulate_maker_entry("long", 100.0, []) is False
        assert maker_shadow.simulate_maker_entry("long", 0.0, bars) is False
        assert maker_shadow.simulate_maker_entry("long", float("nan"), bars) is False
        assert maker_shadow.simulate_maker_entry("long", 100.0, [{"low": "bad"}, {"high": 105.0}]) is False

        with pytest.raises(ValueError, match="Unsupported trade side"):
            maker_shadow.simulate_maker_entry("flat", 100.0, bars)


class TestEvaluateMakerShadow:
    def test_adverse_selection_when_only_losers_fill(self) -> None:
        conn = _make_conn()
        # Two winning longs that run away (never dip below 100), two losing longs that dip through 100.
        t1, t2, t3, t4 = _iso(40), _iso(32), _iso(24), _iso(16)
        _insert_trade(conn, "w1", direction="long", entry_price=100.0, net_pnl_pct=0.02, pnl_usd=20.0, opened_at=t1)
        _insert_trade(conn, "w2", direction="long", entry_price=100.0, net_pnl_pct=0.02, pnl_usd=20.0, opened_at=t2)
        _insert_trade(conn, "l1", direction="long", entry_price=100.0, net_pnl_pct=-0.01, pnl_usd=-10.0, opened_at=t3)
        _insert_trade(conn, "l2", direction="long", entry_price=100.0, net_pnl_pct=-0.01, pnl_usd=-10.0, opened_at=t4)

        bars_by_open = {
            ("BTC", t1): [{"low": 100.0, "high": 104.0}],  # touch only -> unfilled
            ("BTC", t2): [{"low": 100.5, "high": 104.0}],  # never touched -> unfilled
            ("BTC", t3): [{"low": 98.0, "high": 101.0}],   # filled loser
            ("BTC", t4): [{"low": 97.0, "high": 101.0}],   # filled loser
        }

        res = maker_shadow.evaluate_maker_shadow_from_conn(
            conn,
            days=30,
            bar_loader=lambda asset, opened_at: bars_by_open[(asset, opened_at)],
            now=NOW,
        )

        # Fee saving = (4.5 - 1.5) / 1e4 = 0.0003 per filled trade.
        # Taker sum = 0.02 + 0.02 - 0.01 - 0.01 = 0.02 (mean = 0.005).
        # Filled taker sum = -0.02 (mean = -0.01).
        # Adverse selection = (-0.01 - 0.005) * 1e4 = -150.0 bps.
        # Maker sum = 0 + 0 + (-0.01 + 0.0003) * 2 = -0.0194.
        assert res["total_evaluated"] == 4
        assert res["trades_without_bar_data"] == 0
        assert res["filled_count"] == 2
        assert res["fill_rate_pct"] == 50.0
        assert res["missed_count"] == 2
        assert res["missed_winners"] == 2
        assert res["missed_winner_pnl_pct"] == pytest.approx(0.04)
        assert res["missed_losers"] == 0
        assert res["missed_loser_pnl_pct"] == 0.0
        assert res["missed_net_pnl_pct"] == pytest.approx(0.04)
        assert res["taker_sum_pnl_pct"] == pytest.approx(0.02)
        assert res["taker_sum_pnl_usd"] == pytest.approx(20.0)
        assert res["maker_sum_pnl_pct"] == pytest.approx(-0.0194)
        assert res["maker_sum_pnl_pct"] < res["taker_sum_pnl_pct"]
        assert res["delta_pnl_pct"] == pytest.approx(-0.0394)
        assert res["adverse_selection_bps"] == pytest.approx(-150.0)
        assert res["recommendation"] == "insufficient_sample"

    def test_offset_bps_adjusts_limit_and_return(self) -> None:
        conn = _make_conn()
        t_long, t_short, t_miss = _iso(24), _iso(20), _iso(16)
        _insert_trade(conn, "l1", direction="long", entry_price=100.0, net_pnl_pct=0.01, opened_at=t_long)
        _insert_trade(conn, "s1", direction="short", entry_price=200.0, net_pnl_pct=0.01, opened_at=t_short)
        _insert_trade(conn, "l_miss", direction="long", entry_price=100.0, net_pnl_pct=-0.02, opened_at=t_miss)

        # offset_bps = 10 -> long limit = 99.9, short limit = 200.2
        bars = {
            ("BTC", t_long): [{"low": 99.89, "high": 101.0}],   # fills (< 99.9)
            ("BTC", t_short): [{"low": 198.0, "high": 200.21}], # fills (> 200.2)
            ("BTC", t_miss): [{"low": 99.95, "high": 101.0}],   # misses (>= 99.9)
        }
        res = maker_shadow.evaluate_maker_shadow_from_conn(
            conn,
            offset_bps=10.0,
            bar_loader=lambda a, o: bars[(a, o)],
            now=NOW,
        )
        # Entry improvement = (3.0 + 10.0) / 1e4 = 0.0013 per filled trade.
        assert res["filled_count"] == 2
        assert res["missed_count"] == 1
        assert res["missed_losers"] == 1
        assert res["missed_loser_pnl_pct"] == pytest.approx(-0.02)
        assert res["missed_net_pnl_pct"] == pytest.approx(-0.02)
        assert res["taker_sum_pnl_pct"] == pytest.approx(0.0)
        assert res["maker_sum_pnl_pct"] == pytest.approx(0.0226)
        assert res["delta_pnl_pct"] == pytest.approx(0.0226)

        with pytest.raises(ValueError, match="offset_bps"):
            maker_shadow.evaluate_maker_shadow_from_conn(conn, offset_bps=-1.0, bar_loader=lambda a, o: [])

    def test_missing_bar_data_is_tracked_and_never_guessed(self) -> None:
        conn = _make_conn()
        t_ok, t_empty, t_none = _iso(24), _iso(20), _iso(16)
        _insert_trade(conn, "ok", net_pnl_pct=0.01, opened_at=t_ok)
        _insert_trade(conn, "empty", net_pnl_pct=0.05, opened_at=t_empty)
        _insert_trade(conn, "none", net_pnl_pct=-0.05, opened_at=t_none)

        def loader(_asset: str, opened_at: str) -> list[dict[str, float]] | None:
            if opened_at == t_ok:
                return [{"low": 95.0, "high": 105.0}]
            if opened_at == t_empty:
                return []
            return None

        res = maker_shadow.evaluate_maker_shadow_from_conn(conn, bar_loader=loader, now=NOW)
        assert res["total_evaluated"] == 1
        assert res["trades_without_bar_data"] == 2
        assert res["filled_count"] == 1
        assert res["missed_count"] == 0
        assert res["fill_rate_pct"] == 100.0
        assert res["taker_sum_pnl_pct"] == pytest.approx(0.01)

        # All missing -> no evaluated trades, fill_rate_pct & adverse_selection_bps are None.
        res_none = maker_shadow.evaluate_maker_shadow_from_conn(conn, bar_loader=lambda _a, _o: [], now=NOW)
        assert res_none["total_evaluated"] == 0
        assert res_none["trades_without_bar_data"] == 3
        assert res_none["fill_rate_pct"] is None
        assert res_none["adverse_selection_bps"] is None
        assert res_none["recommendation"] == "insufficient_sample"

    def test_excludes_live_non_4h_open_stale_and_diagnostic_trades(self) -> None:
        conn = _make_conn()
        # Included: paper and paper_challenger 4h closed within 30d.
        _insert_trade(conn, "p1", execution_type="paper", timeframe="4h", opened_at=_iso(24))
        _insert_trade(
            conn,
            "pc1",
            execution_type="paper_challenger",
            timeframe="4H",
            entry_price=None,
            signal_entry_price=100.0,
            opened_at=_iso(20),
        )
        # Excluded rows:
        _insert_trade(conn, "live1", execution_type="live", timeframe="4h", opened_at=_iso(24))
        _insert_trade(conn, "sim1", execution_type="simulation", timeframe="4h", opened_at=_iso(24))
        _insert_trade(conn, "tf1h", execution_type="paper", timeframe="1h", opened_at=_iso(24))
        _insert_trade(conn, "tf15m", execution_type="paper", timeframe="15m", opened_at=_iso(24))
        _insert_trade(conn, "tfnull", execution_type="paper", timeframe=None, opened_at=_iso(24))
        _insert_trade(conn, "open1", execution_type="paper", status="OPEN", timeframe="4h", opened_at=_iso(24))
        _insert_trade(
            conn,
            "old1",
            execution_type="paper",
            timeframe="4h",
            opened_at=_iso(24 * 40),
            closed_at=_iso(24 * 35),
        )
        _insert_trade(
            conn,
            "diag_sim",
            execution_type="paper",
            timeframe="4h",
            opened_at=_iso(24),
            signal_data={"paper_test_simulation": 1},
        )
        _insert_trade(
            conn,
            "diag_forced",
            execution_type="paper",
            timeframe="4h",
            opened_at=_iso(24),
            signal_data={"forced_test_signal": True},
        )
        _insert_trade(
            conn,
            "diag_badjson",
            execution_type="paper",
            timeframe="4h",
            opened_at=_iso(24),
            signal_data="{not-json",
        )
        _insert_trade(conn, "no_pnl", execution_type="paper", timeframe="4h", net_pnl_pct=None, opened_at=_iso(24))
        _insert_trade(conn, "no_price", execution_type="paper", timeframe="4h", entry_price=None, opened_at=_iso(24))
        _insert_trade(conn, "no_open", execution_type="paper", timeframe="4h", opened_at="", closed_at=_iso(20))

        res = maker_shadow.evaluate_maker_shadow_from_conn(
            conn,
            days=30,
            timeframe="4h",
            bar_loader=lambda _a, _o: [{"low": 99.0, "high": 101.0}],
            now=NOW,
        )
        assert res["total_evaluated"] == 2
        assert res["filled_count"] == 2

    def test_timeout_bars_window_is_respected(self) -> None:
        conn = _make_conn()
        _insert_trade(conn, "t1", direction="long", entry_price=100.0, opened_at=_iso(24), closed_at=_iso(16))

        two_bars = [{"low": 101.0, "high": 102.0}, {"low": 99.0, "high": 102.0}]
        res_1 = maker_shadow.evaluate_maker_shadow_from_conn(
            conn, timeout_bars=1, bar_loader=lambda _a, _o: two_bars, now=NOW
        )
        res_2 = maker_shadow.evaluate_maker_shadow_from_conn(
            conn, timeout_bars=2, bar_loader=lambda _a, _o: two_bars, now=NOW
        )
        assert res_1["filled_count"] == 0
        assert res_2["filled_count"] == 1

    @pytest.mark.parametrize(
        ("count", "filled", "taker_bps", "maker_bps", "expected_rec"),
        [
            (29, True, 4.5, 1.5, "insufficient_sample"),
            (30, True, 4.5, 4.5, "keep_taker"),
            (30, True, 4.5, 6.0, "keep_taker"),
            (30, False, 4.5, 1.5, "keep_taker"),
            (30, True, 4.5, 1.5, "candidate_for_live_trial"),
        ],
    )
    def test_recommendation_thresholds(
        self,
        count: int,
        filled: bool,
        taker_bps: float,
        maker_bps: float,
        expected_rec: str,
    ) -> None:
        conn = _make_conn()
        for idx in range(count):
            _insert_trade(
                conn,
                f"t{idx}",
                direction="long",
                entry_price=100.0,
                net_pnl_pct=0.005,
                opened_at=_iso(4.0 * (idx + 1)),
                closed_at=_iso(4.0 * idx),
            )
        bar = [{"low": 99.0, "high": 102.0}] if filled else [{"low": 101.0, "high": 102.0}]
        res = maker_shadow.evaluate_maker_shadow_from_conn(
            conn,
            days=30,
            taker_fee_bps=taker_bps,
            maker_fee_bps=maker_bps,
            bar_loader=lambda _a, _o: bar,
            now=NOW,
        )
        assert res["total_evaluated"] == count
        assert res["recommendation"] == expected_rec

    @pytest.mark.parametrize(
        ("crossed", "missing_return", "expected"),
        [
            (True, 0.02, "insufficient_coverage"),
            (False, -0.20, "insufficient_coverage"),
            (True, 0.001, "candidate_for_live_trial"),
            (False, -0.001, "keep_taker"),
        ],
    )
    def test_missing_window_can_reverse_result(self, crossed: bool, missing_return: float, expected: str) -> None:
        conn = _make_conn()
        for i in range(30):
            _insert_trade(conn, str(i), net_pnl_pct=0.005)
        _insert_trade(conn, "unknown", net_pnl_pct=missing_return, closed_at=_iso(23.5))
        result = maker_shadow.evaluate_maker_shadow_from_conn(
            conn, now=NOW, bar_loader=lambda *_: [{"low": 99.0 if crossed else 101.0, "high": 102.0}],
        )
        assert result["coverage_pct"] == round(3000 / 31, maker_shadow._PCT_DIGITS)
        assert result["filled_count"] + result["missed_count"] == 30
        assert result["recommendation"] == expected

    def test_kernel_fee_savings_and_price_improvement_are_equity_scaled(self) -> None:
        conn = _make_conn()
        _insert_trade(conn, "scaled", signal_data={"pnl_is_equity_fraction": True, "kernel_size_fraction": 0.25})
        conn.execute("UPDATE trades SET leverage=2 WHERE id='scaled'")
        result = maker_shadow.evaluate_maker_shadow_from_conn(
            conn, offset_bps=10, bar_loader=lambda *_: [{"low": 98, "high": 102}], now=NOW,
        )
        assert result["delta_pnl_pct"] == pytest.approx(0.0013 * 2 * 0.25)

    def test_custom_loader_cannot_use_post_exit_bars(self) -> None:
        conn = _make_conn()
        _insert_trade(conn, "one", opened_at=_iso(24), closed_at=_iso(20))
        bars = [{"low": 101, "high": 102}, {"low": 98, "high": 102}]
        result = maker_shadow.evaluate_maker_shadow_from_conn(
            conn, timeout_bars=2, bar_loader=lambda *_: bars, now=NOW,
        )
        assert result["filled_count"] == 0
        assert result["missed_count"] == 1
        result = maker_shadow.evaluate_maker_shadow_from_conn(
            conn, bar_loader=lambda *_: [{"timestamp": _iso(20), "low": 90, "high": 102}], now=NOW,
        )
        assert result["total_evaluated"] == 0

    def test_empty_database_without_trades_table(self) -> None:
        conn = sqlite3.connect(":memory:")
        res = maker_shadow.evaluate_maker_shadow_from_conn(conn, now=NOW)
        assert res["total_evaluated"] == 0
        assert res["trades_without_bar_data"] == 0
        assert res["recommendation"] == "insufficient_sample"


class TestParquetLoaderAndCli:
    def test_default_parquet_loader_reads_cold_and_tail_with_no_lookahead(self, tmp_path: Path) -> None:
        ohlcv_dir = tmp_path / "ohlcv"
        pair_dir = ohlcv_dir / "BTC-USDT"
        pair_dir.mkdir(parents=True)

        # Swing trade opened 35 days ago, closed 1 day ago (tests earliest_open windowing too).
        t_prior = datetime(2026, 11, 13, 8, 0, tzinfo=timezone.utc)
        t_swing = datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc)
        t_tail = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
        t_gap_open = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)

        cold_df = pd.DataFrame(
            [
                {"timestamp": t_prior, "open": 100.0, "high": 105.0, "low": 50.0, "close": 100.0, "volume": 10.0},
                {"timestamp": t_swing, "open": 100.0, "high": 105.0, "low": 100.0, "close": 104.0, "volume": 10.0},
            ]
        )
        tail_df = pd.DataFrame(
            [
                {"timestamp": t_tail, "open": 100.0, "high": 105.0, "low": 98.0, "close": 103.0, "volume": 12.0},
            ]
        )
        cold_df.to_parquet(pair_dir / "4h.parquet", index=False)
        tail_df.to_parquet(pair_dir / "4h.parquet.tail", index=False)

        conn = _make_conn()
        # Swing trade at t_swing: t_prior (low=50) must NOT be used; t_swing has low=100 (touch-only -> miss).
        _insert_trade(
            conn,
            "swing",
            asset="BTC",
            direction="long",
            entry_price=100.0,
            net_pnl_pct=0.02,
            opened_at=t_swing.isoformat(),
            closed_at=_iso(24.0),
        )
        # Recent trade at t_tail: reads from .parquet.tail (low=98 -> fill).
        _insert_trade(
            conn,
            "recent",
            asset="BTC/USDT",
            direction="long",
            entry_price=100.0,
            net_pnl_pct=0.01,
            opened_at=t_tail.isoformat(),
            closed_at=_iso(12.0),
        )
        # Trade inside a gap (next bar is 2+ days away -> missing bar data, not filled from t_tail).
        _insert_trade(
            conn,
            "gap",
            asset="BTC",
            direction="long",
            entry_price=100.0,
            net_pnl_pct=0.01,
            opened_at=t_gap_open.isoformat(),
            closed_at=_iso(12.0),
        )
        # Unknown asset -> missing bar data.
        _insert_trade(conn, "unknown", asset="NOPECOIN", opened_at=t_tail.isoformat(), closed_at=_iso(12.0))

        res = maker_shadow.evaluate_maker_shadow_from_conn(conn, days=30, ohlcv_dir=ohlcv_dir, now=NOW)
        assert res["total_evaluated"] == 2
        assert res["trades_without_bar_data"] == 2
        assert res["filled_count"] == 1
        assert res["missed_count"] == 1

    @pytest.mark.parametrize("boundary", ["before", "equal", "straddled", "timeout"])
    def test_cross_outside_entry_window_is_not_a_fill_or_miss(self, tmp_path: Path, boundary: str) -> None:
        conn = _make_conn()
        opened = NOW - timedelta(hours=7, minutes=55)  # 04:05
        exits = {"before": _iso(7.75), "equal": _iso(4), "straddled": _iso(3), "timeout": _iso(1)}
        _insert_trade(conn, "early", opened_at=opened.isoformat(), closed_at=exits[boundary])
        pair = tmp_path / "BTC-USDT"
        pair.mkdir()
        pd.DataFrame([
            {"timestamp": NOW - timedelta(hours=h), "open": 100, "high": 105, "low": 95, "close": 102, "volume": 5}
            for h in [8, 4]
        ]).to_parquet(pair / "4h.parquet", index=False)
        result = maker_shadow.evaluate_maker_shadow_from_conn(conn, ohlcv_dir=tmp_path, now=NOW)
        assert result["total_evaluated"] == result["filled_count"] == result["missed_count"] == 0
        assert result["fill_rate_pct"] is None
        assert result["trades_without_bar_data"] == 1
        assert result["taker_sum_pnl_pct"] == result["maker_sum_pnl_pct"] == 0

    @pytest.mark.parametrize("cross_at", [0, 5, 10, 15])
    def test_finer_candles_can_resolve_an_intrabar_exit(self, tmp_path: Path, cross_at: int) -> None:
        conn = _make_conn()
        start = NOW - timedelta(hours=8)
        _insert_trade(conn, "short-window", opened_at=(start + timedelta(minutes=5)).isoformat(),
                      closed_at=(start + timedelta(minutes=15)).isoformat())
        pair = tmp_path / "BTC-USDT"
        pair.mkdir()
        bars = pd.DataFrame([
            {"timestamp": start + timedelta(minutes=m), "open": 101, "high": 105,
             "low": 95 if m == cross_at else 101, "close": 102, "volume": 5}
            for m in (0, 5, 10, 15)
        ])
        bars.to_parquet(pair / "5m.parquet", index=False)
        result = maker_shadow.evaluate_maker_shadow_from_conn(conn, ohlcv_dir=tmp_path, now=NOW)
        assert result["total_evaluated"] == 1
        assert result["filled_count"] == int(cross_at in (5, 10))
        assert result["missed_count"] == int(cross_at in (0, 15))
        loader = maker_shadow.make_parquet_bar_loader(ohlcv_dir=tmp_path)
        assert maker_shadow.evaluate_maker_shadow_from_conn(conn, bar_loader=loader, now=NOW) == result

        # Even an observed cross should not bias the sample when half the window is missing.
        bars.drop(index=2).to_parquet(pair / "5m.parquet", index=False)
        result = maker_shadow.evaluate_maker_shadow_from_conn(conn, ohlcv_dir=tmp_path, now=NOW)
        assert result["total_evaluated"] == 0
        assert result["trades_without_bar_data"] == 1

    def test_cli_opens_database_strictly_read_only(self, tmp_path: Path) -> None:
        db_dir = tmp_path / "ro_dir"
        db_dir.mkdir()
        db_path = db_dir / "forven.db"
        conn = sqlite3.connect(db_path)
        conn.executescript(SCHEMA_SQL)
        now_iso = datetime.now(timezone.utc).isoformat()
        _insert_trade(conn, "t1", opened_at=now_iso, closed_at=now_iso)
        conn.commit()
        conn.close()

        # Make both file and directory read-only so any write/journal creation fails.
        db_path.chmod(0o444)
        db_dir.chmod(0o555)
        try:
            env = {
                **os.environ,
                "PYTHONPATH": f"{REPO_ROOT}:{os.environ.get('PYTHONPATH', '')}".rstrip(":"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "forven.maker_shadow",
                    "--database",
                    str(db_path),
                    "--days",
                    "30",
                    "--ohlcv-dir",
                    str(tmp_path / "empty_ohlcv"),
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            payload = json.loads(proc.stdout)
            assert payload["window_days"] == 30
            assert payload["total_evaluated"] == 0
            assert payload["trades_without_bar_data"] == 1
            assert payload["recommendation"] == "insufficient_sample"
            assert sorted(p.name for p in db_dir.iterdir()) == ["forven.db"]
        finally:
            db_dir.chmod(0o755)
            db_path.chmod(0o644)

    def test_paper_router_delegates_to_evaluate_maker_shadow(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict[str, Any] = {}

        def fake_eval(*, days: int, offset_bps: float) -> dict[str, Any]:
            captured["days"] = days
            captured["offset_bps"] = offset_bps
            return {"recommendation": "insufficient_sample", "total_evaluated": 0}

        monkeypatch.setattr(maker_shadow, "evaluate_maker_shadow", fake_eval)
        out = paper_router.get_paper_maker_shadow(days=45, offset_bps=2.5)
        assert captured == {"days": 45, "offset_bps": 2.5}
        assert out["recommendation"] == "insufficient_sample"
