"""Bound drift from late kernel entries without changing exit or live routing."""

from datetime import timedelta
from unittest.mock import Mock

import pandas as pd
import pytest

from forven import scanner
from forven.strategies import backtest, sizing
from forven.strategies.execution_kernel import KernelResult
from tests.test_scanner_kernel_paper_integration import _frame


@pytest.fixture
def scan(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> dict:
    frame = _frame()
    frame.index = pd.date_range("2026-01-01", periods=len(frame), freq="4h", tz="UTC")
    stamp = frame.index[-1].to_pydatetime() + timedelta(hours=4)
    state = {"stamp": stamp, "now": stamp, "last": str(frame.index[-1]), "recorded": []}
    monkeypatch.setattr(scanner, "get_now", lambda: state["now"])
    monkeypatch.setattr(scanner, "fetch_candles", lambda *a, **kw: frame)
    monkeypatch.setattr(scanner, "_shared_enriched_scan_frame", lambda df, *_: df)
    monkeypatch.setattr(scanner, "_enrich_scan_frame", lambda df, *_: df)
    monkeypatch.setattr(scanner, "_kernel_walk_cache_key", lambda *a, **kw: None)
    monkeypatch.setattr(scanner, "_resolve_kernel_strategy_instance", lambda *a: (object(), None))
    monkeypatch.setattr(scanner, "_resolve_kernel_trade_mode", lambda *a: "both")
    monkeypatch.setattr(scanner, "_live_sizing_slice", lambda: (10000., None))
    monkeypatch.setattr(scanner, "_paper_test_local_execution_for", lambda *_: False)
    monkeypatch.setattr(scanner, "_kernel_recorded_trades", lambda *_: state["recorded"])
    monkeypatch.setattr(scanner, "_kernel_handle_late_entry_exits", lambda *a, **kw: [])
    monkeypatch.setattr(scanner, "_fill_now_mark", Mock(return_value=101.))
    monkeypatch.setattr(scanner, "_pending_bar_open", lambda *a: 100.)
    monkeypatch.setattr("forven.exchange.risk.can_open", lambda *a, **kw: (True, .01, "ok"))
    monkeypatch.setattr(scanner, "check_direction_regime_gate", lambda *a, **kw: (True, "ok"))
    monkeypatch.setattr(backtest, "run_strategy_execution", lambda *a, **kw: state["result"])
    for lane in ("live", "paper"):
        for kind in ("open", "close", "refresh"):
            mock = Mock(return_value=f"{lane} {kind}")
            state[f"{lane} {kind}"] = mock
            monkeypatch.setattr(scanner, f"_kernel_{kind}_{lane}_trade", mock)
    state["result"] = KernelResult(pending_entries={"short": {"atr_value": 1.}}, ec=sizing.default_controls())
    state["diagnostics"] = {}
    return state


def _run(scan: dict, lane: str = "paper") -> list[str]:
    strat = {"asset": "BTC", "timeframe": "4h", "params": {}, "type": "rsi_momentum"}
    return scanner.manage_positions_via_kernel("P", strat, execution_type=lane, diagnostics=scan["diagnostics"])


@pytest.mark.parametrize("age", [0, 300, 301, 10800])
def test_pending_entry_expires_after_five_minutes(scan: dict, age: int) -> None:
    scan["now"] += timedelta(seconds=age)
    if age <= 300:
        assert _run(scan) == ["paper open"]
        call = scan["paper open"].call_args
        assert call.kwargs["current_price"] == 101. and call.kwargs["current_time"] == scan["now"].isoformat()
        assert call.args[2].position["expected_entry_price"] == 100.
    else:
        assert _run(scan) == []
        scanner._fill_now_mark.assert_not_called()
        assert scan["diagnostics"]["P"]["expired_paper_entries"][0]["direction"] == "short"


def test_expiry_during_mark_fetch(scan: dict) -> None:
    def slow_mark(*args: object) -> float:
        scan["now"] += timedelta(minutes=6)
        return 101.

    scanner._fill_now_mark.side_effect = slow_mark
    assert _run(scan) == []
    assert scan["diagnostics"]["P"]["expired_paper_entries"]


def test_missed_entry_cannot_return_as_catchup_or_backfill(scan: dict) -> None:
    last = scan["last"]
    scan["result"] = KernelResult(open_positions={"long": {"entry_time": last, "entry_price": 100.}},
                                  closed_trades=[{"direction": "short", "entry_time": last}])
    assert _run(scan) == []
    assert len(scan["diagnostics"]["P"]["expired_paper_entries"]) == 2


def test_existing_positions_still_close_and_refresh(scan: dict) -> None:
    scan["now"] += timedelta(hours=2)
    last = scan["last"]
    scan["recorded"] = [{"direction": d, "entry_time": last, "status": "open",
                         "_row": {"asset": "BTC", "execution_type": "paper"}} for d in ("long", "short")]
    scan["result"] = KernelResult(open_positions={d: {"entry_time": last} for d in ("long", "short")},
                                  pending_exits={"short": {"entry_time": last}},
                                  pending_entries={"short": {}}, ec=sizing.default_controls())
    assert _run(scan) == ["paper close", "paper refresh"]


def test_live_dispatch_is_unchanged(scan: dict) -> None:
    scan["now"] += timedelta(minutes=10)
    assert _run(scan, "live") == ["live open"]
