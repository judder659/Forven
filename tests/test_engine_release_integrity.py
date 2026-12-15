"""Independent accounting and trust-boundary checks for backtest engine v13."""
from __future__ import annotations

import pandas as pd
import pytest

from forven.strategies import backtest as bt
from forven.strategies import execution_kernel as kernel


def _prices() -> pd.DataFrame:
    prices = [100.0, 100.0, 100.0, 101.0, 120.0, 125.0]
    return pd.DataFrame(
        {"open": prices, "high": prices, "low": prices, "close": prices, "volume": 1.0},
        index=pd.date_range("2026-01-01", periods=len(prices), freq="h", tz="UTC"),
    )


@pytest.mark.parametrize("direction", ["long", "short"])
@pytest.mark.parametrize("force_close", [True, False])
def test_legacy_fee_and_slippage_use_both_fill_notionals(direction: str, force_close: bool) -> None:
    frame = _prices()

    def checker(window: pd.DataFrame, params: dict) -> dict:
        return {
            "entry_signal": len(window) == 2,
            "exit_signal": not force_close and len(window) == 4,
            "direction": direction,
        }

    options = dict(fee_bps=4.5, slippage_bps=1.5, regime_gate=False, trade_mode=f"{direction}_only")
    trades = bt._run_signal_walk(checker, frame, {}, 1, 2.0, **options)
    assert trades == bt._run_signal_walk(checker, frame, {}, 1, 2.0, **options)
    [trade] = trades
    exit_price = 125.0 if force_close else 120.0
    signed_gain = (exit_price - 100.0) / 100.0 * (2.0 if direction == "long" else -2.0)
    # $10k equity with 2x leverage buys/sells 200 units at $100. Each side
    # incurs 6 bps on its actual notional, including a force close at the end.
    costs = 200.0 * (100.0 + exit_price) * 0.0006 / 10_000
    assert trade["entry_bar"] == 2 and trade["entry_price"] == 100.0
    assert trade["exit_price"] == exit_price
    assert trade["pnl_pct"] == pytest.approx(round(signed_gain - costs, 5))
    assert trade["pnl_pct_raw"] == pytest.approx(signed_gain - costs)
    assert trade["cost_drag_pct"] == pytest.approx(costs)


@pytest.mark.parametrize("size_key", ["size_fraction", "size_fraction_raw"])
def test_post_walk_funding_respects_a_measured_zero_position_size(size_key: str) -> None:
    frame = _prices().assign(funding_rate=0.01)
    trade = {"entry_bar": 1, "bars_held": 2, "pnl_pct": 0, size_key: 0.0}
    [result], complete = bt._apply_funding_to_trades([trade], frame, 2.0, "1h")
    assert complete
    assert result["funding_cost_pct_raw"] == result["pnl_pct_raw"] == 0.0


def test_subsequent_funding_pass_preserves_kernel_evidence_even_if_column_missing() -> None:
    frame = _prices()
    with_rates = frame.assign(funding_rate=0.001)
    context = bt._build_funding_context(with_rates, 2.0, "1h")
    trades: list[dict] = []
    at = {"entry_bar": 2, "entry_price": 100.0, "entry_time": str(frame.index[2])}
    kernel.finalize(
        trades, [], at, "long", 120.0, 4, str(frame.index[4]), "signal",
        leverage=2.0, trade_mode="long_only", round_trip_drag=0.0, funding=context,
    )
    expected = dict(trades[0])
    assert expected["funding_cost_pct"] == pytest.approx(-0.004)
    # The second, unfunded trade lacks coverage and still blocks the aggregate.
    trades.append({"entry_bar": 1, "bars_held": 2, "pnl_pct": 0.01})
    result, complete = bt._apply_funding_to_trades(trades, frame, 2.0, "1h")
    assert not complete and result[1]["funding_complete"] is False
    assert result[0] == expected


