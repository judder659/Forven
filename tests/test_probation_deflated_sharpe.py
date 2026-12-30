"""Both manual and automated probation must honor deferred capital checks."""

from __future__ import annotations

import json

import pytest

from forven import db, policy, probation
from forven.gauntlet import deflated_sharpe
from tests.test_probation import _automation, _strategy, _trade
from tests.test_probation import env as env, admission_env as admission_env

pytestmark = [pytest.mark.dsr_gate_default, pytest.mark.gate_plan_defaults]


def _ready() -> None:
    # These cases exercise an operator who requires confidence before admission.
    policy.save_pipeline_config({"robustness_thresholds": {"deflated_sharpe_gate_enabled": True}})
    _strategy("S1", days_in_stage=45)
    for i in range(5):
        _trade("S1", tid=f"m{i}")
    _trade("S1", tid="foreign", kernel=False)
    with db.get_db() as conn:
        for i in range(5):
            conn.execute("UPDATE trades SET net_pnl_pct=? WHERE id=?", (.01 * (i + 1), f"m{i}"))
        conn.execute("UPDATE trades SET net_pnl_pct=5 WHERE id='foreign'")


@pytest.mark.parametrize("measurement", [None, 0, 0.899, True, float("nan"), "worker_error"])
def test_unavailable_or_low_dsr_blocks_manual_and_watchdog_before_any_holdout_draw(
    env: dict, monkeypatch: pytest.MonkeyPatch, measurement: object,
) -> None:
    _ready()
    draws = []
    checked = []

    def compute(sid: str, forward: list[float], **kwargs: object) -> dict:
        checked.append((sid, list(forward), kwargs.get("confirmation_result_id")))
        if measurement == "worker_error":
            raise RuntimeError("worker stopped")
        return {"dsr": measurement, "n_obs_backtest": 40, "n_obs_forward": len(forward), "n_trials": 100}

    def holdout(sid: str, *, submit: bool, stage: str) -> None:
        if submit:
            draws.append(sid)

    monkeypatch.setattr(deflated_sharpe, "compute_live_dsr", compute)
    monkeypatch.setattr(policy, "holdout_gate_reason", holdout)
    monkeypatch.setattr(probation, "_holdout_missing", lambda sid: True)
    report = probation.entry_check("S1", submit_holdout_when_clear=True)
    assert not report["eligible"]
    assert checked == [("S1", pytest.approx([.01, .02, .03, .04, .05]), "validated")]
    assert not report["holdout_submitted"]
    [issue] = report["failing"]
    assert issue["key"] == "deflated_sharpe" and issue["bypassable"] is False
    assert issue["code"] == ("sharpe_reject" if type(measurement) in {int, float}
                              and measurement == measurement else "dsr_unavailable")
    assert issue["required"] == .90
    if measurement == .899:
        assert issue["current"] == .899 and "0.899" in issue["detail"]
    _automation(auto_entry=True)
    for actor, confirm, bypass in (("probation", None, False), ("api", "PROBATION", True)):
        with pytest.raises(probation.ProbationError, match="Deflated Sharpe"):
            probation.start("S1", actor=actor, confirm=confirm, bypass=bypass)
    assert draws == [] and env["transitions"] == []


