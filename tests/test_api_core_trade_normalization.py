import pytest

from forven.api_core import _normalize_trade_rows


def test_normalize_trade_rows_keeps_small_percent_point_returns():
    rows = [
        {
            "entry_time": "2026-01-01T00:00:00+00:00",
            "exit_time": "2026-01-01T01:00:00+00:00",
            "entry_price": 100.0,
            "exit_price": 100.229,
            "pnl": 22.9,
            "return_pct": 0.229,
        }
    ]

    [trade] = _normalize_trade_rows(rows)

    assert trade["return_pct"] == pytest.approx(0.229)
    assert trade["pnl"] == pytest.approx(22.9)


def test_normalize_trade_rows_repairs_legacy_ratio_shape():
    rows = [
        {
            "entry_time": "2026-01-01T00:00:00+00:00",
            "exit_time": "2026-01-01T01:00:00+00:00",
            "entry_price": 100.0,
            "exit_price": 101.0,
            "pnl": 0.0132,
            "return_pct": 0.0132,
        }
    ]

    [trade] = _normalize_trade_rows(rows)

    assert trade["return_pct"] == pytest.approx(1.32)
    assert trade["pnl"] == pytest.approx(132.0)


@pytest.mark.parametrize("key", ["pnl_pct", "return_pct", "return"])
def test_net_break_even_does_not_gain_gross_price_drift_or_inflate_the_next_trade(key: str) -> None:
    trade = {"entry_time": "2026-01-01T00:00:00Z", "entry_price": 100.0, "exit_price": 100.5}
    flat, gain = _normalize_trade_rows([{**trade, key: 0.0}, {**trade, "pnl_pct": 0.01}])
    assert flat["return_pct"] == flat["pnl"] == 0.0
    assert gain["pnl"] == pytest.approx(100.0)


def test_legacy_short_fallback_and_missing_prices_do_not_inherit_another_trades_return() -> None:
    trade = {"entry_time": "2026-01-01T00:00:00Z", "entry_price": 100.0, "exit_price": 95.0}
    short, missing = _normalize_trade_rows([{**trade, "direction": "SHORT"}, {**trade, "entry_price": 0.0}])
    assert short["return_pct"] == pytest.approx(5.0)
    assert short["pnl"] == pytest.approx(500.0)
    assert missing["return_pct"] == missing["pnl"] == 0.0


def test_malformed_legacy_hold_and_zero_price_do_not_break_trade_history() -> None:
    [trade] = _normalize_trade_rows([{"entry_time": "2026-01-01", "entry_price": 0, "bars_held": "unknown"}])
    assert trade["return_pct"] == 0.0
    assert "bars_held" not in trade


@pytest.mark.parametrize("rate", [0.000798, 0.0008])
def test_kernel_trade_keeps_exact_net_account_return_through_persistence(rate: float) -> None:
    import numpy as np

    from forven.backtest_api import _normalize_trade_artifact_rows
    from forven.robustness.engine import _measured_trade_return
    from forven.strategies import execution_kernel as kernel

    trades: list[dict] = []
    kernel.finalize(
        trades, [], {"entry_bar": 0, "entry_price": 100.0, "entry_time": "2026-01-01T00:00:00Z",
                     "equity_at_entry": 10_000.0, "size_fraction": 0.25, "regime": "HIGH_VOL"},
        "long", 100.2, 1, "2026-01-01T01:00:00Z", "signal",
        round_trip_drag=kernel.round_trip_drag(5.0, 1.0, 2.0), leverage=2.0, trade_mode="long_only",
        funding=kernel.FundingContext(rates=np.asarray([rate]), hours_per_bar=1.0),
    )
    # A 20 bp rise, fees/slippage on both fill notionals, and one funding
    # payment. The remaining account gain or loss rounds to zero at 5dp.
    net = 0.25 * 2.0 * (0.002 - 0.0006 * (1.0 + 1.002) - rate)
    assert net != 0.0 and trades[0]["pnl_pct"] == 0.0
    [trade] = _normalize_trade_rows(_normalize_trade_artifact_rows(trades))
    assert trade["regime"] == "HIGH_VOL"
    assert trade["pnl"] == pytest.approx(net * 10_000)
    assert trade["return_pct"] == pytest.approx(net * 100)
    assert _measured_trade_return(trade, 10_000.0) == pytest.approx(net)


def test_null_optional_raw_field_preserves_a_measured_legacy_ratio() -> None:
    from forven.backtest_api import _normalize_trade_artifact_rows

    row = {"entry_time": "2026-01-01", "entry_price": 100, "pnl_pct_raw": None, "pnl_pct": -0.005}
    for source in ([row], _normalize_trade_artifact_rows([row])):
        [trade] = _normalize_trade_rows(source)
        assert trade["return_pct"] == pytest.approx(-0.5)
        assert not trade.get("return_estimated")


def test_display_only_price_returns_are_marked_for_evidence_readers() -> None:
    from forven.backtest_api import _normalize_trade_artifact_rows
    from forven.robustness.engine import _measured_trade_return

    row = {"entry_time": "2026-01-01", "entry_price": 100, "exit_price": 103}
    [display] = _normalize_trade_rows([row])
    assert display["return_pct"] == pytest.approx(3.0)
    assert display["return_estimated"] is True
    assert _measured_trade_return(display, 10_000) is None
    [missing] = _normalize_trade_rows(_normalize_trade_artifact_rows([row]))
    assert missing["return_estimated"] is True
    assert _measured_trade_return(missing, 10_000) is None