def test_repeating_post_walk_accounting_cannot_charge_funding_twice() -> None:
    frame = _prices().assign(funding_rate=0.001)
    trade = {"entry_bar": 1, "bars_held": 2, "pnl_pct": 0.0, "equity_at_entry": 5000.0}
    bt._apply_funding_to_trades([trade], frame, 2.0, "1h")
    assert trade["pnl_usd"] == pytest.approx(-20.0)
    first = dict(trade)
    bt._apply_funding_to_trades([trade], frame, 2.0, "1h")
    assert trade == first


class _Alternating:
    strategy_id = "impure"
    params: dict = {}

    def __init__(self, strategy_id: str = "impure", params: dict | None = None) -> None:
        self.flip = False

    def generate_signal(self, window: pd.DataFrame) -> dict:
        self.flip = not self.flip
        return {"entry_signal": self.flip, "exit_signal": not self.flip}


def test_backtest_refuses_stateful_per_bar_evidence(forven_db: object) -> None:
    strategy = _Alternating()
    assert bt.per_bar_strategy_is_impure(strategy, _prices(), 1)
    with pytest.raises(RuntimeError, match="non-deterministic|stateful"):
        bt._run_signal_walk(None, _prices(), {}, 1, 1.0, strategy_obj=strategy, regime_gate=False)


@pytest.mark.parametrize("adapter_enabled", [True, False])
def test_isolated_custom_strategy_cannot_fall_back_to_parent(
    monkeypatch: pytest.MonkeyPatch, adapter_enabled: bool
) -> None:
    from forven.sandbox import strategy_worker

    class Isolated:
        __module__ = "forven.strategies.custom.sample"
        strategy_type = "sample"
        params: dict = {}

        def generate_signals(self, frame: pd.DataFrame) -> None:
            pytest.fail("isolated vectorized code executed in the parent")

        def generate_signal(self, frame: pd.DataFrame) -> None:
            pytest.fail("isolated per-bar code executed in the parent")

    monkeypatch.setattr(bt, "_isolated_strategy_exec_enabled", lambda: True)
    monkeypatch.setattr(bt, "_per_bar_kernel_adapter_enabled", lambda: adapter_enabled)
    monkeypatch.setattr(strategy_worker, "compute_directional_signals_isolated", lambda *a, **kw: None)
    monkeypatch.setattr(strategy_worker, "compute_per_bar_signals_isolated", lambda *a, **kw: None)
    with pytest.raises(RuntimeError, match="isolated|worker"):
        bt._run_signal_walk(None, _prices(), {}, 1, 1.0, strategy_obj=Isolated(), regime_gate=False)


@pytest.mark.parametrize("unit", ["ms", "us", "ns"])
@pytest.mark.parametrize("missing", ["first", "middle", None])
def test_intrabar_exit_requires_a_contiguous_path_before_the_first_hit(
    monkeypatch: pytest.MonkeyPatch, unit: str, missing: str | None
) -> None:
    from forven.dataeng.hub import DataHub

    index = _prices().index
    minutes = pd.DataFrame({
        "timestamp": pd.date_range(index[0], periods=3, freq="min").as_unit(unit),
        "low": [99.0, 99.0, 100.0], "high": [101.0, 101.0, 106.0],
    })
    if missing:
        minutes = minutes.drop(index=0 if missing == "first" else 1)
    monkeypatch.setattr(DataHub, "candles", lambda *args, **kwargs: minutes)

    resolver = bt._build_intrabar_resolver("BTC/USDT", "1h", index)
    assert resolver is not None
    assert resolver(index[0], "long", 95.0, 105.0) == (None if missing else "tp")


