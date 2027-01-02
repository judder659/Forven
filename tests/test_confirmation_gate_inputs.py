"""A malformed confirmation cannot be scored as a loss or clear a safety threshold."""

from __future__ import annotations

import copy
import json

import pytest

from forven import paper_replay, pipeline_comparisons, policy
from forven.db import get_db
from tests.test_gauntlet_paper_bypass_fix import _PASS_METRICS, _insert_gauntlet, _stub_prereqs


@pytest.mark.parametrize(("change", "expected"), [
    ({"total_return_pct": -0.0001}, "return_reject"),
    ({"max_drawdown_pct": 0.30673}, "drawdown_reject"),
    ({"max_drawdown_pct": 0.30673, "funding_complete": False}, "missing_data"),
    ({"profit_factor": 0.98}, "profit_factor_reject"),
    ({"sharpe": 0}, "sharpe_reject"),
    ({"profit_factor": None}, "unverified_test"),
    ({"sharpe": 10.0}, "confirmation"),
])
def test_private_recheck_explains_confirmation_before_expensive_tests(
    monkeypatch: pytest.MonkeyPatch, change: dict, expected: str,
) -> None:
    metrics = copy.deepcopy(_PASS_METRICS)
    metrics["out_of_sample"].update(change)
    inputs = policy._normalize_pipeline_config({"paper_door": {"mode": "research"}})
    monkeypatch.setattr(paper_replay, "_battery", lambda *args: pytest.fail("unnecessary simulations"))
    with pytest.raises(paper_replay._Hold, match=f"^{expected}$"):
        paper_replay._battery_after_confirmation({}, metrics, inputs, {"walk_forward"})


