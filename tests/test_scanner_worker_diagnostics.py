"""Distinguish worker failure from a strategy with no vectorized signal."""
from types import SimpleNamespace

import pandas as pd
import pytest

from forven import scanner
from forven.sandbox import strategy_worker


@pytest.mark.parametrize("error", ["", "unavailable", "strategy class origin mismatch"])
def test_worker_rejection_is_visible_without_exposing_worker_output(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: str,
) -> None:
    def signals(*args: object, **kwargs: object) -> None:
        if error:
            raise strategy_worker.StrategyWorkerError(f"{error}: private worker details")
        return None

    monkeypatch.setattr(strategy_worker, "compute_directional_signals_isolated", signals)
    meta = SimpleNamespace(alias_resolutions={}, unknown_params=[], unsupported_rule_blobs=[])
    strategy = SimpleNamespace(strategy_type="imported__example", params={})
    signal = scanner._sandbox_latest_signal(
        strategy, pd.DataFrame({"close": [125.]}), resolved_runtime_type=strategy.strategy_type,
        family_type=None, canonical_meta=meta,
    )
    diagnostic = scanner._build_signal_diagnostics(
        {"A": {}}, {"A": signal}, {}, execution_allowed=False,
    )["A"]
    assert signal["price"] == 125 and not signal["entry_signal"] and not signal["exit_signal"]
    assert not any(signal["directional_signals"].values())
    assert "private worker details" not in str((diagnostic, signal))
    assert "private worker details" not in caplog.text
    if error:
        if "origin" in error:
            assert "revalidate" in signal["block_reason"]
        else:
            assert signal["block_reason"] == "Strategy worker could not evaluate the signal"
        assert diagnostic["execution_decision"] == "blocked"
        assert diagnostic["blocked_reason"] == signal["block_reason"]
    else:
        assert "block_reason" not in signal
        assert diagnostic["execution_decision"] == "signal_only"
