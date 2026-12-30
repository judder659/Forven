"""Read archived OHLCV bars with point-in-time pins and only synthetic candles."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn
import math
import pandas as pd
import pytest
from forven import data, data_manager
from forven.strategies import backtest

HOUR = pd.Timedelta(hours=1)
BASE = pd.Timestamp("2024-04-01T00:00:00Z")


def deny(*args: Any, **kwargs: Any) -> NoReturn:
    pytest.fail("Network or side effect attempted")


@pytest.fixture
def bars(
    forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> pd.DataFrame:
    for name in (
        "socket.socket.connect",
        "socket.socket.connect_ex",
        "socket.socket.sendto",
        "socket.getaddrinfo",
        "socket.create_connection",
    ):
        monkeypatch.setattr(name, deny)
    monkeypatch.setattr(data, "DATA_DIR", tmp_path / "ohlcv")
    monkeypatch.setenv("FORVEN_DATA_DIR", str(tmp_path / "ohlcv"))
    monkeypatch.setattr(backtest, "_run_remote_backtest", deny)
    monkeypatch.setattr(
        backtest, "_sync_strategy_metrics_and_promote_if_eligible", deny
    )
    monkeypatch.setattr(
        data_manager.data_manager, "enrich", lambda frame, *a, **kw: frame
    )
    monkeypatch.setattr(
        backtest, "_enrich_with_market_data", lambda frame, *a, **kw: frame
    )
    times = pd.date_range(BASE, periods=600, freq="1h")
    price = pd.Series([100 + 4 * math.sin(i / 6) for i in range(len(times))])
    return pd.DataFrame(
        {
            "timestamp": times,
            "open": price,
            "high": price + 1,
            "low": price - 1,
            "close": price + 0.1,
            "volume": 18.0,
        }
    )


def read(pin: pd.Timestamp) -> pd.DataFrame:
    return backtest.load_backtest_candles(
        "BTC", bars=700, timeframe="1h", enrich_market_data=False, as_of=pin.isoformat()
    )


def _workflow_pin(value: pd.Timestamp) -> pd.Timestamp:
    from forven.gauntlet.tasks import _workflow_as_of

    selected = _workflow_as_of({"created_at": value.isoformat()})
    assert selected == value.isoformat()
    return pd.Timestamp(selected)


def _simulation(pin: pd.Timestamp) -> tuple[int, str]:
    result = backtest.backtest_strategy(
        "independent-rsi",
        "BTC",
        "rsi_momentum",
        {},
        bars=700,
        timeframe="1h",
        as_of=pin.isoformat(),
        offline_example=True,
        sync_strategy_state=False,
        persist_legacy_run=False,
        regime_gate=False,
    )
    assert not result.get("error"), result.get("error")
    return result["bars"], result["end_date"]


@pytest.mark.parametrize("minute", [0, 30, 59])
def test_workflow_cannot_score_a_newly_closed_bar(
    bars: pd.DataFrame, minute: int
) -> None:
    """A pin during the 501st hour only knows the 500 completed candles."""
    data.save_parquet(bars.iloc[:500], "BTC/USDT", "1h")
    pin = _workflow_pin(BASE + 500 * HOUR + pd.Timedelta(minutes=minute))
    before = _simulation(pin)
    assert before[0] == 500
    data.save_parquet(bars, "BTC/USDT", "1h")
    after = _simulation(pin)
    assert after == before


def test_backfill_cannot_change_a_prior_workflow(bars: pd.DataFrame) -> None:
    data.save_parquet(bars.drop(index=300).reset_index(drop=True), "BTC/USDT", "1h")
    pin = _workflow_pin(pd.Timestamp(datetime.now(timezone.utc)))
    before = read(pin)
    assert len(before) == 599
    data.save_parquet(bars, "BTC/USDT", "1h")
    after = read(pin)
    assert tuple(after.index.difference(before.index)) == ()


def test_existing_value_correction_control(bars: pd.DataFrame) -> None:
    data.save_parquet(bars, "BTC/USDT", "1h")
    pin = _workflow_pin(pd.Timestamp(datetime.now(timezone.utc)))
    before = read(pin)
    amended = bars.copy()
    amended.loc[300, "close"] += 0.25
    data.save_parquet(amended, "BTC/USDT", "1h")
    pd.testing.assert_frame_equal(before, read(pin))
    assert (
        read(pd.Timestamp.now(tz="UTC")).iloc[300]["close"] != before.iloc[300]["close"]
    )


def test_closed_history_control(bars: pd.DataFrame) -> None:
    data.save_parquet(bars, "BTC/USDT", "1h")
    pin = _workflow_pin(BASE + 600 * HOUR)
    assert _simulation(pin) == (600, (BASE + 599 * HOUR).isoformat())