@pytest.mark.parametrize("mode", ["research", "strict"])
def test_replay_uses_same_trade_floor_and_only_a_full_battery_can_continue(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    inputs = policy._normalize_pipeline_config({
        "paper_door": {"mode": mode, "min_trades": 30 if mode == "research" else 20},
        "gauntlet": {"min_trades": 30 if mode == "strict" else 20},
    })
    workflow = {"strategy_id": "S01"}
    required = policy._required_battery(inputs["gauntlet"])
    metrics = {**_PASS_METRICS, "total_trades": 29}
    calls = []

    def battery(wf: dict, tests: set[str]) -> dict:
        calls.append((wf, tests))
        raise paper_replay._Hold("fold_coverage")

    monkeypatch.setattr(paper_replay, "_battery", battery)
    with pytest.raises(paper_replay._Hold, match="^sample_insufficient$"):
        paper_replay._battery_after_confirmation(workflow, metrics, inputs, required)
    assert not calls
    metrics["total_trades"] = 30
    with pytest.raises(paper_replay._Hold, match="^fold_coverage$"):
        paper_replay._battery_after_confirmation(workflow, metrics, inputs, required)
    assert calls == [(workflow, required)]


def _evaluate(monkeypatch: pytest.MonkeyPatch, metrics: dict, mode: str = "research") -> tuple[bool, str]:
    _stub_prereqs(monkeypatch, {})
    with get_db() as conn:
        _insert_gauntlet(conn, "confirmation", metrics)
    cfg = policy._normalize_pipeline_config({"paper_door": {"mode": mode}})
    return policy._evaluate_gauntlet_gate("confirmation", cfg, dry_run=True)


@pytest.mark.parametrize(("field", "value"), [
    ("sharpe", None), ("sharpe", "nan"), ("sharpe", True),
    ("profit_factor", None), ("profit_factor", "NaN"), ("profit_factor", "missing"),
    ("profit_factor", True), ("max_drawdown_pct", "NaN"), ("max_drawdown_pct", "bad"),
    ("total_return_pct", "nan"), ("total_return_pct", "bad"),
])
def test_bad_confirmation_fields_are_evidence_absence(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, field: str, value: object,
) -> None:
    metrics = copy.deepcopy(_PASS_METRICS)
    metrics["out_of_sample"][field] = value
    with pipeline_comparisons.capture() as observations:
        passed, reason = _evaluate(monkeypatch, metrics)
    assert not passed
    assert isinstance(reason, policy.GateRejection)
    assert policy.classify_rejection_reason(reason) == ("no_metrics_error", "evidence")
    assert "confirmation" in reason.lower()
    assert not any(item["passed"] is False for item in observations)
    json.dumps(observations, allow_nan=False)


@pytest.mark.parametrize(("value", "code"), [
    (None, "no_metrics_error"), (True, "no_metrics_error"), (20.5, "no_metrics_error"),
    (-1, "no_metrics_error"), (0, "zero_trade"), (7, "insufficient_trades"),
])
def test_a_bad_or_small_confirmation_count_cannot_issue_a_strike(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, value: object, code: str,
) -> None:
    metrics = {**_PASS_METRICS, "total_trades": value}
    passed, reason = _evaluate(monkeypatch, metrics)
    assert not passed, reason
    assert isinstance(reason, policy.GateRejection)
    assert policy.classify_rejection_reason(reason) == (code, "evidence")


@pytest.mark.parametrize("bad_count", [True, "NaN", -5, 25.5])
def test_corrupt_split_cannot_borrow_a_healthy_headline_count(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, bad_count: object,
) -> None:
    metrics = copy.deepcopy(_PASS_METRICS)
    metrics["in_sample"] = {"total_trades": 26}
    metrics["out_of_sample"]["total_trades"] = bad_count
    passed, reason = _evaluate(monkeypatch, metrics)
    assert not passed
    assert policy.classify_rejection_reason(reason) == ("no_metrics_error", "evidence")


@pytest.mark.parametrize("mode", ["strict", "research"])
def test_no_losing_trades_and_nested_samples_survive_serialized_aggregate_fields(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    oos = {**_PASS_METRICS["out_of_sample"], "profit_factor": None, "profit_factor_is_infinite": True}
    metrics = {"is": {"num_trades": 12}, "oos": {"metrics": oos, "trades": 11}}
    with pipeline_comparisons.capture() as comparisons:
        passed, reason = _evaluate(monkeypatch, metrics, mode)
    assert passed, reason
    assert next(c for c in comparisons if c["metric"] == "trades")["current"] == 23
    pf = next(c for c in comparisons if c["metric"] == "oos_profit_factor")
    assert pf["current"] is None and pf["passed"] is True and pf["unbounded"] is True
    json.dumps(comparisons, allow_nan=False)


def test_explicit_losing_profit_factor_still_fails_on_merit(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics = copy.deepcopy(_PASS_METRICS)
    metrics["out_of_sample"]["profit_factor"] = 0.0
    passed, reason = _evaluate(monkeypatch, metrics)
    assert not passed
    assert isinstance(reason, policy.GateRejection)
    assert policy.classify_rejection_reason(reason) == ("profit_factor_reject", "merit")


def _bound_workflow(monkeypatch: pytest.MonkeyPatch, screen: dict, confirmation: dict) -> str:
    from forven.gauntlet.store import create_or_get_workflow
    from forven.strategies import registry
    from tests.gauntlet_artifact_fixtures import confirmation_config
    from tests.test_promotion_execution_contract import _contract

    registry.discover(include_custom=False)
    _stub_prereqs(monkeypatch, {})
    with get_db() as conn:
        _insert_gauntlet(conn, "bound", screen)
        conn.execute("UPDATE strategies SET symbol='ETH/USDT', timeframe='1h', params='{}' WHERE id='bound'")
    workflow = create_or_get_workflow(strategy_id="bound", settings_snapshot={})
    confirmation = copy.deepcopy(confirmation)
    start, end = "2025-01-01", "2025-06-01"
    oos = confirmation["out_of_sample"]
    split = bool(confirmation.get("in_sample", {}).get("total_trades"))
    if split:
        confirmation["in_sample"].update(start_date=start, end_date="2025-04-30")
    oos.setdefault("total_trades", confirmation["total_trades"])
    oos.update(start_date="2025-05-01" if split else start, end_date=end, avg_trade_pct=.002)
    confirmation.update(total_trades=oos["total_trades"], scored_window="split" if split else "whole")
    config = confirmation_config(_contract(), "ETH/USDT", whole_window=not split)
    with get_db() as conn:
        for rid, metrics in (("confirmed", confirmation), ("unrelated-later", screen)):
            conn.execute(
                "INSERT INTO backtest_results(result_id, strategy_id, result_type, metrics_json, config_json, "
                "symbol, timeframe, start_date, end_date) VALUES (?, 'bound', 'backtest', ?, ?, 'ETH/USDT', '1h', ?, ?)",
                (rid, json.dumps(metrics), json.dumps(config), start, end),
            )
        conn.execute(
            "UPDATE gauntlet_steps SET status='passed', result_id='confirmed' "
            "WHERE workflow_id=? AND step_key='confirmation_backtest'", (workflow["id"],),
        )
    return workflow["id"]


@pytest.mark.parametrize("mode", ["strict", "research"])
@pytest.mark.parametrize("losing_confirmation", [True, False])
def test_paper_gate_scores_the_bound_result_instead_of_screen_or_latest(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, mode: str, losing_confirmation: bool,
) -> None:
    win = copy.deepcopy(_PASS_METRICS)
    win["out_of_sample"]["total_return_pct"] = 0.0768
    loss = copy.deepcopy(win)
    loss["out_of_sample"]["total_return_pct"] = -0.08596
    screen, confirmed = (win, loss) if losing_confirmation else (loss, win)
    _bound_workflow(monkeypatch, screen, confirmed)
    policy.save_pipeline_config({"paper_door": {"mode": mode}})
    with pipeline_comparisons.capture() as comparisons:
        passed, reason = policy.evaluate_promotion("bound", "gauntlet", "paper", dry_run=True)
    assert passed is not losing_confirmation, reason
    if losing_confirmation:
        assert policy.classify_rejection_reason(reason) == ("return_reject", "merit")
    measured = next(c for c in comparisons if c["metric"] == "return_pct")
    assert measured["current"] == pytest.approx(-8.596 if losing_confirmation else 7.68)
    with get_db() as conn:
        assert json.loads(conn.execute("SELECT metrics FROM strategies WHERE id='bound'").fetchone()[0]) == screen
        assert not conn.execute("SELECT 1 FROM gate_rejections WHERE strategy_id='bound'").fetchone()


@pytest.mark.parametrize("change", [
    "UPDATE gauntlet_steps SET status='running' WHERE step_key='confirmation_backtest'",
    "UPDATE gauntlet_steps SET result_id=NULL WHERE step_key='confirmation_backtest'",
    "UPDATE backtest_results SET deleted_at=datetime('now') WHERE result_id='confirmed'",
    "INSERT INTO backtest_result_trash VALUES ('confirmed', datetime('now'))",
    "UPDATE backtest_results SET config_json='{\"what_if\":true}' WHERE result_id='confirmed'",
    "UPDATE backtest_results SET config_json='{\"offline_example\":true}' WHERE result_id='confirmed'",
    "UPDATE backtest_results SET config_json='{\"status\":\"pending\"}' WHERE result_id='confirmed'",
    "UPDATE backtest_results SET config_json='{\"engine_version\":1}' WHERE result_id='confirmed'",
    "UPDATE backtest_results SET metrics_json='broken' WHERE result_id='confirmed'",
    "UPDATE backtest_results SET metrics_json='{}' WHERE result_id='confirmed'",
    "UPDATE backtest_results SET result_type='optimization' WHERE result_id='confirmed'",
    "UPDATE backtest_results SET strategy_id='other' WHERE result_id='confirmed'",
])
def test_unusable_workflow_confirmation_cannot_borrow_screen_scores(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    _bound_workflow(monkeypatch, _PASS_METRICS, _PASS_METRICS)
    with get_db() as conn:
        _insert_gauntlet(conn, "other", _PASS_METRICS)
        conn.execute(change)
    passed, reason = policy.evaluate_promotion("bound", "gauntlet", "paper", dry_run=True)
    assert not passed, reason
    assert policy.classify_rejection_reason(reason)[1] == "evidence"
    assert "confirmation" in reason.lower()


def test_confirmation_edit_before_stage_commit_invalidates_the_pass(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import brain, db
    from forven.strategies import registry

    _bound_workflow(monkeypatch, _PASS_METRICS, _PASS_METRICS)
    monkeypatch.setattr(registry, "runtime_unloadable_reason", lambda *a: None)
    monkeypatch.setattr(db, "find_duplicate_trading_strategy", lambda *a, **kw: None)
    monkeypatch.setattr(brain, "_requires_operator_promotion_approval", lambda *a: True)

    def change_after_gate(*args: object, **kwargs: object) -> tuple[bool, str]:
        passed, reason = policy.evaluate_promotion("bound", "gauntlet", "paper", dry_run=True)
        assert passed, reason
        with get_db() as conn:
            conn.execute("UPDATE backtest_results SET metrics_json='{}' WHERE result_id='confirmed'")
        return passed, reason

    monkeypatch.setattr(brain, "evaluate_promotion", change_after_gate)
    result = brain.transition_stage("bound", "paper", actor="system")
    assert result["to"] == "gauntlet" and result["reason_code"] == "stale_validation", result
    assert "confirmation" in result["blocked_reason"].lower()
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM approvals WHERE target_id='bound'").fetchone()


def test_dsr_uses_the_same_confirmation_even_after_a_new_backtest(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.gauntlet.deflated_sharpe import compute_strategy_dsr

    _bound_workflow(monkeypatch, _PASS_METRICS, _PASS_METRICS)
    reads: list[str] = []

    def read(result_id: str, *, remote_skip: bool) -> dict:
        reads.append(result_id)
        return {"trades": []}

    monkeypatch.setattr("forven.api_core.get_backtest_result", read)
    compute_strategy_dsr("bound", dry_run=True)
    assert reads == ["confirmed"]


def test_rejection_and_review_quote_the_graded_confirmation(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import brain

    confirmed = copy.deepcopy(_PASS_METRICS)
    confirmed["in_sample"] = {"total_trades": 25}
    confirmed["out_of_sample"].update(total_return_pct=-0.04, total_trades=15, sharpe=-0.23)
    _bound_workflow(monkeypatch, _PASS_METRICS, confirmed)
    passed, reason = policy.evaluate_promotion("bound", "gauntlet", "paper")
    assert not passed and reason.reason_code == "return_reject"
    with get_db() as conn:
        snapshot = brain._strategy_approval_snapshot(conn, "bound")["backtest"]
        logged = json.loads(conn.execute(
            "SELECT metrics_snapshot FROM gate_rejections WHERE strategy_id='bound' AND gate='gauntlet'"
        ).fetchone()[0])
    assert logged["total_trades"] == snapshot["trades"] == 40
    assert logged["sharpe"] == snapshot["sharpe"] == -0.23
    assert logged["total_return_pct"] == snapshot["total_return"] == -0.04


def test_new_workflow_cannot_inherit_a_previous_confirmation(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.gauntlet.store import create_or_get_workflow

    old = _bound_workflow(monkeypatch, _PASS_METRICS, _PASS_METRICS)
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_workflows SET definition_version=1, created_at='2099-01-01' WHERE id=?", (old,))
    assert create_or_get_workflow(strategy_id="bound")["id"] != old
    passed, reason = policy.evaluate_promotion("bound", "gauntlet", "paper", dry_run=True)
    assert not passed and policy.classify_rejection_reason(reason)[1] == "evidence"
