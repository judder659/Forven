"""Observed comparisons follow real gate inputs, including preset and door rules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from forven import pipeline_comparisons as facts
from forven import policy
from forven.db import get_db
from forven.pipeline_explain import explain_pipeline, explain_strategy


def _insert(sid: str, metrics: dict) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id,name,type,stage,status,owner,symbol,timeframe,metrics) "
            "VALUES (?,?,'rsi','quick_screen','quick_screen','brain','BTC/USDT','1h',?)",
            (sid, sid, json.dumps(metrics)),
        )


def test_fair_sample_observations_share_trade_floor_scale_and_boundary_with_policy(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = policy.load_pipeline_config()
    cfg["quick_screen"].update({
        "min_trades": 24, "min_sharpe": 0.45, "min_profit_factor": 1.2,
        "min_total_return_pct": 2, "max_drawdown_pct": 0.25,
    })
    monkeypatch.setattr(policy, "load_pipeline_config", lambda: cfg)
    _insert("S1", {
        "total_trades": 24, "sharpe": 0.45, "profit_factor": 1.2, "total_return_pct": 0.02, "max_drawdown_pct": 0.25,
    })
    _insert("S2", {"total_trades": 23, "sharpe": 1.4})
    single = explain_strategy("S1")["strategy"]
    fleet = {row["id"]: row for row in explain_pipeline()["strategies"]}
    assert fleet["S1"]["comparisons"] == single["comparisons"]
    assert not single["promotable"]
    checks = {row["metric"]: row for row in single["comparisons"]}
    assert checks["trades"]["current"] == checks["trades"]["threshold"] == 24
    assert checks["return_pct"]["current"] == checks["return_pct"]["threshold"] == 2
    assert checks["drawdown_pct"]["current"] == checks["drawdown_pct"]["threshold"] == 25
    assert checks["drawdown_pct"]["unit"] == "%"
    assert checks["sharpe"]["direction"] == "gt"
    assert checks["sharpe"]["current"] == 0.45 and checks["sharpe"]["passed"] is False
    assert all(row["passed"] for key, row in checks.items() if key != "sharpe")
    # Fail-fast skips every downstream metric, so there is no downstream verdict.
    assert [row["metric"] for row in fleet["S2"]["comparisons"]] == ["trades"]
    assert fleet["S2"]["comparisons"][0]["passed"] is False


def test_combined_sample_marks_estimates_and_omits_unjudged_slices(forven_db: Path) -> None:
    _insert("split", {
        "total_trades": 10, "in_sample": {"total_trades": 30, "sharpe": 1.0},
        "out_of_sample": {"total_trades": 10, "sharpe": -0.5},
    })
    checks = {row["metric"]: row for row in explain_strategy("split")["strategy"]["comparisons"]}
    assert checks["trades"]["current"] == 40
    assert checks["sharpe"]["current"] == 0.625
    assert checks["sharpe"]["approximate"] is True
    assert checks["oos_sharpe"]["passed"] is False
    assert checks["return_pct"]["current"] is None and checks["return_pct"]["passed"] is None
    assert checks["drawdown_pct"]["current"] is None and checks["drawdown_pct"]["passed"] is None


def test_observation_is_local_and_does_not_turn_recorded_checks_into_blockers() -> None:
    with facts.capture() as outer:
        facts.recorded_at_paper({"walk_forward": "observe", "param_jitter": "enforce"})
        policy._wfa_consistency_reason(
            {"folds": 3, "pass_rate": 0.2}, {"min_folds": 2},
            {"wfa_fold_pass_rate_min": 0.35}, {"wfa_fold_pass_rate_min": 0.4},
        )
        with facts.capture() as inner:
            policy._mc_dd_floor_reject({"max_dd_p95": 0.43}, 0.40)
        policy._jitter_reason({"pass_rate": 0.7}, {"param_jitter_pass_rate_min": 0.5},
                              {"param_jitter_pass_rate_min": 0.6})
    assert len(inner) == 1
    assert (inner[0]["current"], inner[0]["threshold"], inner[0]["passed"]) == (43, 40, False)
    by_key = {row["metric"]: row for row in outer}
    assert not by_key["wfa_folds"].get("advisory")
    assert by_key["wfa_pass_rate"]["threshold"] == 40
    assert by_key["wfa_pass_rate"]["passed"] is False and by_key["wfa_pass_rate"]["advisory"] is True
    assert by_key["jitter_pass_rate"]["threshold"] == 60
    assert by_key["jitter_pass_rate"]["passed"] is True and not by_key["jitter_pass_rate"].get("advisory")
    assert not facts.is_capturing()
    with pytest.raises(LookupError), facts.capture():
        raise LookupError
    assert not facts.is_capturing()


@pytest.mark.parametrize(("mode", "observed"), [("research", True), ("strict", False)])
def test_gauntlet_capture_uses_resolved_safety_floors_without_changing_the_outcome(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, mode: str, observed: bool,
) -> None:
    from tests.test_gauntlet_paper_bypass_fix import _PASS_METRICS, _cfg, _insert_gauntlet, _stub_prereqs

    cfg = _cfg(safety_floors={"min_trades": 45, "wfa_fold_pass_rate_min": 0.65})
    cfg["paper_door"].update(mode=mode, walk_forward="observe")
    _stub_prereqs(monkeypatch, {"walk_forward": {"status": "pass", "passed": True, "folds": 5, "pass_rate": 0.5}})
    with get_db() as conn:
        _insert_gauntlet(conn, "S-G", _PASS_METRICS)
    expected = policy._evaluate_gauntlet_gate("S-G", cfg, dry_run=True)
    with facts.capture() as rows:
        actual = policy._evaluate_gauntlet_gate("S-G", cfg, dry_run=True)
    assert actual == expected
    comparisons = {row["metric"]: row for row in rows}
    assert comparisons["trades"]["threshold"] == 45
    assert comparisons["wfa_pass_rate"]["threshold"] == 65
    assert comparisons["wfa_pass_rate"]["passed"] is False
    assert bool(comparisons["wfa_pass_rate"].get("advisory")) is observed
    if not observed:
        assert not actual[0] and "Walk-forward" in actual[1]
        assert "mc_dd_p95" not in comparisons
    else:
        assert comparisons["mc_dd_p95"]["passed"] is True


@pytest.mark.parametrize(("enabled", "required"), [(True, True), (True, False), (False, False)])
def test_interval_coverage_label_follows_the_gate_setting(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool, required: bool,
) -> None:
    from tests.test_gauntlet_paper_bypass_fix import _PASS_METRICS, _cfg, _insert_gauntlet, _stub_prereqs

    _stub_prereqs(monkeypatch, {})
    monkeypatch.setattr(policy, "_load_pipeline_settings", lambda: {
        "gate_multi_tf_sweep_enabled": enabled, "gate_multi_tf_sweep_required": required,
        "gate_multi_tf_min_timeframes": 3, "gate_require_artifact_rows_enabled": False,
    })
    monkeypatch.setattr(policy, "timeframe_evidence", lambda sid: ({}, ["1h"], set()))
    with get_db() as conn:
        _insert_gauntlet(conn, "S-TF", _PASS_METRICS)
    cfg = _cfg()
    with facts.capture() as rows:
        outcome = policy._evaluate_gauntlet_gate("S-TF", cfg, dry_run=True)
    assert outcome == policy._evaluate_gauntlet_gate("S-TF", cfg, dry_run=True)
    assert outcome[0] is (not required)
    coverage = [row for row in rows if row["metric"] == "timeframe_count"]
    assert len(coverage) == int(enabled)
    if enabled:
        assert coverage[0]["passed"] is False
        assert bool(coverage[0].get("advisory")) is (not required)


def test_unbounded_profit_factor_keeps_a_truthful_json_safe_observation(forven_db: Path) -> None:
    _insert("no-loss", {
        "total_trades": 30, "sharpe": 1.2, "gross_loss": 0.0, "gross_profit": 200.0,
        "total_return_pct": 0.03, "max_drawdown_pct": 0.01,
    })
    result = explain_strategy("no-loss")
    json.dumps(result, allow_nan=False)
    pf = next(row for row in result["strategy"]["comparisons"] if row["metric"] == "profit_factor")
    assert pf["current"] is None and pf["unbounded"] and pf["passed"]
