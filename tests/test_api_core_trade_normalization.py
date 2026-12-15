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