@pytest.mark.parametrize("status", ["holdout_pending", "holdout_review", "holdout_reject"])
def test_pending_or_failed_held_back_draw_cannot_be_skipped(env: dict, monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    _ready()
    monkeypatch.setattr(deflated_sharpe, "compute_live_dsr", lambda *a, **kw: {"dsr": .95})
    monkeypatch.setattr(policy, "holdout_gate_reason", lambda *a, **kw: ("held-back test unavailable", status))
    with pytest.raises(probation.ProbationError, match="Held-back test"):
        probation.start("S1", actor="api", confirm="PROBATION", bypass=True)
    assert not env["transitions"]


@pytest.mark.parametrize("slow", [False, True])
def test_validated_dsr_and_current_threshold_apply_to_both_probation_paces(
    env: dict, monkeypatch: pytest.MonkeyPatch, slow: bool,
) -> None:
    _ready()
    env["pace"] = (1.0 if slow else 6.0, .01)
    cfg = probation.config()
    cfg["robustness_thresholds"]["min_deflated_sharpe"] = .97
    scored = []

    def score(*a: object, **kw: object) -> dict:
        scored.append(kw["confirmation_result_id"])
        return {"dsr": .96}

    monkeypatch.setattr(deflated_sharpe, "compute_live_dsr", score)
    report = probation.entry_check("S1", cfg)
    assert report["slow"] is slow and not report["eligible"]
    assert "0.96" in report["failing"][0]["detail"] and "0.97" in report["failing"][0]["detail"]
    cfg["robustness_thresholds"]["min_deflated_sharpe"] = .96
    passed = probation.entry_check("S1", cfg)
    assert passed["eligible"]
    check = next(c for c in passed["checks"] if c["key"] == "deflated_sharpe")
    assert check["current"] == check["required"] == .96 and "0.96" in check["detail"]
    assert scored == ["validated", "validated"]


def test_measured_dsr_uses_execution_confirmation_even_with_newer_other_results(
    env: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ready()
    with db.get_db() as conn:
        for result_id in ("validated", "newer"):
            conn.execute(
                """INSERT INTO backtest_results
                   (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json)
                   VALUES (?, 'S1', 'backtest', 'BTC/USDT', '4h', ?, '{}')""",
                (result_id, json.dumps({"total_trades": 100})),
            )

    source = []

    def read(row: dict, cfg: dict) -> tuple[list[float], dict]:
        source.append(row["result_id"])
        return [.01, .012, -.001, .02, .007] * 20, {"result_id": row["result_id"]}

    monkeypatch.setattr(deflated_sharpe, "trade_returns_for_row", read)
    assert probation.entry_check("S1")["eligible"]
    assert source == ["validated"]
    with db.get_db() as conn:
        conn.execute("UPDATE backtest_results SET deleted_at=datetime('now') WHERE result_id='validated'")
    denied = probation.entry_check("S1")
    assert not denied["eligible"] and denied["failing"][0]["code"] == "dsr_unavailable"
    assert source == ["validated"]


def test_corrupt_profile_count_keeps_probation_pending_without_spending_holdout(
    env: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.test_dsr_scopes import _profile_step

    _ready()
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,symbol,timeframe,metrics_json,config_json)
               VALUES ('validated','S1','backtest','BTC/USDT','4h','{"total_trades":50}','{}')"""
        )
    _profile_step("S1", "validated", 1, {"n_candidates": 17, "n_alternatives": -1})
    monkeypatch.setattr(deflated_sharpe, "trade_returns_for_row",
                        lambda *a: ([.01, .012, -.001, .02, .007] * 10, {"result_id": "validated"}))
    submitted = []
    monkeypatch.setattr(policy, "holdout_gate_reason", lambda sid, submit, stage: submitted.append(submit))
    report = probation.entry_check("S1", submit_holdout=True)
    assert not report["eligible"] and submitted == [False]
    [pending] = report["failing"]
    assert pending["ok"] is None and pending["code"] == "dsr_unavailable"
    assert "execution profile comparison count" in pending["detail"]


@pytest.mark.parametrize("changed", [
    "none", "holdout_review", "trash", "search_trials", "contract", "holdout_policy", "preview_trials", "profiles",
])
def test_probation_writer_rechecks_the_scored_ledger_before_authorizing_entries(
    admission_env: dict, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    from forven import brain

    _automation(auto_entry=True)
    _ready()
    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", lambda *a: (True, "ok"))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a: None)
    monkeypatch.setattr(deflated_sharpe, "compute_live_dsr", lambda *a, **kw: {"dsr": .95})
    with db.get_db() as conn:
        for rid, kind in (("validated", "backtest"), ("search", "optimization"), ("sealed", "holdout")):
            conn.execute(
                """INSERT INTO backtest_results
                   (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json)
                   VALUES (?, 'S1', ?, 'BTC/USDT', '4h', ?, '{}')""",
                (rid, kind, json.dumps({"total_trades": 100, "n_trials": 10, "verdict": "PASS"})),
            )
    report = probation.entry_check("S1")
    assert report["eligible"], report["failing"]
    context = {"version": report["version"], "size": probation.knobs()["start_size_pct"], "bypassed": []}
    with db.get_db() as conn:
        if changed == "holdout_review":
            conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='sealed'",
                         (json.dumps({"verdict": "REVIEW"}),))
        elif changed == "trash":
            conn.execute("INSERT INTO backtest_result_trash VALUES ('validated', datetime('now'))")
        elif changed == "search_trials":
            conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='search'",
                         (json.dumps({"n_trials": 2000}),))
        elif changed == "preview_trials":
            conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id='search'",
                         (json.dumps({"discovery": {"preview_trials": 37}}),))
        elif changed == "contract":
            conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id='validated'",
                         (json.dumps({"params": {"period": 24}}),))
    if changed == "holdout_policy":
        db.kv_set("forven:settings", {"research_settings": {"research_holdout": {"enabled": True, "months": 8}}})
    if changed == "profiles":
        from tests.test_dsr_scopes import _profile_step

        _profile_step("S1", "validated", 1, {"n_candidates": 17})
    outcome = brain.transition_stage("S1", "live_graduated", actor="probation",
                                     probation_entry=True, probation_context=context)
    if changed == "none":
        assert outcome["to"] == "live_graduated", outcome
        assert probation.order_scale("S1")[0] == context["size"] / 100
    else:
        assert outcome["to"] == "paper" and outcome["reason_code"] == "stale_validation"
        assert not probation.get_record("S1")


@pytest.mark.parametrize("value, reason, action", [
    (.72, None, "review_strategy"),
    (None, "insufficient_forward_returns", "wait"),
    (None, "confirmation_unavailable", "run_backtest"),
    (.98, None, None),
])
def test_gate_report_shows_the_same_confidence_and_required_repair_on_a_cached_read(
    env: dict, monkeypatch: pytest.MonkeyPatch, value: float | None, reason: str | None, action: str | None,
) -> None:
    from forven import pipeline_comparisons, pipeline_explain

    _ready()
    monkeypatch.setattr(deflated_sharpe, "compute_live_dsr", lambda *a, **kw: {"dsr": value, "reason": reason})
    cfg = probation.config()
    [cached] = probation._ready_entries(cfg)
    for report in (cached, probation.entry_check("S1", cfg)):
        evidence = pipeline_explain._probation_entry_evidence(report)
        rows = pipeline_comparisons.probation_entry(evidence)
        dsr = next(row for row in rows if row["metric"] == "deflated_sharpe")
        assert dsr["current"] == value and dsr["threshold"] == .90
        assert dsr["passed"] is (None if value is None else value >= .90)
        if action:
            [blocked] = report["failing"]
            kind, code, repair = pipeline_explain._paper_check_override(
                blocked, *pipeline_explain._PROBATION_CHECKS["deflated_sharpe"]
            )
            assert kind == ("merit" if value is not None else "evidence")
            assert code == ("sharpe_reject" if value is not None else "dsr_unavailable")
            assert repair[0] == action
        else:
            assert report["eligible"]
