"""A repaired paper replay may be queued once by an operator on the same stay."""

from __future__ import annotations

import json
import secrets
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from forven import db, paper_replay, policy
from forven import paper_revalidation as queue
from forven.api_domains.paper import retry_paper_revalidation
from forven.source_reconciliation import divergence_key
from forven.strategies import registry
from tests.test_paper_revalidation import _claim, _position, _seed


@pytest.fixture
def held(forven_db: object) -> str:
    registry.discover(include_custom=False)
    with db.get_db() as conn:
        claim, inputs = _claim(conn)
        queue.finish(conn, claim, inputs, {"reason_code": "missing_data"}, divergence_key, policy.valid_paper_replay_tests)
        [item] = queue.overview(conn)["items"]
        assert item == queue.state_by_strategy(conn, "S01")["S01"]
        assert item["retry_token"]
        return item["retry_token"]


def test_retry_requires_both_keys_and_only_queues_the_selected_strategy(
    held: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.routers.paper import router

    app = FastAPI()
    app.include_router(router)
    keys = {"FORVEN_API_KEY": secrets.token_urlsafe(), "FORVEN_OPERATOR_KEY": secrets.token_urlsafe()}
    for key, value in keys.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(queue, "_run_isolated", lambda *a: pytest.fail("an API retry cannot run a replay inline"))
    with db.get_db() as conn:
        _seed(conn, "S02")
        conn.commit()
        assert queue.discover(conn) == 1
        conn.execute("UPDATE paper_engine_revalidation SET status='held',reason_code='missing_data' WHERE strategy_id='S02'")
        conn.commit()
        assert queue.discover(conn) == 0
        tables = ("strategies", "strategy_events", "backtest_results", "trades", "strategy_probation", "kv")
        before = {table: list(conn.execute(f"SELECT * FROM {table}")) for table in tables}
    with TestClient(app) as client:
        path = "/api/paper/revalidation/S01/retry"
        body = {"retry_token": held}
        assert client.post(path, json=body).status_code == 401
        client.headers.update({"x-api-key": keys["FORVEN_API_KEY"]})
        assert client.post(path, json=body).status_code == 401
        client.headers.update({"x-operator-key": keys["FORVEN_OPERATOR_KEY"]})
        for invalid in ({}, {"retry_token": "short"}, {**body, "force": True}):
            assert client.post(path, json=invalid).status_code == 422
        assert client.post(path.replace("S01", "absent"), json=body).status_code == 404
        assert client.post(path.replace("S01", "S02"), json=body).status_code == 409
        assert client.post(path, json=body).json() == {"ok": True, "status": "queued"}
        assert client.post(path, json=body).status_code == 409
        page = client.get("/api/paper/revalidation").json()
        assert page["counts"]["queued"] == page["counts"]["held"] == 1
        assert page["items"][0]["strategy_id"] == "S01" and page["items"][0]["retry_token"] is None
    with db.get_db() as conn:
        assert before == {table: list(conn.execute(f"SELECT * FROM {table}")) for table in tables}
        claim = queue.claim_next(conn)
        assert claim and claim["strategy_id"] == "S01" and claim["attempts"] == 2
        queue.finish(conn, claim, {}, {"reason_code": "missing_data"}, divergence_key, policy.valid_paper_replay_tests)
        assert queue.state_by_strategy(conn)["S01"]["retry_token"] != held
    with pytest.raises(HTTPException) as stale:
        retry_paper_revalidation("S01", held)
    assert stale.value.status_code == 409


@pytest.mark.parametrize("code", ["missing_history", "runtime"])
def test_repaired_history_and_exhausted_worker_can_retry_once(held: str, code: str) -> None:
    with db.get_db() as conn:
        conn.execute("UPDATE paper_engine_revalidation SET reason_code=?, attempts=3", (code,))
        token = queue.state_by_strategy(conn)["S01"]["retry_token"]
        if code == "missing_history":
            conn.execute("UPDATE backtest_results SET deleted_at='yesterday'")
    if code == "missing_history":
        with pytest.raises(HTTPException) as missing:
            retry_paper_revalidation("S01", token)
        assert missing.value.status_code == 409
        with db.get_db() as conn:
            conn.execute("UPDATE backtest_results SET deleted_at=NULL")
    assert retry_paper_revalidation("S01", token)["status"] == "queued"
    with db.get_db() as conn:
        claim = queue.claim_next(conn)
        assert claim and claim["attempts"] == 4
        queue.finish(conn, claim, {}, {"reason_code": "runtime"}, divergence_key, policy.valid_paper_replay_tests)
        assert queue.state_by_strategy(conn)["S01"]["status"] == "held"


def test_nonrepairable_and_unknown_holds_never_offer_a_retry(held: str) -> None:
    with db.get_db() as conn:
        for code in (set(queue._CODES) | {"unknown"}) - {"missing_data", "missing_history", "runtime"}:
            conn.execute("UPDATE paper_engine_revalidation SET reason_code=?", (code,))
            assert queue.state_by_strategy(conn)["S01"]["retry_token"] is None, code
        conn.execute("UPDATE paper_engine_revalidation SET reason_code='runtime'")
        conn.execute("UPDATE strategy_events SET from_state='live_graduated'")
        assert queue.state_by_strategy(conn)["S01"]["retry_token"] is None
    with pytest.raises(HTTPException) as refused:
        retry_paper_revalidation("S01", held)
    assert refused.value.status_code == 409


@pytest.mark.parametrize("change", [
    "approved", "approval", "probation", "reservation", "position", "workflow", "stay", "admission",
    "settings", "params", "owner", "live", "attempt", "cleared",
])
def test_retry_rechecks_ownership_under_the_writer(
    held: str, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    original = queue.contract_error
    edits = []

    def race(strategy: dict, contract: dict) -> str | None:
        error = original(strategy, contract)
        assert not error
        with db.get_db() as conn:
            if change in {"approved", "approval"}:
                conn.execute("""INSERT INTO approvals(approval_type,target_id,status,created_at,updated_at)
                                VALUES ('strategy_promotion_approval','S01',?,datetime('now'),datetime('now'))""",
                             ("approved" if change == "approved" else "pending_approval",))
            elif change == "position":
                _position(conn, "S01", "paper")
            else:
                conn.execute({
                    "probation": "INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES ('S01','paused',5)",
                    "reservation": """INSERT INTO portfolio_positions(trade_id,strategy,asset,direction,risk_pct)
                                      VALUES ('reservation','S01','ETH','long',1)""",
                    "workflow": """INSERT INTO gauntlet_workflows(id,strategy_id,definition_version,status,created_at,updated_at)
                                   VALUES ('late','S01',1,'running',datetime('now'),datetime('now'))""",
                    "stay": "UPDATE strategies SET stage_changed_at=datetime('now')",
                    "admission": "INSERT INTO strategy_events(strategy_id,from_state,to_state) VALUES ('S01','gauntlet','paper')",
                    "settings": """INSERT OR REPLACE INTO kv(key,value)
                                   VALUES ('forven:pipeline_thresholds','{"gauntlet":{"min_trades":88}}')""",
                    "params": """UPDATE strategies SET params='{"length":88}'""",
                    "owner": "UPDATE strategies SET owner='system'",
                    "live": "UPDATE strategies SET stage='live_graduated',status='live_graduated'",
                    "attempt": "UPDATE paper_engine_revalidation SET attempts=attempts+1",
                    "cleared": "UPDATE paper_engine_revalidation SET status='passed',reason_code='passed'",
                }[change])
        edits.append(change)
        return error

    monkeypatch.setattr(queue, "contract_error", race)
    with pytest.raises(HTTPException) as refused:
        retry_paper_revalidation("S01", held)
    assert edits == [change] and refused.value.status_code in {404, 409}
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM paper_engine_revalidation WHERE status='queued'").fetchone()


def test_current_token_cannot_retry_an_edited_strategy(held: str) -> None:
    with db.get_db() as conn:
        conn.execute("""UPDATE strategies SET params='{"rsi_period":40}'""")
        token = queue.state_by_strategy(conn)["S01"]["retry_token"]
        assert token != held
    with pytest.raises(HTTPException) as refused:
        retry_paper_revalidation("S01", token)
    assert refused.value.status_code == 409


def test_only_an_enforced_incomplete_funding_measurement_is_a_repairable_data_gap(held: str) -> None:
    metrics = {"baseline_hurdle": {"measurement_error": "incomplete funding for scored trend baseline holds"}}
    gate = {"wfa_baseline_hurdle_paper": "enforce"}
    reason = policy._baseline_hurdle_rejection(metrics, gate, stage="paper")
    tests = {"walk_forward": {"result_id": "walk"}}
    with db.get_db() as conn:
        conn.execute("""INSERT INTO backtest_results(result_id,strategy_id,result_type,metrics_json)
                        VALUES ('walk','S01','walk_forward',?)""", (json.dumps(metrics),))

    def blocked(sid: str = "S01", failure: Any = reason, mode: dict = gate) -> bool:
        return paper_replay._blocked_by_baseline_funding(sid, failure, tests, {"gauntlet": mode})

    assert blocked()
    assert not blocked("S02")
    assert not blocked(mode={"wfa_baseline_hurdle_paper": "observe"})
    assert not blocked(failure=policy.GateRejection("Unrelated", "missing_evidence", validation_steps=("walk_forward",)))
    assert not blocked(failure=policy.GateRejection(str(reason), "baseline_hurdle_reject"))
    with db.get_db() as conn:
        conn.execute("""UPDATE backtest_results SET metrics_json='{"baseline_hurdle":{"measurement_error":"missing prices"}}'
                        WHERE result_id='walk'""")
    assert not blocked()


@pytest.mark.parametrize("kind,expected", [
    ("walk_forward", "fold_coverage"), ("monte_carlo", "sample_insufficient"),
    ("regime_split", "regime_coverage"), ("cost_stress", "sample_insufficient"),
])
def test_small_samples_do_not_offer_data_repair(kind: str, expected: str) -> None:
    blocked = {"status": "blocked_data", "reason_code": "insufficient_evidence", "verdict": "FAIL"}
    assert paper_replay._test_hold(kind, blocked) == expected
    assert expected in queue._CODES and expected not in queue._REPAIRABLE
    assert paper_replay._test_hold(kind, {"status": "blocked_data"}) == "missing_data"
    assert paper_replay._test_hold(kind, {"status": "blocked_operator"}) == "operator_review"
    assert paper_replay._test_hold(kind, {"status": "blocked_runtime"}) == "runtime"
    assert paper_replay._test_hold(kind, {"status": "failed_gate", "retryable": True}) == "robustness"


@pytest.mark.parametrize("code,metric,expected", [
    ("sharpe_reject", "deflated_sharpe", "insufficient_confidence"),
    ("sharpe_reject", "oos_sharpe", "sharpe_reject"),
    ("return_reject", "return_pct", "return_reject"),
    ("drawdown_reject", "max_drawdown_pct", "drawdown_reject"),
    ("robustness_reject", "stressed_sharpe", "cost_stress"),
    ("dsr_unavailable", "deflated_sharpe", "unverified_test"),
    ("wfa_window_insufficient", "folds", "fold_coverage"),
    ("missing_evidence", "walk_forward", "unverified_test"),
    ("zero_trade", "trades", "sample_insufficient"),
    ("insufficient_trades", "mc_trades", "sample_insufficient"),
])
def test_evidence_holds_and_measured_failures_use_structured_reasons(code: str, metric: str, expected: str) -> None:
    reason = policy.GateRejection("Reworded DSR display text", reason_code=code)
    assert paper_replay._gate_hold(reason, [{"metric": metric, "passed": False}]) == expected
    assert expected in queue._CODES and expected not in queue._REPAIRABLE
    if expected == "cost_stress":
        assert paper_replay._gate_hold(reason, [{"metric": metric, "passed": False, "advisory": True}]) == "robustness"


def test_rejected_source_needs_review_while_a_crashed_worker_can_retry() -> None:
    from forven.gauntlet.tasks import _classify_exception

    issue = "Indicator execution failed: RegistryTypeError: strategy class origin mismatch"
    blocked = _classify_exception(RuntimeError(issue))
    assert paper_replay._test_hold("confirmation", blocked) == "implementation"
    assert paper_replay._test_hold("walk_forward", blocked) == "implementation"
    assert "implementation" not in queue._REPAIRABLE
    retryable = _classify_exception(RuntimeError(issue + " during interpreter shutdown"))
    assert paper_replay._test_hold("confirmation", retryable) == "runtime"
