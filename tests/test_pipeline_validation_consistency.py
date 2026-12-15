"""Workflow status, the policy gate and ranking must agree on usable measurements."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from forven import policy
from forven.db import get_db
from forven.gauntlet.status import get_strategy_gauntlet_status
from forven.robustness import engine
from forven.util import params_fingerprint
from tests.test_robustness_score_skips_nonresult_rows import _create_strategy, _set_required_tests


@pytest.fixture
def candidate(forven_db: object) -> str:
    _set_required_tests(["walk_forward", "param_jitter"])
    return _create_strategy()


def _insert(
    sid: str, rid: str, metrics: object, config: object, *, kind: str = "param_jitter", seconds: int = 0,
) -> None:
    now = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results (result_id, strategy_id, result_type, symbol, timeframe,
                metrics_json, config_json, created_at) VALUES (?, ?, ?, 'BTC/USDT', '1h', ?, ?, ?)""",
            (rid, sid, kind, json.dumps(metrics), json.dumps(config), now.isoformat()),
        )


def _gate_verdict(sid: str) -> dict | None:
    with get_db() as conn:
        row = conn.execute("SELECT id, verdict FROM strategies WHERE id=?", (sid,)).fetchone()
    checks, _ = policy._extract_gauntlet_verdict_payloads(sid, row, {})
    return checks.get("param_jitter")


_PASS = {"status": "succeeded", "verdict": "PASS", "n_iterations": 30, "pass_rate": 1.0}
_FAIL = {**_PASS, "verdict": "FAIL", "pass_rate": 0.0}


@pytest.mark.parametrize("state", ["failed", "cancelled", "timed_out", "running", "submitted"])
def test_nonresult_on_either_side_cannot_publish_a_pass_or_merit_failure(candidate: str, state: str) -> None:
    _insert(candidate, "job", _PASS, {"status": state})
    assert _gate_verdict(candidate) is None
    view = get_strategy_gauntlet_status(candidate)
    assert view["tests_passed"] == 0 and "parameter_jitter" in view["missing_required"]
    ok, why = policy._check_validation_in_flight(candidate)
    if state in {"running", "submitted"}:
        assert not ok and why.reason_code == "validation_in_flight"
        assert view["tests"]["parameter_jitter"]["status"] in {"pending", "running", "queued"}
    else:
        assert ok and view["tests"]["parameter_jitter"]["verdict"] is None
    assert engine.compute_composite_robustness_score(candidate)["measured_total"] == 0
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=?, config_json=?",
                     (json.dumps({**_FAIL, "status": state}), json.dumps({"status": "succeeded"})))
    assert _gate_verdict(candidate) is None
    assert get_strategy_gauntlet_status(candidate)["tests"]["parameter_jitter"]["status"] != "failed_gate"


@pytest.mark.parametrize("metrics,config", [([], {}), (None, {}), (_PASS, []), (_PASS, "failed")])
def test_non_object_storage_never_crashes_status_or_displaces_a_genuine_measurement(
    candidate: str, metrics: object, config: object,
) -> None:
    _insert(candidate, "measured", _PASS, {"status": "succeeded"}, seconds=2)
    _insert(candidate, "broken", metrics, config)
    view = get_strategy_gauntlet_status(candidate)
    json.dumps(view, allow_nan=False)
    assert view["tests"]["parameter_jitter"]["result_id"] == "measured"
    assert _gate_verdict(candidate)["passed"]
    assert engine.compute_composite_robustness_score(candidate)["passed"] == 1


