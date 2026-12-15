"""Sizing, fold grading and the paper decision share the operator's effective settings."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from forven import api_core, policy, wfa_window
from forven.api_models import PipelineSettingsUpdateBody
from forven.db import kv_get
from forven.gauntlet import history, tasks


def _artifact(*values: object, trades: int = 10) -> dict:
    return {
        "persisted_result_id": "WFA", "verdict": "FAIL",
        "splits": [{"out_of_sample": {"total_trades": trades, "sharpe": value}} for value in values],
    }


def test_legacy_zero_shows_original_effective_five_and_is_not_written_on_read(forven_db: object) -> None:
    policy.save_pipeline_config({"robustness_thresholds": {"wfa_min_fold_trades": 0}})
    stored = kv_get("forven:pipeline_thresholds")
    assert stored["robustness_thresholds"]["wfa_min_fold_trades"] == 0
    assert api_core.get_settings()["robustness_thresholds"]["wfa_min_fold_trades"] == 5
    assert policy.wfa_insufficient_fold_evidence(_artifact(1.0, 0.3, trades=4))
    assert kv_get("forven:pipeline_thresholds") == stored


def test_settings_reject_empty_folds_and_accept_one_real_trade(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wfa_window, "measured_trade_rate", lambda *args: (1.5, "mock"))
    with pytest.raises(HTTPException) as caught:
        api_core.put_pipeline_settings(PipelineSettingsUpdateBody(updates={
            "robustness_thresholds": {"wfa_min_fold_trades": 0},
        }))
    assert caught.value.status_code == 422 and "wfa_min_fold_trades" in caught.value.detail
    for floor in (1, 7):
        api_core.put_pipeline_settings(PipelineSettingsUpdateBody(updates={
            "robustness_thresholds": {"wfa_min_fold_trades": floor},
        }))
        cfg = policy.load_pipeline_config()
        assert api_core.get_settings()["robustness_thresholds"]["wfa_min_fold_trades"] == floor
        assert history.optimization_history_requirements("S-FOLDS", "1h", 90, cfg)["minimum_trades_per_fold"] == floor
        assert wfa_window.recommended_wfa_window("S-FOLDS", "1h")["min_fold_trades"] == floor
        assert policy.wfa_insufficient_fold_evidence(_artifact(0.7, 0.9, trades=floor - 1))
        assert not policy.wfa_insufficient_fold_evidence(_artifact(0.7, 0.9, trades=floor))


@pytest.mark.parametrize(("threshold", "safety_floor", "expected"), [
    (0, 0.2, "passed"), (0.2, 0.25, "passed"), (0.2, 0.26, "failed_gate"),
])
def test_walk_forward_rescue_uses_the_same_fold_floor_as_the_paper_gate(
    forven_db: object, threshold: float, safety_floor: float, expected: str,
) -> None:
    policy.save_pipeline_config({"robustness_thresholds": {"wfa_fold_pass_rate_min": threshold},
                                 "safety_floors": {"wfa_fold_pass_rate_min": safety_floor}})
    artifact = _artifact(0.7, -0.4, -0.5, -0.6)
    outcome = tasks._robustness_outcome("walk_forward", artifact, required_tests=["walk_forward"])
    payload = policy._validation_row_to_verdict_payload("walk_forward", artifact, {})
    assert outcome["status"] == expected
    assert payload["passed"] is (expected == "passed")


@pytest.mark.parametrize("bad", [True, "nan", "bad", None])
def test_unevaluable_fold_never_becomes_a_merit_strike(forven_db: object, bad: object) -> None:
    artifact = _artifact(bad, -0.5, -0.4)
    outcome = tasks._robustness_outcome("walk_forward", artifact, required_tests=["walk_forward"])
    assert outcome["status"] == "blocked_runtime"
    assert outcome["merit"] is False
    assert outcome["reason_code"] == "invalid_evidence"
    payload = policy._validation_row_to_verdict_payload("walk_forward", artifact, {})
    assert payload["passed"] is False and payload.get("error")


@pytest.mark.parametrize("layout", ["flat", "nested"])
def test_imported_fold_layouts_keep_their_measured_trades_and_sharpe(forven_db: object, layout: str) -> None:
    folds = []
    for sharpe, trades in [(0.4, 8), (-0.2, 9), (0.8, 1)]:
        if layout == "flat":
            folds.append({"oos_sharpe": sharpe, "oos_trades": trades})
        else:
            folds.append({"oos": {"sharpe_ratio": sharpe, "trades": trades}})
    payload = policy._validation_row_to_verdict_payload("walk_forward", {"splits": folds, "verdict": "PASS"}, {})
    assert payload["passed"] is True
    assert payload["folds"] == 2
    assert payload["pass_rate"] == 0.5
