"""Only the actual measured ledgers from matching peers are eligible evidence."""
from __future__ import annotations

import json
from copy import deepcopy

import httpx
import pandas as pd
import pytest

from forven.sample_data import btc_sample
from forven.strategies import backtest as bt
from forven.strategies.experiment_evidence import frame_fingerprint


@pytest.fixture
def candles(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> pd.DataFrame:
    sample = btc_sample()
    assert sample is not None
    frame = pd.read_parquet(sample).set_index("timestamp").tail(8000)
    frame = frame.resample("4h").agg({
        "open": "first", "close": "last", "high": "max", "low": "min", "volume": "sum",
    }).assign(funding_rate=0.00001)
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {
        "remote_engine_enabled": True, "remote_engine_url": "http://peer.invalid", "backtest_include_funding": True,
    })
    monkeypatch.setattr(bt, "load_backtest_candles", lambda *a, **kw: frame)
    monkeypatch.setattr(bt, "_should_use_process_isolation", lambda: False)
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: pytest.fail("ineligible request delegated"))
    return frame


def _run(*, persist: bool = False, **kwargs: object) -> dict:
    return bt.backtest_strategy(
        "SPEER", "BTC", "ema_cross", {}, timeframe="4h", bars=2048, regime_gate=False,
        leverage=1.5, fee_bps=6.0, slippage_bps=3.0, initial_capital=7654,
        persist_legacy_run=persist, sync_strategy_state=False, **kwargs,
    )


def _peer(frame: pd.DataFrame) -> dict:
    result = _run(candles_df=frame)
    assert "error" not in result, result.get("error")
    assert result["trades"] and result["is_trades"]
    assert result["bars"] == len(frame) and result["requested_bars"] == 2048
    return result | {"run_id": "peer-1", "frame_fingerprint": frame_fingerprint(frame)}


def _mock(monkeypatch: pytest.MonkeyPatch, body: object) -> None:
    def post(url: str, *, json: dict, **kwargs: object) -> httpx.Response:
        assert url == "http://peer.invalid/backtest/run"
        assert json["timeframe"] == "4h" and json["bars"] <= 2048
        assert json["fee_bps"] == 6.0 and json["slippage_bps"] == 3.0
        assert json["execution_contract"]["leverage"] == 1.5
        assert json["execution_contract"]["initial_capital"] == 7654
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)


def test_remote_scores_local_ledgers_and_never_trusts_peer_returns(
    candles: pd.DataFrame, monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = _peer(candles)
    expected = deepcopy(body)
    body["metrics"].update(robustness=0.95, sharpe_ratio=12.5, total_return_pct=12345)
    body["metrics"]["out_of_sample"].update(sharpe=12.5)
    body["trades"][0].update(pnl_pct=12345, pnl_usd=65000.0, funding_cost_pct=0.0)
    _mock(monkeypatch, body)
    result = _run()
    assert result.get("is_remote") and result["remote_run_id"] == "peer-1"
    assert result["run_id"] is None and result["bars"] == len(candles)
    for key in ("metrics", "trades", "is_trades", "start_date", "end_date", "equity_curve"):
        assert result[key] == expected[key]
    assert result["metrics"]["robustness"] != 0.95


def test_true_zero_is_preserved(candles: pd.DataFrame, monkeypatch: pytest.MonkeyPatch) -> None:
    body = _peer(candles)
    body["trades"] = []
    body["metrics"]["out_of_sample"]["total_trades"] = 0
    _mock(monkeypatch, body)
    result = _run()
    assert result.get("is_remote")
    assert result["metrics"]["total_trades"] == result["metrics"]["robustness"] == 0


@pytest.mark.parametrize("missing", ["mock", "ledger", "contract", "fingerprint", "window", "size", "malformed"])
def test_unverified_peer_executes_locally(
    candles: pd.DataFrame, monkeypatch: pytest.MonkeyPatch, missing: str,
) -> None:
    body = _peer(candles)
    observed = body["metrics"]["sharpe"]
    if missing == "mock":
        # The former demo worker returns this response without simulating.
        body = {"status": "completed", "run_id": "remote_demo", "metrics": {"sharpe_ratio": 2.45, "total_trades": 405}}
    elif missing == "ledger":
        body.pop("is_trades")
    elif missing == "contract":
        body["metrics"]["execution_contract"]["fee_bps"] = 0
    elif missing == "fingerprint":
        body["frame_fingerprint"] = "other-dataset"
    elif missing == "window":
        body["start_date"] = "2024-01-01"
    elif missing == "size":
        body["trades"][0]["size_fraction_raw"] = -1
    else:
        body = []
    _mock(monkeypatch, body)
    result = _run()
    assert not result.get("is_remote")
    assert result["metrics"]["sharpe"] == observed and result["trades"]


@pytest.mark.parametrize("controls", [
    {"as_of": "2026-04-22"}, {"whole_window": True}, {"data_venue": "okx:spot"},
    {"start_date": "2026-01-01"}, {"end_date": "2026-04-22"}, {"execution_controls": {"position_size_pct": 0.5}},
])
def test_explicit_experiment_inputs_stay_local(candles: pd.DataFrame, controls: dict) -> None:
    result = _run(**controls)
    assert "error" not in result and not result.get("is_remote")

def test_verified_remote_run_persists_measured_evidence(candles: pd.DataFrame, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.db import get_db

    with get_db() as conn:
        conn.execute(
            """INSERT INTO strategies (id, name, type, symbol, timeframe, params, metrics, status, owner, stage)
            VALUES ('SPEER', 'Peer', 'ema_cross', 'BTC/USDT', '4h', '{}', '{}', 'quick_screen', 'test', 'quick_screen')"""
        )
    body = _peer(candles)
    _mock(monkeypatch, body)
    result = _run(persist=True)
    assert result["is_remote"] and result["run_id"].startswith("B")
    with get_db() as conn:
        row = conn.execute("SELECT * FROM backtest_runs WHERE run_id=?", (result["run_id"],)).fetchone()
        saved = conn.execute("SELECT * FROM backtest_results WHERE result_id=?", (result["run_id"],)).fetchone()
    assert json.loads(row["oos_metrics_json"]) == body["metrics"]["out_of_sample"]
    assert row["robustness_score"] == body["metrics"]["robustness"]
    config = json.loads(saved["config_json"])
    assert config["remote_run_id"] == "peer-1" and config["is_remote"]
    assert config["timeframe"] == "4h" and config["bars"] == len(candles)
    assert config["requested_bars"] == 2048
