"""The confirmation, advisory readout and admission must describe the same measurements."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from forven import paper_door, policy
from forven.db import get_db
from forven.gauntlet import portfolio_fit, status
from tests.test_confirmation_validation_binding import _bind_execution, _gate, candidate as candidate
from tests.test_data_provenance import fake_lake as fake_lake

pytestmark = [pytest.mark.gate_plan_defaults, pytest.mark.dsr_gate_default]


@pytest.fixture
def bound_strategy(candidate: dict) -> dict:
    _bind_execution()
    return candidate


def _set_average(avg: object) -> None:
    with get_db() as conn:
        row = conn.execute("SELECT metrics_json FROM backtest_results WHERE result_id='new'").fetchone()
        report = json.loads(row[0])
        report["avg_trade_pct"] = avg
        conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='new'", (json.dumps(report),))


def _fit(monkeypatch: pytest.MonkeyPatch, **changes: object) -> None:
    from forven.transition_evidence import workflow_confirmation

    def measured(sid: str, metrics: dict, config: dict, *, expected_result_id: str) -> dict:
        import hashlib

        with get_db() as conn:
            row = workflow_confirmation(conn, sid)
        assert expected_result_id == "new"
        rev = hashlib.sha256(json.dumps(dict(row), sort_keys=True).encode()).hexdigest()
        return {
            "status": "not_applicable", "reason": "empty_peer_set", "result_id": "new",
            "result_revision": rev, "peer_count": 0, "matched_peer_count": 0, "verdict": None,
            "side_expectancy": {"status": "not_applicable", "reason": "single_direction", "verdict": "PASS"},
            **changes,
        }

    monkeypatch.setattr(portfolio_fit, "evaluate_portfolio_fit", measured)


@pytest.mark.parametrize(("average", "verdict", "code"), [
    (None, None, "missing_evidence"), (True, None, "paper_evidence_invalid"),
    ("NaN", None, "paper_evidence_invalid"), (0.0, "FAIL", "thin_edge_reject"),
    (-.0013, "FAIL", "thin_edge_reject"), (.0013, "PASS", None),
])
def test_exact_gross_coverage(bound_strategy: dict, monkeypatch: pytest.MonkeyPatch, average: object,
                              verdict: str | None, code: str | None) -> None:
    _set_average(average)
    _fit(monkeypatch)
    passed, reason = _gate(bound_strategy)
    assert passed == (code is None), reason
    if code:
        assert reason.reason_code == code
        assert policy.classify_rejection_reason(reason)[1] == ("merit" if verdict == "FAIL" else "evidence")
    panel = status.get_strategy_gauntlet_status(bound_strategy["strategy_id"])
    cost = panel["cost_coverage"]
    assert cost["verdict"] == verdict and cost["result_id"] == "new"
    assert cost["policy_revision"] and panel["portfolio_fit"]["policy_revision"] == cost["policy_revision"]
    assert cost["coverage"] == (pytest.approx((average + .0013) / .0013) if verdict else None)
    assert panel["promotion_reason_code"] == code
    assert panel["ready_for_paper"] == passed


@pytest.mark.parametrize(("check", "change", "code"), [
    ("portfolio_correlation", {"status": "unavailable", "reason": "incomplete_peer_coverage"}, "missing_evidence"),
    ("portfolio_correlation", {"status": "error", "reason": "lookup_failed"}, "verification_failure"),
    ("portfolio_correlation", {"status": "measured", "verdict": "FAIL"}, "redundant_correlated_twin"),
    ("side_expectancy", {"status": "unavailable", "reason": "missing_directional_counts"}, "missing_evidence"),
    ("side_expectancy", {"status": "measured", "verdict": "FAIL"}, "losing_side_leg"),
])
def test_required_evidence_holds_or_rejects_but_advisory_warns(
    bound_strategy: dict, monkeypatch: pytest.MonkeyPatch, check: str, change: dict, code: str,
) -> None:
    _set_average(.002)
    _fit(monkeypatch, **({check: change} if check == "side_expectancy" else change))
    passed, reason = _gate(bound_strategy)
    assert not passed and reason.reason_code == code, reason
    cfg = policy.load_pipeline_config()
    cfg["paper_door"][check] = "observe"
    policy.save_pipeline_config(cfg)
    passed, reason = _gate(bound_strategy)
    assert passed and "warnings" in reason, reason
    assert paper_door.resolve({"paper_door": {"mode": "strict", check: "observe"}})[check] == "enforce"


def test_unknown_portfolio_is_a_retryable_hold(bound_strategy: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_average(.002)

    def offline(*args: object, **kwargs: object) -> None:
        raise OSError("unavailable")

    monkeypatch.setattr(portfolio_fit, "evaluate_portfolio_fit", offline)
    passed, reason = _gate(bound_strategy)
    assert not passed and reason.reason_code == "verification_failure"
    assert policy.classify_rejection_reason(reason)[1] == "evidence"
    panel = status.get_strategy_gauntlet_status(bound_strategy["strategy_id"])
    assert panel["portfolio_fit"]["status"] == "error"
    assert panel["cost_coverage"]["verdict"] == "PASS"


@pytest.mark.parametrize("losing_side", ["long", "short"])
def test_losing_direction_is_archived_without_operator_review(candidate: dict, losing_side: str) -> None:
    from forven.gauntlet import engine

    _bind_execution(trade_mode="both")
    sid, wid = candidate["strategy_id"], candidate["id"]
    other = "short" if losing_side == "long" else "long"
    sides = {
        losing_side: {"trades": 23, "total_return_pct": -.04, "profit_factor": .69},
        other: {"trades": 37, "total_return_pct": .17, "profit_factor": 1.8},
    }
    with get_db() as conn:
        conn.execute("""UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.by_side',json(?))
                        WHERE result_id='new'""", (json.dumps(sides),))
        conn.execute("""UPDATE gauntlet_steps SET status='passed'
                        WHERE workflow_id=? AND step_key<>'paper_promotion_gate'""", (wid,))

    result = engine.resume_workflow(wid, max_steps=1)["last_outcome"]
    assert result["reason_code"] == "losing_side_leg"
    assert result["status"] == "failed_gate" and result["merit"] is True and result["retryable"] is False
    side = result["gauntlet_status"]["portfolio_fit"]["side_expectancy"]
    assert side["failing_sides"][0]["side"] == losing_side
    assert engine.demote_failed_gate_strategies() == 1
    assert engine.demote_failed_gate_strategies() == 0
    with get_db() as conn:
        row = conn.execute("SELECT stage,status_reason FROM strategies WHERE id=?", (sid,)).fetchone()
        assert row["stage"] == "archived" and not str(row["status_reason"]).startswith("untestable:")
        assert not conn.execute("SELECT 1 FROM approvals WHERE target_id=?", (sid,)).fetchone()


def test_failed_confirmation_read_does_not_grade_the_headline(
    bound_strategy: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def offline(*args: object) -> None:
        raise OSError("unavailable")

    monkeypatch.setattr(policy, "workflow_confirmation", offline)
    passed, reason = _gate(bound_strategy)
    assert not passed and reason.reason_code == "verification_failure"
    panel = status.get_strategy_gauntlet_status(bound_strategy["strategy_id"])
    assert panel["cost_coverage"]["status"] == "error"
    assert panel["cost_coverage"]["coverage"] is None
    assert panel["portfolio_fit"]["side_expectancy"]["status"] == "error"


def test_real_defaults_and_partial_profiles(forven_db: Path) -> None:
    keys = ("walk_forward", "param_jitter", "monte_carlo", "cost_stress", "cost_coverage",
            "portfolio_correlation", "side_expectancy")
    for block in (None, {}, {"paper_door": {"max_peer_correlation": .3}}):
        door = paper_door.resolve(policy._normalize_pipeline_config(block))
        assert all(door[key] == "enforce" for key in keys)
        assert door["mode"] == "research" and door["holdout_stage"] == "live"
    policy.save_pipeline_config({"paper_door": {"cost_coverage": "observe", "min_cost_coverage": 0}})
    saved = paper_door.resolve(policy.load_pipeline_config())
    assert saved["cost_coverage"] == "observe" and saved["min_cost_coverage"] == 0
    assert saved["walk_forward"] == "enforce"


@pytest.mark.parametrize("corrupt", [False, True, float("inf"), "-inf", "nan", "bad"])
def test_unusable_thresholds_keep_their_configured_floors(corrupt: object) -> None:
    keys = ("max_peer_correlation", "min_cost_coverage", "min_replacement_sharpe_lift", "min_trades")
    door = paper_door.normalize(dict.fromkeys(keys, corrupt))
    assert all(door[key] == paper_door.DEFAULTS[key] for key in keys)


def test_no_workflow_cannot_grade_a_losing_screen_or_charge_a_trial(
    bound_strategy: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = bound_strategy["strategy_id"]
    with get_db() as conn:
        conn.execute("DELETE FROM gauntlet_steps WHERE workflow_id=?", (bound_strategy["id"],))
        conn.execute("DELETE FROM gauntlet_workflows WHERE id=?", (bound_strategy["id"],))
        conn.execute("UPDATE strategies SET metrics=json_set(metrics, '$.total_return_pct', -0.50) WHERE id=?", (sid,))
    monkeypatch.setattr(policy, "holdout_gate_reason", lambda *a, **kw: pytest.fail("tried a held-back test"))
    config = policy.load_pipeline_config()
    config["paper_door"]["mode"] = "strict"
    passed, reason = policy._evaluate_gauntlet_gate(sid, config)
    assert not passed and policy.classify_rejection_reason(reason) == ("no_metrics_error", "evidence")
    assert reason.paper_evidence.cost["reason"] == "missing_confirmation"
    assert reason.paper_evidence.receipt["result_id"] is None


def test_peer_arriving_between_grade_and_writer_prevents_approval(
    bound_strategy: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import brain

    sid = bound_strategy["strategy_id"]

    def insert_after_read(*args: object, **kwargs: object) -> tuple[bool, str]:
        passed, reason = policy.evaluate_promotion(sid, "gauntlet", "paper", dry_run=True)
        assert passed and reason.paper_evidence.portfolio["reason"] == "empty_peer_set", reason
        with get_db() as conn:
            conn.execute("""INSERT INTO strategies(id, name, symbol, timeframe, type, stage, status, params)
                            VALUES ('later', 'later', 'BTC', '1h', 'rsi_momentum', 'paper', 'paper', '{}')""")
        return passed, reason

    monkeypatch.setattr(brain, "evaluate_promotion", insert_after_read)
    result = brain.transition_stage(sid, "paper", actor="system")
    assert result["to"] == "gauntlet" and result["reason_code"] == "stale_validation", result
    assert "comparison" in result["blocked_reason"]
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM approvals WHERE target_id=?", (sid,)).fetchone()


@pytest.mark.parametrize("edit", ["policy", "confirmation", "older_review", "threshold", "battery", "unchanged"])
def test_paper_approval_is_bound_to_its_evidence(bound_strategy: dict, edit: str) -> None:
    from fastapi import HTTPException

    from forven import brain, db
    from forven.control_plane.approvals import post_approve_approval
    from forven.control_plane.models import ApprovalDecisionBody

    sid = bound_strategy["strategy_id"]
    result = brain.transition_stage(sid, "paper", actor="system")
    assert result["reason_code"] == "operator_promotion_approval_required", result
    aid = result["approval_id"]
    receipt = db.get_approval(aid)["payload"]["evidence"]["paper_evidence"]
    assert receipt["result_id"] == "new"
    assert receipt["checks"]["cost_coverage"]["verdict"] == "PASS"
    if edit == "policy":
        config = policy.load_pipeline_config()
        config["paper_door"]["min_cost_coverage"] = 2.1  # still passes, but the decision was on a different policy
        policy.save_pipeline_config(config)
    elif edit == "confirmation":
        with get_db() as conn:
            conn.execute("""UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.avg_trade_pct',.003)
                            WHERE result_id='new'""")
    elif edit == "threshold":
        config = policy.load_pipeline_config()
        config["gauntlet"]["mc_max_dd_p95"] = .25
        policy.save_pipeline_config(config)
        assert _gate(bound_strategy)[0]
    elif edit == "battery":
        with get_db() as conn:
            conn.execute("""UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.max_dd_p95_ratio',.20)
                            WHERE result_id='monte_carlo'""")
        assert _gate(bound_strategy)[0]
    elif edit == "older_review":
        with get_db() as conn:
            conn.execute("UPDATE approvals SET payload=json_remove(payload,'$.evidence.paper_evidence') WHERE id=?", (aid,))
    body = ApprovalDecisionBody(actor="operator")
    if edit == "unchanged":
        assert post_approve_approval(aid, body)["ok"]
    else:
        with pytest.raises(HTTPException) as exc:
            post_approve_approval(aid, body)
        assert "evidence" in str(exc.value.detail).lower()
    with get_db() as conn:
        event = conn.execute("SELECT details_json FROM strategy_events WHERE strategy_id=? AND to_state='paper'", (sid,)).fetchall()
        stage = conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0]
    if edit == "unchanged":
        assert stage == "paper" and len(event) == 1
        assert json.loads(event[0][0])["paper_evidence"] == receipt
        panel = status.get_strategy_gauntlet_status(sid)
        assert panel["cost_coverage"]["verdict"] == "PASS", panel["cost_coverage"]
        assert panel["paper_evidence"]["result_revision"] == receipt["result_revision"]
    else:
        assert stage == "gauntlet" and not event


def test_panel_does_not_retry_a_failed_config_read_against_different_settings(
    bound_strategy: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = policy.load_pipeline_config
    reads = 0

    def interrupted() -> dict:
        nonlocal reads
        reads += 1
        if reads == 1:
            raise OSError("temporarily unavailable")
        return real()

    monkeypatch.setattr(policy, "load_pipeline_config", interrupted)
    page = status.get_strategy_gauntlet_status(bound_strategy["strategy_id"])
    assert not page["ready_for_paper"] and page["promotion_reason_code"] == "verification_failure"
    assert page["paper_evidence"]["policy_revision"] is None
    for check in (page["cost_coverage"], page["portfolio_fit"], page["portfolio_fit"]["side_expectancy"]):
        assert check["status"] == "error" and check["blocking"] and check["verdict"] is None
    assert status.get_strategy_gauntlet_status(bound_strategy["strategy_id"])["ready_for_paper"]


def test_superseded_result_cannot_issue_a_cost_strike(bound_strategy: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_average(0.0)
    _fit(monkeypatch, result_revision="newer")
    passed, reason = _gate(bound_strategy)
    assert not passed and policy.classify_rejection_reason(reason) == ("stale_validation", "evidence")
    assert reason.paper_evidence.cost["verdict"] is None


def test_logged_measurement_is_what_was_graded(bound_strategy: dict) -> None:
    sid = bound_strategy["strategy_id"]
    _set_average(0.0)
    passed, reason = _gate(bound_strategy)
    assert not passed and reason.reason_code == "thin_edge_reject"
    with get_db() as conn:
        conn.execute("""UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.sharpe',2.3,
                        '$.avg_trade_pct',.003) WHERE result_id='new'""")
    policy._log_gate_rejection_record(sid, "gauntlet", reason, policy.load_pipeline_config())
    with get_db() as conn:
        recorded = json.loads(conn.execute(
            "SELECT metrics_snapshot FROM gate_rejections WHERE strategy_id=?", (sid,)
        ).fetchone()[0])
    assert recorded["sharpe"] == 1.2
    receipt = recorded["paper_evidence"]
    assert recorded["result_revision"] == receipt["result_revision"]
    assert receipt["checks"]["cost_coverage"]["coverage"] == 1
    assert receipt["checks"]["cost_coverage"]["verdict"] == "FAIL"


@pytest.mark.parametrize("mode", ["observe", "enforce"])
def test_dry_run_reaches_the_confidence_reader_without_refreshing_a_stamp(
    bound_strategy: dict, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from forven.gauntlet import deflated_sharpe

    sid = bound_strategy["strategy_id"]
    cfg = policy.load_pipeline_config()
    assert cfg["robustness_thresholds"]["deflated_sharpe_gate_enabled"] is False
    cfg["paper_door"]["deflated_sharpe"] = mode
    cfg["robustness_thresholds"]["deflated_sharpe_gate_enabled"] = True
    policy.save_pipeline_config(cfg)
    calls = []

    def read(sid: str, *, with_reason: bool, dry_run: bool = False) -> dict:
        calls.append((sid, with_reason, dry_run))
        return {"dsr": .98}

    monkeypatch.setattr(deflated_sharpe, "compute_strategy_dsr", read)
    monkeypatch.setattr(policy, "holdout_gate_reason", lambda *a, **kw: pytest.fail("unexpected holdout"))
    passed, reason = policy.evaluate_promotion(sid, "gauntlet", "paper", dry_run=True)
    assert passed, reason
    assert calls == [(sid, True, True)]


@pytest.mark.parametrize("field,value", [("data_fingerprint", "deadbeef"), ("fee_bps", 99)])
def test_unverifiable_loss_is_not_a_merit_rejection(bound_strategy: dict, field: str, value: object) -> None:
    with get_db() as conn:
        conn.execute("""UPDATE backtest_results SET config_json=json_set(config_json,?,?),
                        metrics_json=json_set(metrics_json,'$.total_return_pct',-.90) WHERE result_id='new'""",
                     (f"$.{field}", value))
    passed, reason = _gate(bound_strategy)
    assert not passed and policy.classify_rejection_reason(reason) == ("paper_evidence_invalid", "evidence")
    assert reason.graded_metrics == {}
    panel = status.get_strategy_gauntlet_status(bound_strategy["strategy_id"])
    assert panel["cost_coverage"]["reason"] == "invalid_confirmation"
    assert panel["promotion_reason_code"] == "paper_evidence_invalid"


@pytest.mark.parametrize("edit", ["lake", "advisory_lake", "monte_carlo", "param_jitter", "threshold"])
def test_postgrade_change_cannot_advance_a_reviewed_strategy(
    fake_lake: Path, bound_strategy: dict, monkeypatch: pytest.MonkeyPatch, edit: str,
) -> None:
    import pandas as pd
    from fastapi import HTTPException

    from forven import brain
    from forven.control_plane.approvals import post_approve_approval
    from forven.control_plane.models import ApprovalDecisionBody

    def forbid_trial(*args: object, **kwargs: object) -> None:
        pytest.fail("Verifying paper evidence must not use a protected trial")

    monkeypatch.setattr(policy, "holdout_gate_reason", forbid_trial)
    sid = bound_strategy["strategy_id"]
    if edit == "advisory_lake":
        config = policy.load_pipeline_config()
        config["paper_door"]["portfolio_correlation"] = "observe"
        policy.save_pipeline_config(config)
    result = brain.transition_stage(sid, "paper", actor="system")
    assert result["reason_code"] == "operator_promotion_approval_required", result
    grade = brain.evaluate_promotion
    changed = []

    def change_after_grade(*args: object, **kwargs: object) -> tuple[bool, str]:
        decision = grade(*args, **kwargs)
        assert decision[0], decision[1]
        if edit.endswith("lake"):
            folder = fake_lake / "ETH-USDT"
            folder.mkdir()
            ts = pd.date_range("2025-01-01", periods=1600, freq="1h", tz="UTC")
            pd.DataFrame({"timestamp": ts, "funding_rate": .0001}).to_parquet(folder / "history.parquet")
        elif edit == "threshold":
            config = policy.load_pipeline_config()
            config["gauntlet"]["mc_max_dd_p95"] = .08
            policy.save_pipeline_config(config)
        else:
            path, value = ("$.pass_rate", .02) if edit == "param_jitter" else ("$.max_dd_p95_ratio", .99)
            with get_db() as conn:
                conn.execute("""UPDATE backtest_results SET metrics_json=json_set(metrics_json,?,?,'$.verdict','FAIL')
                                WHERE result_id=?""", (path, value, edit))
        changed.append(edit)
        return decision

    monkeypatch.setattr(brain, "evaluate_promotion", change_after_grade)
    with pytest.raises(HTTPException) as exc:
        post_approve_approval(result["approval_id"], ApprovalDecisionBody(actor="operator"))
    assert changed == [edit] and "evidence" in str(exc.value.detail).lower()
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "gauntlet"
        assert not conn.execute("SELECT 1 FROM strategy_events WHERE strategy_id=? AND to_state='paper'", (sid,)).fetchone()


def test_status_uses_one_policy_snapshot_and_releases_it_after_the_read(
    bound_strategy: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.robustness import engine

    sid = bound_strategy["strategy_id"]
    _set_average(0.0)
    updated = policy.load_pipeline_config()
    updated["paper_door"]["cost_coverage"] = "observe"

    def save_while_scoring(strategy_id: str) -> None:
        assert strategy_id == sid
        policy.save_pipeline_config(updated)

    monkeypatch.setattr(engine, "compute_composite_robustness_score", save_while_scoring)
    first = status.get_strategy_gauntlet_status(sid)
    assert not first["ready_for_paper"] and first["cost_coverage"]["enforced"]
    assert first["promotion_reason_code"] == "thin_edge_reject"
    second = status.get_strategy_gauntlet_status(sid)
    assert second["ready_for_paper"] and not second["cost_coverage"]["enforced"]
    assert first["paper_evidence"]["policy_revision"] != second["paper_evidence"]["policy_revision"]
