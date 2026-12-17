"""Measured evidence required before the first real-money promotion."""

from __future__ import annotations

import math

import pytest

from forven import policy, probation, probation_rules
from forven.db import kv_get, kv_set
from tests.gauntlet_artifact_fixtures import passing_payloads


def _policy() -> dict:
    return policy._normalize_pipeline_config({
        "pipeline_preset": "custom",
        "gauntlet": {"wfa_min_folds": 3, "wfa_min_oos_trades": 20, "wfa_min_oos_sharpe": 0,
                     "wfa_baseline_min_oos_days": 60, "wfa_baseline_hurdle_live": "enforce"},
        "robustness_thresholds": {"wfa_min_fold_trades": 5, "wfa_fold_pass_rate_min": 0.60},
    })


def _metrics(
    scores: tuple[float, ...] = (2, 2, 2, -.5, -.5), counts: tuple[int, ...] = (5, 5, 5, 5, 5),
    *, training: float = 1.0,
) -> dict:
    funding = {"funding_complete": True, "funding_applied": True}
    splits = [{
        "in_sample": {"total_trades": 30, "sharpe": training, **funding},
        "out_of_sample": {"total_trades": n, "trades": n, "sharpe": score, **(funding if n else {})},
    } for score, n in zip(scores, counts, strict=True)]
    avg = math.fsum(scores) / len(scores)
    return {
        "execution_contract": {"include_funding": True}, "status": "succeeded", "verdict": "PASS", "robust": True,
        "splits": splits, "avg_is_sharpe": round(training, 5), "avg_oos_sharpe": round(avg, 5),
        "degradation": round(1 - avg / training if training > 0 else 1, 5),
        "aggregate_oos": {"total_trades": sum(counts), **funding},
        "baseline_hurdle": {"n_days": 60, "alpha_pct": .1, "status": "pass"},
    }


def _review(metrics: dict, cfg: dict | None = None) -> tuple[str, str]:
    return probation._review_robustness_result("walk_forward", metrics, {}, cfg or _policy())


@pytest.mark.parametrize("legacy", [False, "off", 0, None])
def test_safely_upgrade_a_saved_optional_test_without_changing_other_choices(
    forven_db: object, legacy: object,
) -> None:
    cfg = _policy()
    cfg["probation"].update(require_walk_forward=legacy, require_regime_split=True, max_strategies=0)
    kv_set("forven:pipeline_thresholds", cfg)
    kv_set(probation.AUTOMATION_KV_KEY, {"auto_entry": False, "auto_graduate": False})
    assert probation_rules.settings(cfg)["require_walk_forward"] is True
    assert ("walk_forward", "Walk-forward") in probation_rules.required_robustness_tests(cfg["probation"])
    effective = policy.load_pipeline_config()
    cfg["probation"]["require_walk_forward"] = True
    assert effective == cfg == kv_get("forven:pipeline_thresholds")
    assert kv_get(probation.AUTOMATION_KV_KEY) == {"auto_entry": False, "auto_graduate": False}
    assert probation_rules.settings({})["require_regime_split"] is False


def test_only_measured_positive_active_periods_count_toward_the_required_share() -> None:
    assert _review(_metrics())[0] == "pass"  # 3/5, exactly 60%
    two = _metrics((3, 3, 0, -.5, -.5))
    two.update(passed=True, pass_rate=1, folds=15)
    status, detail = _review(two)
    assert status == "fail" and "40%" in detail and "60%" in detail
    assert _review(_metrics((3, 3, -1, -.1, -.1), (8, 8, 5, 4, 4)))[0] == "pass"  # 2/3
    assert _review(_metrics((4, 2, -1, 0, 0), (8, 8, 5, 0, 0)))[0] == "pass"
    cfg = _policy()
    cfg["safety_floors"]["wfa_fold_pass_rate_min"] = .61
    assert _review(_metrics(), cfg)[0] == "fail"


@pytest.mark.parametrize("counts", [(10, 10, 4, 4, 4), (4, 4, 4, 4, 4), (5, 5, 5, 2, 2)])
def test_short_windows_wait_for_evidence_without_a_merit_failure(counts: tuple[int, ...]) -> None:
    assert _review(_metrics(counts=counts))[0] == "missing"