@pytest.mark.parametrize("excluded", ["what_if", "offline_example", "trash"])
def test_hidden_robustness_cannot_displace_the_latest_measured_alias(candidate: str, excluded: str) -> None:
    _insert(candidate, "old", _FAIL, {"status": "succeeded"}, seconds=4)
    _insert(candidate, "good", _PASS, {"status": "succeeded"}, kind="parameter_jitter", seconds=2)
    _insert(candidate, "hidden", _FAIL, {"status": "succeeded", excluded: True})
    if excluded == "trash":
        with get_db() as conn:
            conn.execute("INSERT INTO backtest_result_trash VALUES ('hidden', datetime('now'))")
    assert _gate_verdict(candidate)["passed"] is True
    assert get_strategy_gauntlet_status(candidate)["tests"]["parameter_jitter"]["result_id"] == "good"
    assert engine._collect_succeeded_validation_types(candidate) == {"param_jitter"}
    score = engine.compute_composite_robustness_score(candidate)
    assert score["passed"] == score["measured_total"] == 1
    # A perfect jitter pass alone must stay below the next required-test band.
    assert score["canonical_total"] == 2 and score["score"] == 99.9
    _insert(candidate, "wfa", {
        "verdict": "PASS", "splits": [
            {"out_of_sample": {"sharpe": 0.8, "total_trades": 12}},
            {"out_of_sample": {"sharpe": 0.9, "total_trades": 14}},
        ],
    }, {"status": "succeeded"}, kind="walk_forward")
    score = engine.compute_composite_robustness_score(candidate)
    assert score["passed"] == score["measured_total"] == score["canonical_total"] == 2
    assert score["score"] == 100


def test_newer_result_for_other_parameters_does_not_displace_the_current_gate(candidate: str) -> None:
    stamp = params_fingerprint({"rsi_period": 14})
    _insert(candidate, "good", _PASS, {"status": "succeeded", "params_hash": stamp}, seconds=2)
    _insert(candidate, "wrong", _FAIL, {"status": "succeeded", "params_hash": "other"})
    assert _gate_verdict(candidate)["passed"]
    assert get_strategy_gauntlet_status(candidate)["tests"]["parameter_jitter"]["result_id"] == "good"
    assert engine._collect_succeeded_validation_types(candidate) == {"param_jitter"}


@pytest.mark.parametrize("key,points", [("composite_robustness_score", 1), ("robustness_score", .5), ("robustness", 50)])
def test_status_points_do_not_turn_a_one_point_score_into_a_perfect_score(
    candidate: str, key: str, points: float,
) -> None:
    with get_db() as conn:
        conn.execute("UPDATE strategies SET metrics=? WHERE id=?", (
            json.dumps({key: 1 if key == "composite_robustness_score" else .5}), candidate,
        ))
    assert get_strategy_gauntlet_status(candidate)["composite_robustness_score"] == points


@pytest.mark.parametrize("flag", ["failed", "what_if", "offline_example", "trash"])
def test_failed_and_diagnostic_results_cannot_fulfill_optimization_or_confirmation(
    candidate: str, flag: str,
) -> None:
    invalid = {"status": "failed" if flag == "failed" else "succeeded", flag: True}
    _insert(candidate, "bad-opt", {"best_params": {"rsi_period": 14}}, invalid, kind="optimization", seconds=4)
    _insert(candidate, "bad-bt", {"total_trades": 20}, invalid, kind="backtest")
    if flag == "trash":
        with get_db() as conn:
            conn.executemany("INSERT INTO backtest_result_trash VALUES (?, datetime('now'))", [("bad-opt",), ("bad-bt",)])
    assert not policy._check_optimization_exists(candidate)[0]
    assert not policy._check_params_applied(candidate)[0]
    _insert(candidate, "ok-opt", {"best_params": {"rsi_period": 14}}, {}, kind="optimization", seconds=5)
    assert policy._check_optimization_exists(candidate)[0] and policy._check_params_applied(candidate)[0]
    assert not policy._check_confirmation_backtest(candidate)[0]
    with get_db() as conn:
        assert not engine._latest_plain_backtest_metrics(conn, candidate)
    _insert(candidate, "ok-bt", {"total_trades": 15}, {}, kind="backtest", seconds=1)
    assert policy._check_confirmation_backtest(candidate)[0]
    with get_db() as conn:
        assert engine._latest_plain_backtest_metrics(conn, candidate)["total_trades"] == 15
