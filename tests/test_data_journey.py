"""A real offline preview can see exactly the bars available at its research pin."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from forven import data, data_manager, market_data
from forven.columnar import frame_to_arrow
from forven.creation_experiment import market_test, without_entry_filter
from forven.dataeng import catalog_index
from forven.dataeng.contracts import spec_contract
from forven.db import get_db
from forven.strategies import backtest
from forven.strategies.builtin.rule_engine import spec_feed_columns
from forven.strategies.experiment_evidence import frame_fingerprint
from tests.test_creation_experiment import CREATED, END, SPEC, START, STEP, TARGET, _candles
from tests.test_data_next_acquire import LISTINGS
from tests.test_data_next_readiness import consumer_index as consumer_index
from tests.test_data_next_readiness import lake_root as lake_root


def test_download_to_repeatable_offline_preview(lake_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import pyarrow.parquet as pq

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("The offline preview attempted network access or a strategy update")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(backtest, "_run_remote_backtest", forbidden)
    monkeypatch.setattr(backtest, "_sync_strategy_metrics_and_promote_if_eligible", forbidden)
    monkeypatch.setattr(market_data, "resolve_market_data_source", lambda: "binance")
    monkeypatch.setattr(data, "_cached_markets", lambda name: dict(LISTINGS[name]))
    monkeypatch.setenv("FORVEN_DATA_DIR", str(lake_root / "ohlcv"))
    # Readiness accepts calendar dates. Use the identical inclusive midnight in the engine.
    end = END.floor("D")
    times = {"start_date": START.date().isoformat(), "end_date": end.date().isoformat()}
    columns = ["open", "high", "low", "close", "volume"]
    expected = _candles(
        TARGET, timeframe="4h", start_date=START, end_date=END, as_of=CREATED,
        warmup_bars=210, offline_example=True,
    ).loc[:end, columns]
    rows = [[stamp.value // 1_000_000, *values] for stamp, *values in expected.itertuples(name=None)]

    class SyntheticVenue:
        rateLimit = 0
        available = 1200

        def fetch_ohlcv(self, symbol: str, timeframe: str, since: int, limit: int) -> list[list[Any]]:
            assert (symbol, timeframe) == ("BTC/USDT:USDT", "4h")
            # Short pages, out of order and with one repeated print per page.
            page = [row for row in rows[:self.available] if row[0] >= since][:min(300, limit - 1)]
            return page[::-1] + page[:1]

    venue = SyntheticVenue()
    monkeypatch.setattr(data, "_exchange_cache", {"binanceusdm": venue})
    funding = data_manager.FUNDING_DIR / "BTC-USDT" / "history.parquet"
    funding.parent.mkdir(parents=True)
    pq.write_table(frame_to_arrow(pd.DataFrame({
        "timestamp": pd.date_range(expected.index[0], end, freq="8h"), "funding_rate": 0.00008,
    })), funding)
    path = data.parquet_path("BTC-USDT", "4h")

    def fetch_and_check(first: int, verdict: str) -> None:
        record = data.fetch_ohlcv_chunked(
            TARGET, "4h", since_ms=rows[first][0], until_ms=rows[-1][0], limit=None,
        )
        assert record["destination"] == "canonical" and path.is_relative_to(lake_root)
        stored = data.load_parquet("BTC-USDT", "4h").set_index("timestamp")
        assert_bars(stored, expected.iloc[:venue.available])
        coverage = data.coverage_entry(path)
        catalog = catalog_index.build_snapshot().by_id["ohlcv:canonical:BTC-USDT:4h"]
        assert coverage["rows"] == catalog["rows"] == len(stored)
        assert pd.Timestamp(catalog["first_ts"]) == stored.index[0]
        assert pd.Timestamp(coverage["to_ts"]) == pd.Timestamp(catalog["last_ts"]) == stored.index[-1]
        readiness = spec_contract(TARGET, "4h", streams=["funding"], **times)
        assert readiness["verdict"] == verdict, readiness

    def assert_bars(frame: pd.DataFrame, reference: pd.DataFrame) -> None:
        actual = frame[columns].copy()
        actual.index = actual.index.as_unit("ns")
        reference = reference.copy()
        reference.index = reference.index.as_unit("ns")
        pd.testing.assert_frame_equal(actual, reference, check_exact=True, check_freq=False, check_names=False)

    # Give both pages explicit observation times. The second download
    # overlaps existing rows and fills a historical gap before the final pin.
    first_pin = (pd.Timestamp(CREATED) - pd.Timedelta(days=1)).isoformat()
    monkeypatch.setattr(data, "_now_iso", lambda: first_pin)
    fetch_and_check(0, "needs_data")
    first_count = venue.available
    venue.available = len(rows)
    monkeypatch.setattr(data, "_now_iso", lambda: CREATED)
    fetch_and_check(1100, "ready")
    earlier = backtest.load_backtest_candles(
        TARGET, timeframe="4h", warmup_bars=210, offline_example=True, as_of=first_pin, **times,
    )
    assert_bars(earlier, expected.iloc[:first_count])
    control, mode = without_entry_filter(SPEC)

    def replay() -> str:
        loaded = backtest.load_backtest_candles(
            TARGET, timeframe="4h", warmup_bars=210, offline_example=True, as_of=CREATED, **times,
        )
        assert_bars(loaded, expected)
        assert loaded["funding_rate"].eq(0.00001).all()
        runs = []

        def run(**kwargs: Any) -> dict[str, Any]:
            assert kwargs["offline_example"] and not kwargs["sync_strategy_state"] and not kwargs["persist_legacy_run"]
            assert_bars(kwargs["candles_df"], expected)
            result = backtest.backtest_strategy(**kwargs)
            assert not result.get("error"), result.get("error")
            assert result["bars"] == len(expected) - 210
            # Omit wall-clock metadata. Keep the complete trades and equity, with no rounding.
            runs.append({key: result[key] for key in (
                "start_date", "end_date", "bars", "trade_mode", "is_trades", "trades", "equity_curve",
            )})
            return result

        report = market_test(
            TARGET, "4h", {"proposed": {"spec": SPEC}, "control": {"spec": control}}, mode, CREATED,
            candles=loaded, required=spec_feed_columns(SPEC), simulate=run, start=START, end=end, step=STEP,
            fee=6., slippage=1.25, leverage=1.,
        )
        assert len(runs) == 4
        for part in ("early", "later"):
            for case in ("normal", "double_cost"):
                block = report[case]
                assert 0 < block["proposed"][part]["trades"] < block["control"][part]["trades"]
                assert block["difference_percentage_points"][part] > 0
            assert report["normal"]["proposed"][part]["net_pct"] > report["double_cost"]["proposed"][part]["net_pct"]
        return json.dumps([frame_fingerprint(loaded), runs, report], sort_keys=True, allow_nan=False)

    first = replay()
    assert replay() == first
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM backtest_results WHERE strategy_id='entry-filter-preview'").fetchone()
        assert not conn.execute("SELECT 1 FROM strategies WHERE id='entry-filter-preview'").fetchone()
