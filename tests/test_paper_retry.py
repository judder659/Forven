"""A repaired paper replay may be queued once by an operator on the same stay."""

from __future__ import annotations

import json
from pathlib import Path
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


def test_cutoff_hold_needs_a_saved_repair_and_a_fresh_paper_only_retry(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import research_holdout
    from forven.robustness import engine
    from tests.test_paper_revalidation import _reply

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Repairing a cutoff cannot spend a protected test or run a replay inline")

    monkeypatch.setattr(engine, "run_holdout_submit", forbidden)
    monkeypatch.setattr(research_holdout, "unsealed", forbidden)
    monkeypatch.setattr(queue, "_run_isolated", forbidden)
    registry.discover(include_custom=False)
    with db.get_db() as conn:
        claim, inputs = _claim(conn)

    def save(block: dict | None) -> None:
        db.kv_set("forven:settings", {"research_settings": {"research_holdout": block}} if block is not None else {})

    def current(expected_cutoff: str | None = None) -> str | None:
        with db.get_db() as conn:
            [item] = queue.overview(conn)["items"]
            assert item == queue.state_by_strategy(conn, "S01")["S01"]
            assert (item["status"], item["reason_code"]) == ("held", "holdout_configuration")
            if expected_cutoff:
                assert f"{expected_cutoff} UTC" in item["action"]
            return item["retry_token"]

    manual = {"enabled": True, "roll": "manual", "cutoff": "2026-01-01"}
    broken = {**manual, "cutoff": "invalid"}
    save(broken)
    with db.get_db() as conn:
        assert queue.finish(
            conn, claim, inputs, _reply(inputs), divergence_key, policy.valid_paper_replay_tests,
        ) == "holdout_configuration"
    assert current() is None
    save(manual)
    reviewed = current("2026-01-01")
    assert reviewed
    for unavailable in (None, {}, {**manual, "enabled": False}, broken):
        save(unavailable)
        assert current() is None
        with pytest.raises(HTTPException) as refused:
            retry_paper_revalidation("S01", reviewed)
        assert refused.value.status_code == 409

    save({**manual, "cutoff": "2026-02-01"})
    fresh = current("2026-02-01")
    assert fresh and fresh != reviewed
    with pytest.raises(HTTPException) as stale:
        retry_paper_revalidation("S01", reviewed)
    assert stale.value.status_code == 409
    assert retry_paper_revalidation("S01", fresh)["status"] == "queued"
    with pytest.raises(HTTPException) as duplicate:
        retry_paper_revalidation("S01", fresh)
    assert duplicate.value.status_code == 409
    with db.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM strategy_events").fetchone()[0] == 1
        assert not conn.execute("SELECT 1 FROM backtest_results WHERE result_type='holdout'").fetchone()
        assert queue.state_by_strategy(conn)["S01"]["attempts"] == claim["attempts"]


def test_quarterly_roll_requires_new_confirmation_of_a_repaired_cutoff(
    held: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import research_holdout
    from tests.test_paper_revalidation import _reply

    with db.get_db() as conn:
        conn.execute("UPDATE paper_engine_revalidation SET reason_code='holdout_configuration'")
    db.kv_set("forven:settings", {"research_settings": {"research_holdout": {
        "enabled": True, "roll": "quarterly", "lag_quarters": 1,
    }}})
    cutoff = research_holdout.current_cutoff
    today = "2026-06-30"
    monkeypatch.setattr(research_holdout, "current_cutoff", lambda block, now: cutoff(block, today))
    with db.get_db() as conn:
        previous = queue.state_by_strategy(conn)["S01"]
    assert previous["retry_token"] and "2026-01-01 UTC" in previous["action"]
    today = "2026-07-01"
    with pytest.raises(HTTPException) as stale:
        retry_paper_revalidation("S01", previous["retry_token"])
    assert stale.value.status_code == 409
    with db.get_db() as conn:
        current = queue.state_by_strategy(conn)["S01"]
    assert current["status"] == "held" and "2026-04-01 UTC" in current["action"]
    assert current["retry_token"] and current["retry_token"] != previous["retry_token"]
    assert retry_paper_revalidation("S01", current["retry_token"])["status"] == "queued"
    with db.get_db() as conn:
        claim = queue.claim_next(conn)
        assert claim
        inputs, blocked = queue._inputs(conn, claim, divergence_key)
        assert not blocked
        projected = inputs["policy"]["forven:settings"]["research_settings"]["research_holdout"]
        assert (projected["roll"], projected["cutoff"]) == ("manual", "2026-04-01")
        today = "2026-10-01"
        assert queue.finish(
            conn, claim, inputs, _reply(inputs), divergence_key, policy.valid_paper_replay_tests,
        ) == "holdout_configuration"
        assert conn.execute("SELECT COUNT(*) FROM strategy_events").fetchone()[0] == 1
    assert db.kv_get("forven:settings")["research_settings"]["research_holdout"]["roll"] == "quarterly"


@pytest.mark.parametrize("discover_first", [True, False])
def test_legacy_queue_keeps_other_holds_and_attempts_through_review_upgrade(
    held: str, discover_first: bool,
) -> None:
    with db.get_db() as conn:
        _seed(conn, "S02")
        conn.commit()
        assert queue.discover(conn) == 1
        conn.execute("ALTER TABLE paper_engine_revalidation DROP COLUMN reviewed_holdout")
        conn.execute("""UPDATE paper_engine_revalidation SET status='held', reason_code='holdout_review',
                        attempts=4 WHERE strategy_id='S02'""")
        conn.commit()
        if discover_first:
            assert queue.discover(conn) == 0
        states = queue.state_by_strategy(conn)
        assert states["S01"]["retry_token"] and not states["S02"]["retry_token"]
        columns = {r[1] for r in conn.execute("PRAGMA table_info(paper_engine_revalidation)")}
        assert ("reviewed_holdout" in columns) is discover_first
    assert retry_paper_revalidation("S01", states["S01"]["retry_token"])["status"] == "queued"
    with db.get_db() as conn:
        assert queue.discover(conn) == 0
        assert queue.state_by_strategy(conn)["S02"] == states["S02"]
        claim = queue.claim_next(conn)
        assert claim and claim["attempts"] == 2 and claim["reviewed_holdout"] is None


@pytest.mark.parametrize("moment", ["queued", "preparing", "publishing", "retry"])
@pytest.mark.parametrize("change", ["disabled", "absent", "cutoff", "budget"])
def test_paper_worker_preserves_cutoff_consent_until_publication(
    held: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str, change: str,
) -> None:
    from tests.test_paper_revalidation import _reply

    policy_key = "forven:settings"
    original = {"enabled": True, "roll": "manual", "cutoff": "2026-01-01", "max_family_shots": 5}
    changed = {
        "disabled": {**original, "enabled": False},
        "absent": {},
        "cutoff": {**original, "cutoff": "2026-02-01"},
        "budget": {**original, "max_family_shots": 6},
    }[change]

    def save(block: dict) -> None:
        db.kv_set(policy_key, {"research_settings": {"research_holdout": block}} if block else {})

    save(original)
    with db.get_db() as conn:
        conn.execute("UPDATE paper_engine_revalidation SET reason_code='holdout_configuration'")
        token = queue.state_by_strategy(conn)["S01"]["retry_token"]
    assert retry_paper_revalidation("S01", token)["status"] == "queued"
    # A new process can rediscover the queue and recover an interrupted claim.
    with db.get_db() as conn:
        assert queue.discover(conn) == 0
        if moment == "retry":
            claim = queue.claim_next(conn)
            assert claim
            queue.finish(conn, claim, {}, {"reason_code": "runtime"}, divergence_key, policy.valid_paper_replay_tests)
            conn.execute("UPDATE paper_engine_revalidation SET next_attempt_at='2000-01-01'")
    if moment in {"queued", "retry"}:
        save(changed)

    def prepare() -> None:
        if moment == "preparing":
            save(changed)

    attempts = []

    def reply(inputs: dict, source: str, data_dir: Path, retain_to: Path | None = None) -> dict:
        assert retain_to is None
        attempts.append(inputs["strategy_id"])
        if moment == "publishing":
            save(changed)
        return _reply(inputs)

    monkeypatch.setattr(queue, "_run_isolated", reply)
    assert queue._process_one(db.get_db, tmp_path, divergence_key, policy.valid_paper_replay_tests, prepare, "next")
    assert attempts == (["S01"] if moment == "publishing" else [])
    with db.get_db() as conn:
        item = queue.state_by_strategy(conn)["S01"]
        assert (item["status"], item["reason_code"]) == ("held", "holdout_configuration")
        assert (item["retry_token"] is not None) == (change in {"cutoff", "budget"})
        assert conn.execute("SELECT COUNT(*) FROM strategy_events").fetchone()[0] == 1
        assert not conn.execute("SELECT 1 FROM backtest_results WHERE result_type='holdout'").fetchone()
    if item["retry_token"]:
        assert item["retry_token"] != token
        assert retry_paper_revalidation("S01", item["retry_token"])["status"] == "queued"
        with db.get_db() as conn:
            next_claim = queue.claim_next(conn)
            assert next_claim
            inputs, code = queue._inputs(conn, next_claim, divergence_key)
            assert not code
            assert queue.finish(
                conn, next_claim, inputs, _reply(inputs), divergence_key, policy.valid_paper_replay_tests,
            ) == "passed"
            assert conn.execute("SELECT COUNT(*) FROM strategy_events").fetchone()[0] == 2
            event = conn.execute("SELECT details_json FROM strategy_events ORDER BY id DESC LIMIT 1").fetchone()
            receipt = json.loads(event[0])
            assert receipt["reviewed_holdout"] == next_claim["reviewed_holdout"]
            assert receipt["reviewed_cutoff"] == changed["cutoff"]
            assert receipt["execution_validation"]["scope"] == "paper_only"


@pytest.mark.parametrize("change", [
    "approved", "approval", "probation", "reservation", "position", "workflow", "stay", "admission",
    "settings", "cutoff", "params", "owner", "live", "attempt", "cleared",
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
                    "cutoff": """INSERT OR REPLACE INTO kv(key,value) VALUES ('forven:settings',
                                 '{"research_settings":{"research_holdout":{"roll":"manual","cutoff":""}}}')""",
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


def test_demotion_needs_matching_pre_live_gauntlet_before_paper_recheck(held: str) -> None:
    with db.get_db() as conn:
        old = conn.execute("SELECT id,details_json FROM strategy_events WHERE strategy_id='S01'").fetchone()
        conn.execute("INSERT INTO strategy_events(strategy_id,from_state,to_state,actor) VALUES ('S01','paper','live_graduated','api')")
        returned = conn.execute(
            """INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,details_json)
               VALUES ('S01','live_graduated','paper','probation',?)""", (old["details_json"],)
        ).lastrowid
        conn.commit()
        assert queue.discover(conn) == 1
        assert queue.state_by_strategy(conn)["S01"]["retry_token"] is None
        conn.execute("INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES ('S01','demoted',25)")
        token = queue.state_by_strategy(conn)["S01"]["retry_token"]
        assert token and token != held
        conn.execute("UPDATE strategy_events SET details_json='{}' WHERE id=?", (old["id"],))
        assert not queue.state_by_strategy(conn)["S01"]["retry_token"]
        conn.execute("UPDATE strategy_events SET details_json=? WHERE id=?", (old["details_json"], old["id"]))
    assert retry_paper_revalidation("S01", token)["status"] == "queued"
    with db.get_db() as conn:
        claim = queue.claim_next(conn)
        assert claim and claim["admission_id"] == returned
        assert queue._inputs(conn, claim, divergence_key)[1] is None
        conn.execute("UPDATE strategy_events SET details_json='{}' WHERE id=?", (old["id"],))
        assert queue._inputs(conn, claim, divergence_key)[1] == "prior_live"
        assert conn.execute("SELECT stage FROM strategies WHERE id='S01'").fetchone()[0] == "paper"
        assert conn.execute("SELECT state FROM strategy_probation WHERE strategy_id='S01'").fetchone()[0] == "demoted"


@pytest.mark.parametrize("change", [
    None, "base_schema", "status='running'", "status='paused_manual'", "dismissed_at=NULL", "completed_at=NULL",
    "claim_token='active'", "retry_at='future'", "claim_expires_at='unknown'", "type='research'",
    "dismissed_by='agent'", "dismissed_at='2100-01-01'", "completed_at='bad'",
])
def test_dismissed_backtests_from_before_admission_do_not_own_a_recheck(held: str, change: str | None) -> None:
    with db.get_db() as conn:
        fields = {entry[1] for entry in conn.execute("PRAGMA table_info(agent_tasks)")}
        if change != "base_schema":
            for field in ("claim_token", "claim_expires_at"):
                if field not in fields:
                    conn.execute(f"ALTER TABLE agent_tasks ADD COLUMN {field} TEXT")
        conn.execute("""INSERT INTO agent_tasks(strategy_id,type,status,created_at,completed_at,dismissed_at,dismissed_by)
                     VALUES ('S01','backtest','blocked','2000-01-01','2000-01-02','2000-01-03','operator')""")
        if change and change != "base_schema":
            conn.execute(f"UPDATE agent_tasks SET {change} WHERE strategy_id='S01'")
    if change:
        with pytest.raises(HTTPException) as error:
            retry_paper_revalidation("S01", held)
        assert error.value.status_code == 409
    else:
        assert retry_paper_revalidation("S01", held)["status"] == "queued"


def test_dismissed_work_uses_the_latest_verified_paper_event_on_restore(held: str) -> None:
    with db.get_db() as conn:
        for field in ("claim_token", "claim_expires_at"):
            if field not in {x[1] for x in conn.execute("PRAGMA table_info(agent_tasks)")}:
                conn.execute(f"ALTER TABLE agent_tasks ADD COLUMN {field} TEXT")
        conn.execute("UPDATE strategies SET stage_changed_at='2020-01-01T00:00:00Z' WHERE id='S01'")
        conn.execute("UPDATE paper_engine_revalidation SET stage_changed_at='2020-01-01T00:00:00Z' WHERE strategy_id='S01'")
        conn.execute("UPDATE strategy_events SET created_at='2020-01-04T00:00:00Z' WHERE strategy_id='S01'")
        conn.execute("""INSERT INTO agent_tasks(strategy_id,type,status,created_at,completed_at,dismissed_at,dismissed_by)
                     VALUES ('S01','backtest','blocked','2020-01-01','2020-01-02','2020-01-03','operator')""")
        token = queue.state_by_strategy(conn)["S01"]["retry_token"]
        assert token and token != held
    assert retry_paper_revalidation("S01", token)["status"] == "queued"