@pytest.mark.parametrize("key,value", [
    ("n_folds", 4), ("fold_count", 5.5), ("total_oos_trades", 26),
    ("oos_trades", True), ("avg_oos_sharpe", None), ("avg_is_sharpe", float("nan")),
    ("avg_oos_sharpe", 2), ("avg_is_sharpe", 0.1), ("degradation", -1),
])
def test_stale_or_malformed_headlines_do_not_override_the_periods(key: str, value: object) -> None:
    assert _review({**_metrics(), key: value})[0] == "missing"


@pytest.mark.parametrize("key,value", [
    ("total_trades", 5.1), ("total_trades", None), ("trades", 6), ("trades", False),
    ("sharpe", float("nan")), ("sharpe", True), ("sharpe", None),
])
def test_a_bad_test_period_is_unusable_even_if_the_summary_still_passes(key: str, value: object) -> None:
    metrics = _metrics()
    metrics["splits"][-1]["out_of_sample"][key] = value
    assert _review(metrics)[0] == "missing"


def test_overflowing_fold_totals_leave_the_review_pending() -> None:
    metrics = _metrics()
    for split in metrics["splits"]:
        split["in_sample"]["sharpe"] = 1e308
    assert _review(metrics)[0] == "missing"


@pytest.mark.parametrize("leg", ["in_sample", "out_of_sample", "aggregate_oos"])
@pytest.mark.parametrize("field", ["funding_applied", "funding_complete"])
def test_pricing_evidence_is_required_on_every_active_leg(leg: str, field: str) -> None:
    metrics = _metrics()
    period = metrics[leg] if leg == "aggregate_oos" else metrics["splits"][0][leg]
    period.pop(field)
    assert _review(metrics)[0] == "missing"
    metrics["execution_contract"]["include_funding"] = False
    assert _review(metrics)[0] == "pass"
    period["funding_complete"] = False
    assert _review(metrics)[0] == "missing"


def test_a_stored_pass_requires_current_thresholds_and_a_real_original_pass() -> None:
    assert _review(_metrics((.65,) * 5))[0] == "pass"
    # At five decimals both look like 35%. The second is actually over the limit.
    assert _review(_metrics((.649999,) * 5))[0] == "fail"
    assert _review(_metrics(training=0))[0] == "fail"
    assert _review({**_metrics(), "verdict": "FAIL"})[0] == "fail"
    assert _review({**_metrics(), "robust": False})[0] == "fail"
    cfg = _policy()
    cfg["gauntlet"]["wfa_min_oos_sharpe"] = 1.01
    assert _review(_metrics(), cfg)[0] == "fail"
    legacy = {**passing_payloads()["walk_forward"], "baseline_hurdle": _metrics()["baseline_hurdle"]}
    assert _review(legacy)[0] == "pass"
    del legacy["splits"][2]["oos_trades"]
    assert _review(legacy)[0] == "missing"


@pytest.mark.parametrize("measurement,expected", [
    (None, "missing"), ({"error": "no prices"}, "missing"), ({"status": "pass"}, "missing"),
    ({"n_days": 59, "alpha_pct": 10}, "missing"), ({"n_days": 60, "alpha_pct": float("inf")}, "missing"),
    ({"n_days": 60, "alpha_pct": 0}, "fail"), ({"n_days": 60, "alpha_pct": -2, "status": "pass"}, "fail"),
    ({"n_days": 60, "alpha_pct": .01, "status": "fail"}, "pass"),
])
def test_benchmark_rechecked_in_enforce_mode_and_advisory_in_observe_mode(
    measurement: dict | None, expected: str,
) -> None:
    metrics = {**_metrics(), "baseline_hurdle": measurement}
    assert _review(metrics)[0] == expected
    cfg = _policy()
    cfg["gauntlet"]["wfa_baseline_hurdle_live"] = "observe"
    assert _review(metrics, cfg)[0] == "pass"


def test_stricter_alpha_evidence_is_respected() -> None:
    cfg = _policy()
    cfg["gauntlet"]["wfa_baseline_min_alpha_t"] = 2
    metrics = _metrics()
    assert _review(metrics, cfg)[0] == "missing"
    metrics["baseline_hurdle"]["alpha_t"] = 1.9
    assert _review(metrics, cfg)[0] == "fail"
    metrics["baseline_hurdle"]["alpha_t"] = 2
    assert _review(metrics, cfg)[0] == "pass"
