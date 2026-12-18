"""A walk-forward can support progression only for the confirmation it measured."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi import HTTPException

from forven import api_core, paper_replay, probation
from forven.db import get_db
from forven.gauntlet import tasks
from forven.gauntlet.legitimacy import walk_forward_measurements
from forven.robustness import engine
from forven.robustness.models import WalkForwardBody
from forven.strategies import backtest, registry
from forven.strategies.execution_contract import EXECUTION_WARMUP
from forven.transition_evidence import validation_artifacts, walk_forward_matches_confirmation
from forven.util import params_fingerprint
from tests.gauntlet_artifact_fixtures import bound_walk_forward, passing_payloads
from tests.test_pipeline_outcome_integrity import _workflow
from tests.test_promotion_execution_contract import _contract

_PIN = "2025-06-01T00:00:00Z"
_START = "2025-02-15T00:00:00Z"
_END = "2025-05-15T12:00:00Z"


@pytest.fixture
def study(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> tuple[dict, WalkForwardBody, dict]:
    workflow = _workflow()
    registry.discover(include_custom=False)
    monkeypatch.setattr(api_core, "get_settings", lambda: {
        "backtest_fee_bps": 9.5, "backtest_slippage_bps": 4.5, "backtest_include_funding": False,
        "walkforward_purge_gap": 0, "walkforward_embargo_pct": 0.0,
    })
    monkeypatch.setattr(backtest, "_should_use_process_isolation", lambda: False)
    contract = _contract(initial_capital=5200, execution_controls={"stop_loss_pct": 0.05})
    body = WalkForwardBody(
        strategy_id=workflow["strategy_id"], symbol="ETH/USDT", timeframe="1h", baseline_result_id="confirmation",
        start_date="2025-01-01T00:00:00Z", oos_start=_START, end_date=_END, as_of=_PIN,
    )
    api_core._persist_backtest_result_row(
        strategy_id=body.strategy_id, result_id=body.baseline_result_id, result_type="backtest",
        symbol=body.symbol, timeframe=body.timeframe, start_date=_START, end_date=_END,
        metrics={"total_trades": 83, "sharpe": 1.5}, config={
            "status": "succeeded", "as_of": _PIN, "whole_window": True, "params": {}, "execution_contract": contract,
        },
    )
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_steps SET status='passed',result_id=? WHERE workflow_id=? AND step_key='confirmation_backtest'",
            (body.baseline_result_id, workflow["id"]),
        )
    return workflow, body, contract


def _selected(sid: str, *, summary: bool = False) -> list[str]:
    with get_db() as conn:
        return [row["result_id"] for row, _ in validation_artifacts(conn, sid, params_fingerprint({}), summary_only=summary)]


@pytest.mark.parametrize("gaps", [False, True])
def test_real_folds_replay_frozen_economics_and_support_both_readers(
    study: tuple[dict, WalkForwardBody, dict], monkeypatch: pytest.MonkeyPatch, gaps: bool,
) -> None:
    workflow, body, contract = study
    if gaps:
        settings = api_core.get_settings()
        contract["include_funding"] = True
        # A standalone replay can enqueue before strategy discovery has finished.
        monkeypatch.setattr("forven.strategies.identity.strategy_source_identity", lambda _: {})
        monkeypatch.setattr(api_core, "get_settings", lambda: {
            **settings, "walkforward_cv_method": "rolling", "walkforward_purge_gap": 3,
            "walkforward_embargo_pct": .02, "backtest_include_funding": True,
        })
    dates = pd.date_range(body.start_date, body.end_date, freq="h", tz="UTC")
    rng = np.random.default_rng(481)
    price = 100 + np.cumsum(rng.normal(.01, .42, len(dates)))
    frame = pd.DataFrame({
        "open": price - .02, "high": price + .09, "low": price - .08, "close": price,
        "volume": 2000, "funding_rate": .0001,
    }, index=dates)
    confirmation = backtest.backtest_strategy(
        strategy_id=body.strategy_id, strategy_type="rsi_momentum", asset="ETH", timeframe="1h",
        params={}, leverage=2.0, fee_bps=3.0, slippage_bps=1.0, initial_capital=5200,
        execution_controls={"stop_loss_pct": .05}, trade_mode="long_only", regime_gate=False,
        candles_df=frame, start_date=body.oos_start, end_date=body.end_date, whole_window=True,
        persist_legacy_run=False, sync_strategy_state=False,
    )
    assert not confirmation.get("error"), confirmation.get("error")
    assert confirmation["metrics"]["execution_contract"] == contract
    with get_db() as conn:
        conn.execute(
            """UPDATE backtest_results SET config_json=json_set(config_json,'$.execution_contract',json(?)),
               metrics_json=?,start_date=?,end_date=? WHERE result_id=?""",
            (json.dumps(contract), json.dumps(confirmation["metrics"], default=str), confirmation["start_date"],
             confirmation["end_date"], body.baseline_result_id),
        )

    def load(**kwargs: Any) -> pd.DataFrame:
        assert kwargs["asset"] == "ETH" and kwargs["as_of"] == _PIN
        return frame

    monkeypatch.setattr(backtest, "load_backtest_candles", load)
    measured = engine.run_walk_forward_inline(body, source="gauntlet")
    assert measured["execution_contract"] == contract
    observations, gap = walk_forward_measurements(measured)
    assert gap is None and round(observations["avg_oos_sharpe"], 5) == measured["avg_oos_sharpe"]
    assert measured["baseline_hurdle"]["trend_baseline"]["cost_bps"] == 4
    assert measured["oos_start"] == pd.Timestamp(_START).isoformat()
    assert (measured["purge_bars"] > 0 and measured["embargo_bars"] > 0) is gaps
    rid = measured["persisted_result_id"]
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_steps SET status='passed',result_id=? WHERE workflow_id=? AND step_key='walk_forward'",
            (rid, workflow["id"]),
        )
    assert _selected(body.strategy_id) == _selected(body.strategy_id, summary=True) == [rid]
    verdict = probation.robustness_verdicts(
        body.strategy_id, ["walk_forward"], contract={**contract, "result_id": body.baseline_result_id},
    )["walk_forward"]
    assert "evidence" in verdict


@pytest.mark.parametrize("change", [
    {"oos_start": None}, {"oos_start": "2025-03-01"}, {"start_date": _START},
    {"end_date": "2025-05-14"}, {"as_of": None}, {"as_of": "2025-06-02"}, {"timeframe": "1d"},
])
def test_shortened_or_unpinned_requests_do_not_start_a_rerun(
    study: tuple[dict, WalkForwardBody, dict], change: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, body, _ = study
    monkeypatch.setattr(backtest, "walk_forward", lambda **_: pytest.fail("invalid request reached the worker"))
    with pytest.raises(HTTPException) as error:
        engine._run_walk_forward_analysis(body.model_copy(update=change))
    assert error.value.status_code == 409


def test_manual_study_cannot_pick_an_easier_training_prefix_or_fold_count(
    study: tuple[dict, WalkForwardBody, dict], monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow, body, contract = study
    api_core._persist_backtest_result_row(
        strategy_id=body.strategy_id, result_id="search", result_type="optimization", symbol=body.symbol,
        timeframe="1h", start_date=body.start_date, end_date=_END, metrics={"n_trials": 40},
        config={"selection_window": {"start": body.start_date, "end": "2025-02-14T23:00:00Z"},
                "validation_window": {"start": _START, "end": _END}},
    )
    with get_db() as conn:
        conn.execute(
            """UPDATE gauntlet_steps SET output_json='{"result_id":"search"}'
               WHERE workflow_id=? AND step_key='validation_optimization'""", (workflow["id"],),
        )
        conn.execute(
            "UPDATE gauntlet_workflows SET settings_snapshot_json=? WHERE id=?",
            (json.dumps({"walk_forward": {"n_folds": 5}}), workflow["id"]),
        )
    monkeypatch.setattr(backtest, "walk_forward", lambda **_: pytest.fail("invalid request reached the worker"))
    for change in ({"start_date": "2025-02-01"}, {"n_splits": 2}):
        with pytest.raises(HTTPException) as error:
            engine._run_walk_forward_analysis(body.model_copy(update=change))
        assert error.value.status_code == 409
    proof, job = bound_walk_forward(
        passing_payloads()["walk_forward"], contract=contract, baseline_result_id=body.baseline_result_id,
        start=_START, end=_END, as_of=_PIN,
    )
    for rid, prefix in (("matching", body.start_date), ("shorter", "2025-02-01")):
        job["request"]["start_date"] = prefix
        api_core._persist_backtest_result_row(
            strategy_id=body.strategy_id, result_id=rid, result_type="walk_forward", symbol=body.symbol,
            timeframe=body.timeframe, start_date=prefix, end_date=_END, metrics=proof, config=job,
        )
    assert _selected(body.strategy_id) == ["matching"]


@pytest.mark.parametrize("whole", [True, False])
def test_stored_proof_requires_original_window_economics_and_chronological_folds(whole: bool) -> None:
    contract = _contract()
    baseline = {"result_id": "confirmation", "start_date": _START, "end_date": _END,
                "timeframe": "1h", "symbol": "ETH/USDT"}
    config = {"whole_window": whole, "execution_contract": contract, "as_of": _PIN}
    measured, job = bound_walk_forward(
        passing_payloads()["walk_forward"], contract=contract, baseline_result_id="confirmation",
        start=_START, end=_END, whole_window=whole, as_of=_PIN,
    )
    request = job["request"]
    first = pd.Timestamp(_START) + pd.Timedelta(hours=0 if whole else EXECUTION_WARMUP)
    assert request["oos_start"] == first.isoformat()
    assert walk_forward_matches_confirmation(baseline, config, request, measured)
    # A finer optimizer grid can legitimately fall between two complete candles.
    rounded = {**request, "oos_start": (first - pd.Timedelta(minutes=30)).isoformat(),
               "end_date": (pd.Timestamp(_END) + pd.Timedelta(minutes=30)).isoformat()}
    assert walk_forward_matches_confirmation(baseline, config, rounded, measured) is whole
    for changed in (
        {"oos_start": (first + pd.Timedelta(hours=1)).isoformat()}, {"end_date": "2025-05-14"},
        {"execution_contract": {**contract, "fee_bps": 0}}, {"execution_contract": {**contract, "leverage": 5}},
        {"as_of": None}, {"symbol": "BTC"}, {"trade_mode": "both"},
        {"baseline_hurdle": {"trend_baseline": {"trade_mode": "long_only", "cost_bps": 0}}},
    ):
        assert not walk_forward_matches_confirmation(baseline, config, request, {**measured, **changed})
    corrupt = deepcopy(measured)
    corrupt["splits"][1]["date_range"]["split_at"] = corrupt["splits"][0]["date_range"]["end"]
    assert not walk_forward_matches_confirmation(baseline, config, request, corrupt)
    corrupt = deepcopy(measured)
    corrupt["splits"][0]["in_sample"]["end_date"] = corrupt["oos_start"]
    assert not walk_forward_matches_confirmation(baseline, config, request, corrupt)
    # A later test start can match the reported leg yet leave an unexplained
    # hole between it and the preceding period.
    corrupt = deepcopy(measured)
    second = corrupt["splits"][1]
    shifted = (pd.Timestamp(second["date_range"]["split_at"]) + pd.Timedelta(hours=1)).isoformat()
    second["date_range"]["split_at"] = second["out_of_sample"]["start_date"] = shifted
    assert not walk_forward_matches_confirmation(baseline, config, request, corrupt)
    for field, value in (("split", 5), ("warmup_bars", 20)):
        corrupt = deepcopy(measured)
        corrupt["splits"][1][field] = value
        assert not walk_forward_matches_confirmation(baseline, config, request, corrupt)
    assert not walk_forward_matches_confirmation(baseline, config, {**request, "baseline_result_id": "old"}, measured)


def test_gauntlet_receives_the_confirmation_and_holds_drift_without_merit_failure(
    study: tuple[dict, WalkForwardBody, dict], monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow, body, _ = study
    windows = ({"start": body.start_date, "end": "2025-02-14"}, {"start": _START, "end": _END})
    monkeypatch.setattr(tasks, "_workflow_optimization_windows", lambda *_: windows)
    monkeypatch.setattr(tasks, "_load_result_payload", lambda *_: {
        "config": {"selection_window": windows[0], "validation_window": windows[1]},
    })
    monkeypatch.setattr(tasks, "_independent_window_issue", lambda *_: None)
    monkeypatch.setattr(tasks, "_dated_wfa_window_issue", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "_workflow_as_of", lambda *_: _PIN)
    monkeypatch.setattr(api_core, "get_settings", lambda: {"backtest_include_funding": True})

    def run(request: WalkForwardBody) -> dict:
        assert request.baseline_result_id == body.baseline_result_id
        return engine._run_walk_forward_analysis(request)

    monkeypatch.setattr(tasks, "_run_walk_forward", run)
    hold = tasks.run_walk_forward(workflow, {})
    assert hold["status"] == "blocked_operator" and hold["merit"] is False
    assert "Funding settings" in hold["message"]


@pytest.mark.parametrize("retry", ["failed", "queued", "missing_dates", "wrong_cost", "broken_json", "measured_fail"])
def test_current_retry_cannot_revive_an_old_pass(
    study: tuple[dict, WalkForwardBody, dict], retry: str,
) -> None:
    workflow, body, contract = study
    proof, job = bound_walk_forward(
        {**passing_payloads()["walk_forward"], "baseline_hurdle": {"n_days": 90, "alpha_pct": 2}},
        contract=contract, baseline_result_id=body.baseline_result_id, start=_START, end=_END, as_of=_PIN,
    )

    def verdict() -> str:
        return probation.robustness_verdicts(
            body.strategy_id, ["walk_forward"], contract={**contract, "result_id": body.baseline_result_id},
        )["walk_forward"]["status"]

    def persist(rid: str) -> None:
        api_core._persist_backtest_result_row(
            strategy_id=body.strategy_id, result_id=rid, result_type="walk_forward",
            symbol=body.symbol, timeframe=body.timeframe, start_date=body.start_date, end_date=_END,
            metrics=proof, config=job,
        )

    persist("older")
    assert verdict() == "pass"
    job["source"] = "gauntlet"
    if retry in {"failed", "queued"}:
        job["status"] = retry
        proof = {"status": retry}
    elif retry == "missing_dates":
        job["request"].pop("oos_start")
    elif retry == "wrong_cost":
        proof["execution_contract"] = {**contract, "slippage_bps": 0}
    elif retry == "measured_fail":
        proof["verdict"] = "FAIL"
    persist("new")
    with get_db() as conn:
        conn.execute(
            "UPDATE gauntlet_steps SET status='passed',result_id='new' WHERE workflow_id=? AND step_key='walk_forward'",
            (workflow["id"],),
        )
        if retry == "broken_json":
            conn.execute("UPDATE backtest_results SET metrics_json='{' WHERE result_id='new'")
    expected = "fail" if retry == "measured_fail" else "missing"
    assert verdict() == expected
    if retry in {"wrong_cost", "broken_json", "missing_dates"}:
        assert _selected(body.strategy_id) == _selected(body.strategy_id, summary=True) == []
    elif retry != "measured_fail":
        assert _selected(body.strategy_id) == _selected(body.strategy_id, summary=True) == ["new"]
    with get_db() as conn:
        previous = conn.execute("SELECT metrics_json FROM backtest_results WHERE result_id='older'").fetchone()
        historical = {**json.loads(previous[0]), "verdict": "FAIL"}
        conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='older'", (json.dumps(historical),))
    # An incomplete retry cannot erase a real failure either.
    assert verdict() == "fail"


@pytest.mark.parametrize("corrupt", [None, "capital", "market"])
def test_paper_replay_reuses_only_the_matching_measured_contract(
    study: tuple[dict, WalkForwardBody, dict], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, corrupt: str | None,
) -> None:
    _, body, contract = study
    inputs = {
        "as_of": _PIN, "admitted_at": _PIN, "contract": contract, "whole_window": True,
        "start": _START, "end": _END, "oos_start": _START, "oos_end": _END,
    }
    optimizer = {"selection_window": {"start": body.start_date}, "validation_window": {"start": _START, "end": _END}}
    proof, job = bound_walk_forward(
        passing_payloads()["walk_forward"], contract=contract, baseline_result_id=body.baseline_result_id,
        start=_START, end=_END, as_of=_PIN,
    )
    job["request"] = body.model_dump(mode="json")
    for rid in ("prior", "latest"):
        if corrupt == "capital" and rid == "latest":
            proof["execution_contract"] = {**contract, "initial_capital": 999}
        api_core._persist_backtest_result_row(
            strategy_id=body.strategy_id, result_id=rid, result_type="walk_forward",
            symbol="BTC/USDT" if corrupt == "market" and rid == "latest" else body.symbol,
            timeframe=body.timeframe, start_date=body.start_date, end_date=_END, metrics=proof, config=job,
        )
    monkeypatch.setattr(paper_replay, "_copy_trades", lambda *_: True)
    stamps: dict[str, str] = {}
    with get_db() as conn, closing(sqlite3.connect(":memory:")) as scratch:
        scratch.execute(conn.execute("SELECT sql FROM sqlite_master WHERE name='backtest_results'").fetchone()[0])
        strategy = dict(conn.execute("SELECT * FROM strategies WHERE id=?", (body.strategy_id,)).fetchone())
        conn.execute(
            "UPDATE backtest_results SET metrics_json=? WHERE result_id=?",
            (json.dumps({"total_trades": 83, "start_date": _START, "end_date": _END}), body.baseline_result_id),
        )
        paper_replay._reuse(conn, scratch, inputs, strategy, tmp_path, optimizer, {"walk_forward": {}}, stamps)
    expected = {"confirmation"} if corrupt else {"confirmation", "latest"}
    assert set(stamps) == expected
