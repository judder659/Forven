"""Fallback testing must spend its archive budget only on measured failures."""
from __future__ import annotations

import json

import pytest

from forven import db, evolution, policy
from tests.test_pipeline_hardening import _committed_matrix, _insert_strategy
from tests.test_quick_screen_fair_sample import _slice

_SID = "S-ABSENCE"


def _prepare(monkeypatch: pytest.MonkeyPatch, metrics: dict, *, attempts: int) -> None:
    _insert_strategy(_SID, stage="quick_screen", owner="simulation-agent", metrics={})
    db.kv_set("forven:settings", {"pipeline_gate_failure_archive_attempts": attempts})
    monkeypatch.setattr(evolution, "_run_backtest_validation_matrix_sync", lambda **kwargs: _committed_matrix(_SID, {
        "best": {"symbol": "ETH/USDT", "timeframe": "1h", "fitness": 0.65,
                 "metrics": metrics},
        "contexts": [],
    }))


def _stage() -> str:
    with db.get_db() as conn:
        return conn.execute("SELECT stage FROM strategies WHERE id=?", (_SID,)).fetchone()[0]


@pytest.mark.parametrize("rule", ["fair_sample", "strict"])
def test_no_measurement_cannot_trigger_a_fallback_archive(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, rule: str,
) -> None:
    policy.save_pipeline_config({"pipeline_preset": "custom", "quick_screen": {"rule": rule}})
    metrics = _slice(trades=45, sharpe=1.3)
    del metrics["max_drawdown_pct"]
    _prepare(monkeypatch, metrics, attempts=1)
    for _ in range(3):
        outcome = evolution.run_testing_step(code_first=True)
        assert outcome["validated"] and not outcome.get("promoted")
        assert _stage() == "quick_screen"
    with db.get_db() as conn:
        events = conn.execute(
            "SELECT details_json FROM strategy_events WHERE strategy_id=? AND reason LIKE 'Gate failure:%'", (_SID,),
        ).fetchall()
        assert len(events) == 3
        assert all(json.loads(event[0])["gate_reason_code"] == "no_metrics_error" for event in events)
        assert all(row[0] == "no_metrics_error" for row in conn.execute(
            "SELECT reason_code FROM gate_rejections WHERE strategy_id=?", (_SID,),
        ))


def test_prior_waits_and_same_day_duplicates_never_spend_merit_attempts(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare(monkeypatch, _slice(trades=45, sharpe=1.3), attempts=2)
    for text, details in (
        ("An opaque historical refusal", {"gate_reason_code": "validation_in_flight"}),
        ("Multi-TF sweep incomplete: 1/3 timeframes tested (4h)", {}),
        ("Quick Screen cannot measure drawdown. Rerun the screen backtest.", {}),
    ):
        db.append_strategy_event(strategy_id=_SID, from_state="quick_screen", to_state="quick_screen",
                                 actor="system", reason=f"Gate failure: {text}", details=details)
    reason = policy.GateRejection("Measured drawdown exceeded the limit", reason_code="drawdown_reject")
    monkeypatch.setattr(evolution, "evaluate_promotion", lambda *args, **kwargs: (False, reason))
    for _ in range(2):
        evolution.run_testing_step(code_first=True)
        assert _stage() == "quick_screen"
    reason = policy.GateRejection("Measured return missed the floor", reason_code="return_reject")
    evolution.run_testing_step(code_first=True)
    assert _stage() == "archived"


def test_structured_absence_beats_reject_wording_and_previous_measured_losses(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare(monkeypatch, _slice(trades=45, sharpe=1.3), attempts=1)
    db.append_strategy_event(strategy_id=_SID, from_state="quick_screen", to_state="quick_screen",
                             actor="system", reason="Gate failure: Measured return below the floor")
    rejection = policy.GateRejection("Archived sample was a Quick screen reject (reject)",
                                     reason_code="stale_validation")
    monkeypatch.setattr(evolution, "evaluate_promotion", lambda *args, **kwargs: (False, rejection))
    evolution.run_testing_step(code_first=True)
    assert _stage() == "quick_screen"
    db.kv_set(evolution._SWEEP_COOLDOWN_KEY, "1970-01-01T00:00:00+00:00")
    evolution._sweep_pipeline_hygiene()
    assert _stage() == "quick_screen"