@pytest.mark.parametrize("venue", ["canonical", "okx:spot"])
def test_intrabar_replay_uses_the_selected_pair_venue_and_pin(
    monkeypatch: pytest.MonkeyPatch, venue: str
) -> None:
    from forven.data_manager import data_manager
    from forven.dataeng.hub import DataHub

    pin = "2026-01-01T08:00:00Z"
    candles = _prices()

    def load(symbol: str, timeframe: str, **kwargs: object) -> pd.DataFrame:
        return candles.copy() if symbol == "BTC/USDT" else pd.DataFrame()

    monkeypatch.setattr(bt, "_load_dataset_frame", load)
    monkeypatch.setattr(data_manager, "enrich", lambda frame, *a, **kw: frame)
    monkeypatch.setattr(bt, "_intrabar_resolution_enabled", lambda: True)
    frame = bt.load_backtest_candles("BTC", bars=6, as_of=pin, data_venue=venue, enrich_market_data=False)
    calls = []

    def read(*args: str, **kwargs: object) -> None:
        calls.append((args, kwargs.get("as_of")))

    monkeypatch.setattr(DataHub, "candles", staticmethod(read))
    monkeypatch.setattr("forven.data.load_venue_frame", read)

    class Strategy:
        def generate_signals(self, df: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
            return df["close"] > 101, df["close"] > 110

    bt.run_strategy_execution(
        frame.iloc[1:], Strategy(), params={}, warmup=1, leverage=1.0, regime_gate=False,
        symbol="BTC", timeframe="1h",
    )
    [call] = calls
    assert call[0] == (("okx", "spot") if venue == "okx:spot" else ()) + ("BTC/USDT", "1m")
    assert call[1] is not None and pd.Timestamp(call[1]) == pd.Timestamp(pin)


@pytest.mark.parametrize("execution_type", ["paper", "live"])
def test_worker_refusal_never_dispatches_legacy_new_entries_or_exits(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, execution_type: str
) -> None:
    from forven import scanner
    from forven.sandbox import strategy_worker
    from forven.strategies.sandbox_proxy import SandboxOnlyStrategy

    sid = "S-ISOLATED"
    runtime_type = "imported__sample"
    proxy = SandboxOnlyStrategy(sid, {}, runtime_type=runtime_type)
    frame = pd.concat([_prices()] * 5, ignore_index=True)
    frame.index = pd.date_range("2026-01-01", periods=len(frame), freq="h", tz="UTC")
    monkeypatch.setattr(scanner, "fetch_candles", lambda *a, **kw: frame)
    monkeypatch.setattr(scanner, "_enrich_scan_frame", lambda df, *a, **kw: df)
    monkeypatch.setattr(scanner, "_resolve_kernel_strategy_instance", lambda *a: (proxy, None))
    monkeypatch.setattr(scanner, "_resolve_kernel_trade_mode", lambda *a: "long_only")
    monkeypatch.setattr(scanner, "_paper_kernel_execution_enabled", lambda: execution_type == "paper")
    monkeypatch.setattr(scanner, "_is_kernel_paper_strategy", lambda strat: execution_type == "paper")
    monkeypatch.setattr(scanner, "_live_kernel_execution_enabled", lambda: execution_type == "live")
    monkeypatch.setattr(scanner, "_is_live_kernel_stage", lambda strat: execution_type == "live")
    monkeypatch.setattr(scanner, "manage_positions", lambda *a, **kw: pytest.fail("legacy fallback"))
    monkeypatch.setattr(strategy_worker, "compute_directional_signals_isolated", lambda *a, **kw: None)
    monkeypatch.setattr(strategy_worker, "compute_per_bar_signals_isolated", lambda *a, **kw: None)
    item = {
        "strategy_id": sid,
        "strategy": {"asset": "BTC", "type": runtime_type, "params": {}, "timeframe": "1h"},
        "signal": {"entry_signal": True, "exit_signal": True},
    }
    diagnostic: dict = {}
    assert scanner._dispatch_execution_action_item(item, 10_000.0, diagnostic) == []
    assert diagnostic[sid]["execution_decision"] == "kernel_skip_transient"
    assert "isolated worker" in diagnostic[sid]["reason"]
