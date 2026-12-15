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


@pytest.mark.parametrize("failure", ["last_row", "constructor", "other"])
def test_only_vectorized_index_errors_get_a_sanitized_boundary_diagnostic(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str,
) -> None:
    """Exercise the worker's JSON protocol with a synthetic, trusted test class."""
    import io
    import json
    import sys
    from contextlib import redirect_stdout
    from pathlib import Path

    from forven.strategies import registry

    private = "synthetic private worker data"
    runtime = "synthetic_boundary_probe"

    class Probe:
        def __init__(self, strategy_id: str, params: dict) -> None:
            if failure == "constructor":
                raise IndexError(private)

        def generate_signals(self, df: pd.DataFrame) -> None:
            if failure == "other":
                raise ValueError(f"IndexError: {private}")
            flags = [False] * len(df)
            for row in range(len(df)):
                try:
                    flags[row + 1] = True
                except IndexError as exc:
                    raise IndexError(private) from exc

    replies = []

    def request(workdir: Path, timeout: float) -> dict:
        stream = io.StringIO(json.dumps({"workdir": str(workdir)}) + "\n")
        with monkeypatch.context() as patch, redirect_stdout(io.StringIO()) as output:
            patch.setattr(sys, "stdin", stream)
            assert strategy_worker._serve() == 0
        ready, reply = map(json.loads, output.getvalue().splitlines())
        assert ready["ready"] and not reply["ok"]
        if failure == "last_row":
            assert strategy_worker._run_worker(workdir) == 1
            assert json.loads((workdir / "status.json").read_text(encoding="utf-8")) == reply
        replies.append(reply)
        return reply

    monkeypatch.setitem(registry._TYPE_MAP, runtime, Probe)
    monkeypatch.setattr(strategy_worker, "_prepare_worker_runtime", lambda: None)
    monkeypatch.setattr(strategy_worker, "_get_worker", lambda: SimpleNamespace(request=request))
    meta = SimpleNamespace(alias_resolutions={}, unknown_params=[], unsupported_rule_blobs=[])
    signal = scanner._sandbox_latest_signal(
        SimpleNamespace(strategy_type=runtime, params={}), pd.DataFrame({"close": [100., 101., 102.]}),
        resolved_runtime_type=runtime, family_type=None, canonical_meta=meta,
    )
    diagnostic = scanner._build_signal_diagnostics({"A": {}}, {"A": signal}, {}, execution_allowed=False)["A"]
    assert diagnostic["execution_decision"] == "blocked"
    assert diagnostic["blocked_reason"] == signal["block_reason"]
    assert signal["price"] == 102 and not signal["entry_signal"] and not signal["exit_signal"]
    assert not any(signal["directional_signals"].values())
    assert private not in caplog.text and private not in str((signal, diagnostic))
    [reply] = replies
    if failure == "last_row":
        assert reply.get("reason_code") == "signal_index_out_of_range"
        assert private not in str(reply)
        assert "index out of range" in signal["block_reason"].lower()
        assert "last bar" in signal["block_reason"] and "revalidate" in signal["block_reason"]
    else:
        assert "reason_code" not in reply
        assert signal["block_reason"] == "Strategy worker could not evaluate the signal"
