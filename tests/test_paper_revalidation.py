"""Paper-only recovery after an engine update. No venue or live operation."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

import pytest

from forven import paper_revalidation as queue
from forven.db import get_db
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.policy import valid_paper_replay_tests
from forven.source_reconciliation import divergence_key
from forven.strategies import registry
from forven.strategies.execution_contract import accepted_execution, execution_binding
from tests.test_promotion_execution_contract import _contract


@pytest.fixture(autouse=True)
def setup(forven_db: Path) -> None:
    registry.discover(include_custom=False)


def _seed(
    conn: sqlite3.Connection, sid: str, *, stage: str = "paper", prior: str = "gauntlet",
    engine: int = BACKTEST_ENGINE_VERSION - 1, original: bool = True,
) -> None:
    contract = {**_contract(), "engine_version": engine}
    result_id = "confirmed-" + sid
    conn.execute(
        """INSERT INTO strategies(id,name,type,runtime_type,symbol,timeframe,params,stage,status,stage_changed_at)
           VALUES (?,?,'rsi_momentum','rsi_momentum','ETH/USDT','1h','{}',?,?,'2026-01-10')""",
        (sid, sid, stage, stage),
    )
    conn.execute(
        """INSERT INTO strategy_events(strategy_id,from_state,to_state,details_json)
           VALUES (?,?,'paper',?)""",
        (sid, prior, json.dumps({"execution_validation": {
            "verified": prior == "gauntlet", "contract": contract, "result_id": result_id,
        }})),
    )
    if original:
        conn.execute(
            """INSERT INTO backtest_results(result_id,strategy_id,symbol,timeframe,start_date,end_date,config_json,metrics_json)
               VALUES (?,?,'ETH/USDT','1h','2025-01-01','2026-01-01',?,'{"total_trades":80}')""",
            (result_id, sid, json.dumps({"engine_version": engine, "execution_contract": contract})),
        )


def _position(c: sqlite3.Connection, sid: str, execution: str) -> None:
    c.execute(
        """INSERT INTO trades(id,strategy,strategy_id,asset,direction,status,execution_type)
           VALUES (?,?,?,'ETH','LONG','OPEN',?)""", ("trade-" + sid, sid, sid, execution),
    )


def _claim(c: sqlite3.Connection) -> tuple[dict, dict]:
    _seed(c, "S01")
    c.commit()
    assert queue.discover(c) == 1
    claim = queue.claim_next(c)
    assert claim is not None
    inputs, code = queue._inputs(c, claim, divergence_key)
    assert code is None
    return claim, inputs


def _reply(inputs: dict) -> dict:
    """Test the writer boundary independently of the actual numerical replay."""
    tests = {kind: {"engine_version": BACKTEST_ENGINE_VERSION, "measured": True,
                    "result_id": f"private-{kind}", "verdict": "PASS"} for kind in queue._TESTS}
    tests["walk_forward"].update(raw_verdict="PASS", folds=5, pass_rate=.8, rescued_by_fold_pass_rate=False)
    return {
        "reason_code": "passed", "admitted": True, "result_id": "private-confirmation",
        "fingerprint": queue._fingerprint(inputs),
        "contract": {**inputs["contract"], "engine_version": BACKTEST_ENGINE_VERSION},
        "required": ["walk_forward", "param_jitter", "monte_carlo", "cost_stress"],
        "tests": tests,
    }


def test_empty_dashboard_does_not_initialize_a_queue() -> None:
    from forven.api_domains.paper import get_paper_revalidation_queue

    assert get_paper_revalidation_queue(10, 0)["total"] == 0
    with get_db() as c:
        assert queue.state_by_strategy(c) == {}
        assert not queue._exists(c)


def test_upgrade_scale_discovery_is_fair_idempotent_and_never_claims_live() -> None:
    with get_db() as c:
        for n in range(921):
            _seed(c, f"S{n:05d}", stage="paper" if n < 851 else "live_graduated",
                  prior="live_graduated" if 846 <= n < 851 else "gauntlet", original=False)
        _seed(c, "current", engine=BACKTEST_ENGINE_VERSION, original=False)
        c.commit()
        assert queue.discover(c) == 851
        assert queue.discover(c) == 0
        page = queue.overview(c, 2, 1)
        assert page["counts"] == {"queued": 846, "running": 0, "retry": 0, "passed": 0, "held": 5}
        assert page["total"] == 851
        assert [item["strategy_id"] for item in page["items"]] == ["S00001", "S00002"]
        c.commit()
        assert len(queue.state_by_strategy(c)) == 851
        assert queue.state_by_strategy(c, "S00850")["S00850"]["reason_code"] == "prior_live"
        claim = queue.claim_next(c)
        assert claim and claim["strategy_id"] == "S00000"
        assert queue.claim_next(c) is None
        assert queue._inputs(c, claim, divergence_key)[1] == "missing_history"
        queue.finish(c, claim, {}, {"reason_code": "missing_history"}, divergence_key, valid_paper_replay_tests)
        assert queue.claim_next(c)["strategy_id"] == "S00001"


def test_proof_appends_paper_only_event_without_rewriting_prior_admission() -> None:
    from forven.probation import _binding

    with get_db() as c:
        claim, inputs = _claim(c)
        row = dict(c.execute("SELECT * FROM strategies WHERE id='S01'").fetchone())
        old = accepted_execution(c, "S01")
        assert "engine changed" in execution_binding(row, read_conn=c)[1]
        proof = _reply(inputs)
        assert queue.finish(c, claim, inputs, proof, divergence_key, valid_paper_replay_tests) == "passed"
        assert queue.finish(c, claim, inputs, proof, divergence_key, valid_paper_replay_tests) == "superseded"
        assert queue.discover(c) == 0
        assert dict(c.execute("SELECT * FROM strategies WHERE id='S01'").fetchone()) == row
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 2
        assert accepted_execution(c, "S01") == old
        assert c.execute("SELECT count(*) FROM backtest_results").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM trades").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM strategy_probation").fetchone()[0] == 0
        bound, error = execution_binding(row, read_conn=c)
        assert not error and bound["paper_only"] and bound["result_id"] == "private-confirmation"
        promoted, error = _binding(row)
        assert not promoted and error and "paper only" in error
        assert execution_binding({**row, "stage": "live_graduated"}, read_conn=c) == (
            {}, "Live execution settings are unverified; validate the existing live configuration before new entries",
        )
        c.execute("UPDATE strategies SET stage_changed_at='2026-02-20' WHERE id='S01'")
        assert "engine changed" in execution_binding(row, read_conn=c)[1]
        assert not queue.state_by_strategy(c)


@pytest.mark.parametrize("case", [
    "old_enough", "recent", "sparse", "no_scan", "old_scan", "evaluation_error", "other_market",
    "changed", "missing_count", "invalid_count", "new_open", "corrected_at_write", "scan_failed_at_write",
])
def test_recheck_restarts_only_the_inactivity_clock(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import evolution, paper_pool, probation

    now = datetime(2030, 6, 1, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return now.astimezone(tz)

    monkeypatch.setattr(evolution, "datetime", Clock)
    monkeypatch.setattr(paper_pool, "_now", lambda: now)
    resumed = now - timedelta(days=10 if case == "recent" else 70)
    with get_db() as c:
        claim, inputs = _claim(c)
        proof = _reply(inputs)
        if case != "missing_count":
            count = {"sparse": 10.0, "invalid_count": 40.5}.get(case, 80.0)
            proof["comparisons"] = [{"metric": "trades", "unit": "trades", "passed": True, "current": count}]
        assert queue.finish(c, claim, inputs, proof, divergence_key, valid_paper_replay_tests) == "passed"
        c.execute("UPDATE strategy_events SET created_at=? WHERE actor='paper_engine_revalidation'",
                  (resumed.isoformat(),))
        if case != "no_scan":
            c.execute("""INSERT INTO scanner_signal_results(strategy_id,ts,symbol,signal_type,block_reason)
                         VALUES ('S01',?,?,'evaluate',?)""", (
                (now - timedelta(days=2 if case == "old_scan" else 0)).isoformat(),
                "BTC" if case == "other_market" else "ETH",
                "data unavailable" if case == "evaluation_error" else "no_signal",
            ))
        if case == "changed":
            c.execute("UPDATE strategies SET timeframe='4h'")
        if case == "new_open":
            _position(c, "S01", "paper")
        row = dict(c.execute("SELECT * FROM strategies WHERE id='S01'").fetchone())
        assert not probation._binding(row)[0]
    original = evolution.transition_stage

    def race(*args: object, **kwargs: object) -> dict:
        with get_db() as conn:
            if case == "corrected_at_write":
                conn.execute("UPDATE strategy_events SET created_at=? WHERE actor='paper_engine_revalidation'",
                             (now.isoformat(),))
            if case == "scan_failed_at_write":
                conn.execute("UPDATE scanner_signal_results SET block_reason='no data'")
        return original(*args, **kwargs)

    monkeypatch.setattr(evolution, "transition_stage", race)
    decisions = evolution.paper_retire_sweep()
    if case in ("corrected_at_write", "scan_failed_at_write"):
        assert decisions[0]["result"].startswith("blocked:")
    elif case == "old_enough":
        assert decisions[0]["code"] == "idle" and decisions[0]["result"] == "archived"
        assert "70 days" in decisions[0]["detail"]
    else:
        assert not decisions
    with get_db() as c:
        stage, reason = c.execute("SELECT stage,status_reason FROM strategies WHERE id='S01'").fetchone()
        if case == "old_enough":
            assert stage == "archived" and reason.startswith("untestable:paper_idle")
        else:
            assert stage == "paper"


@pytest.mark.parametrize(("mutation", "expected"), [
    ("UPDATE backtest_results SET metrics_json='{\"n_trials\":99}' WHERE result_id='search'", "policy_changed"),
    ("UPDATE backtest_results SET config_json=json_set(config_json,'$.n_trials',99) "
     "WHERE result_id='search'", "policy_changed"),
    ("UPDATE backtest_results SET config_json=json_set(config_json,'$.discovery.trials',99) "
     "WHERE result_id='search'", "policy_changed"),
    ("UPDATE backtest_results SET config_json=json_set(config_json,'$.discovery.preview_trials',99) "
     "WHERE result_id='search'", "policy_changed"),
    ("UPDATE gauntlet_steps SET output_json='{}' WHERE id='matched'", "policy_changed"),
    ("UPDATE gauntlet_steps SET output_json='{}' WHERE id='other'", "passed"),
    ("UPDATE gauntlet_steps SET output_json='invalid' WHERE id='matched'", "missing_history"),
])
def test_paper_proof_binds_search_counts_and_only_the_confirmed_profile(mutation: str, expected: str) -> None:
    with get_db() as c:
        claim, initial = _claim(c)
        c.execute(
            """INSERT INTO backtest_results(result_id,strategy_id,result_type,metrics_json,config_json)
               VALUES('search','S01','optimization','{"n_trials":48}',
                      '{"n_trials":50,"discovery":{"trials":18,"preview_trials":3}}')""",
        )
        for version, workflow, rid in [(1, "matched", initial["result_id"]), (2, "other", "different")]:
            c.execute(
                """INSERT INTO gauntlet_workflows(id,strategy_id,definition_version,status,created_at,updated_at)
                   VALUES (?,'S01',?,'passed','2026-01-01','2026-01-01')""", (workflow, version),
            )
            c.execute(
                """INSERT INTO gauntlet_steps(id,workflow_id,step_key,order_index,status,result_id,output_json,updated_at)
                   VALUES (?,?,'confirmation_backtest',1,'passed',?,
                           '{"execution_profile_selection":{"selection":{"n_candidates":17}}}','2026-01-01')""",
                (workflow, workflow, rid),
            )
        inputs, code = queue._inputs(c, claim, divergence_key)
        assert code is None
        assert queue._selection_history(c, "S01", initial["result_id"]) == (inputs["selection_digest"], 16)
        c.execute(mutation)
        c.commit()
        assert queue.finish(c, claim, inputs, _reply(inputs), divergence_key, valid_paper_replay_tests) == expected
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == (2 if expected == "passed" else 1)


@pytest.mark.parametrize(("mutation", "code"), [
    ("UPDATE strategies SET stage='live_graduated'", "strategy_changed"),
    ("UPDATE strategies SET params='{\"rsi_period\":3}'", "strategy_changed"),
    ("UPDATE strategies SET pinned_backtest_id='new'", "strategy_changed"),
    ("UPDATE backtest_results SET deleted_at='today'", "missing_history"),
    ("UPDATE backtest_results SET config_json=json_set(config_json,'$.what_if',1)", "missing_history"),
    ("UPDATE backtest_results SET config_json=json_set(config_json,'$.offline_example',1)", "missing_history"),
    ("INSERT INTO backtest_result_trash VALUES('confirmed-S01','today')", "missing_history"),
    ("DROP TABLE gauntlet_steps", "missing_history"),
    ("INSERT OR REPLACE INTO kv(key,value) VALUES('forven:pipeline_thresholds','{\"preset\":\"strict\"}')", "policy_changed"),
    ("INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES('S01','active',10)", "operator_review"),
    ("INSERT INTO approvals(approval_type,target_id,created_at,updated_at) VALUES('promotion','S01','now','now')",
     "operator_review"),
])
def test_racing_operator_changes_never_publish_approval(mutation: str, code: str) -> None:
    with get_db() as c:
        claim, inputs = _claim(c)
        c.execute(mutation)
        c.commit()
        assert queue.finish(c, claim, inputs, _reply(inputs), divergence_key, valid_paper_replay_tests) == code
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 1


@pytest.mark.parametrize("execution", ["paper", "paper_challenger", "live"])
def test_open_positions_leave_exits_untouched_and_do_not_use_retry_budget(execution: str) -> None:
    with get_db() as c:
        claim, inputs = _claim(c)
        _position(c, "S01", execution)
        c.commit()
        assert queue.finish(c, claim, inputs, _reply(inputs), divergence_key, valid_paper_replay_tests) == "open_position"
        scheduled = queue.state_by_strategy(c)["S01"]
        assert scheduled["status"] == "retry" and scheduled["attempts"] == 0 and scheduled["next_attempt_at"]
        assert c.execute("SELECT status FROM trades").fetchone()[0] == "OPEN"
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 1


@pytest.mark.parametrize("change", ["truncated_contract", "missing_test", "stale_test", "missing_metrics", "wrong_contract", "foreign", "false"])
def test_partial_or_mixed_engine_replay_keeps_prior_entry_hold(change: str) -> None:
    with get_db() as c:
        claim, inputs = _claim(c)
        proof = _reply(inputs)
        if change == "truncated_contract":
            proof["required"] = ["walk_forward"]
            proof["tests"].pop("param_jitter")
        elif change == "missing_test":
            proof["tests"].pop("param_jitter")
        elif change == "stale_test":
            proof["tests"]["walk_forward"]["engine_version"] -= 1
        elif change == "missing_metrics":
            proof["tests"]["walk_forward"]["measured"] = False
        elif change == "wrong_contract":
            proof["contract"]["leverage"] = 6.0
        elif change == "foreign":
            proof["fingerprint"] = "other-configuration"
        else:
            proof["admitted"] = False
        assert queue.finish(c, claim, inputs, proof, divergence_key, valid_paper_replay_tests) == "unverified_test"
        assert queue.state_by_strategy(c)["S01"]["status"] == "held"
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 1


@pytest.mark.parametrize("key,value", [
    ("result_id", None), ("result_id", " "), ("result_id", "private-confirmation"),
    ("result_id", "private-cost_stress"), ("result_id", "confirmed-S01"),
    ("verdict", ""), ("verdict", "NOT_APPLICABLE"), ("verdict", "queued"), ("verdict", None),
])
def test_invalid_replay_receipt_cannot_satisfy_a_measured_check(key: str, value: str | None) -> None:
    with get_db() as c:
        claim, inputs = _claim(c)
        proof = _reply(inputs)
        proof["tests"]["walk_forward"][key] = value
        assert queue.finish(c, claim, inputs, proof, divergence_key, valid_paper_replay_tests) == "unverified_test"
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 1


def test_replay_preserves_recorded_failures_and_parameterless_strategies() -> None:
    with get_db() as c:
        _, inputs = _claim(c)
        for mode, accepted in [("research", True), ("strict", False)]:
            inputs["policy"]["forven:pipeline_thresholds"] = {
                "paper_door": {"mode": mode},
                "gauntlet": {"required_tests": ["walk_forward", "param_jitter", "regime_split"]},
            }
            proof = _reply(inputs)
            proof["tests"]["param_jitter"]["verdict"] = "NOT_APPLICABLE"
            proof["required"] = ["walk_forward", "param_jitter", "regime_split"]
            proof["tests"]["regime_split"]["verdict"] = "FAIL"
            assert queue._verified(inputs, proof, valid_paper_replay_tests) is accepted


@pytest.mark.parametrize("kind", ["monte_carlo", "cost_stress"])
@pytest.mark.parametrize("change", ["old_list", "missing", "failed"])
def test_default_replay_cannot_renew_with_an_incomplete_or_failed_grade(kind: str, change: str) -> None:
    with get_db() as c:
        claim, inputs = _claim(c)
        proof = _reply(inputs)
        if change == "old_list":
            proof["required"] = ["walk_forward", "param_jitter"]
        elif change == "missing":
            del proof["tests"][kind]
        else:
            proof["tests"][kind]["verdict"] = "FAIL"
        assert queue.finish(c, claim, inputs, proof, divergence_key, valid_paper_replay_tests) == "unverified_test"
        assert queue.state_by_strategy(c)["S01"]["status"] == "held"
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 1


@pytest.mark.parametrize("change,expected", [
    ({}, True),
    ({"pass_rate": .4}, False),
    ({"pass_rate": .4, "verdict": "FAIL", "rescued_by_fold_pass_rate": False}, False),
    ({"pass_rate": .4, "raw_verdict": "PASS", "rescued_by_fold_pass_rate": False}, True),
    ({"raw_verdict": None}, False),
    ({"folds": 1}, False),
    ({"pass_rate": True}, False),
    ({"pass_rate": float("nan")}, False),
    ({"rescued_by_fold_pass_rate": False}, False),
])
def test_paper_replay_verifies_walk_forward_against_frozen_thresholds(change: dict, expected: bool) -> None:
    with get_db() as c:
        _, inputs = _claim(c)
        inputs["policy"]["forven:pipeline_thresholds"] = {
            "paper_door": {"mode": "research", "walk_forward": "observe"},
            "robustness_thresholds": {"wfa_fold_pass_rate_min": .4},
            "safety_floors": {"wfa_fold_pass_rate_min": .6},
        }
        proof = _reply(inputs)
        grade = proof["tests"]["walk_forward"]
        grade.update(raw_verdict="FAIL", rescued_by_fold_pass_rate=True, pass_rate=.6)
        grade.update(change)
        assert queue._verified(inputs, proof, valid_paper_replay_tests) is expected


def test_double_walk_forward_failure_holds_paper_without_publishing_a_receipt() -> None:
    with get_db() as c:
        claim, inputs = _claim(c)
        outcome = {"reason_code": "wfa_both_reject"}
        assert queue.finish(c, claim, inputs, outcome, divergence_key, valid_paper_replay_tests) == "wfa_both_reject"
        held = queue.state_by_strategy(c)["S01"]
        assert held["status"] == "held" and held["reason_code"] == "wfa_both_reject"
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 1


@pytest.mark.parametrize("mutation", [
    "UPDATE backtest_results SET metrics_json='{\"verdict\":\"FAIL\"}' WHERE result_id='sealed'",
    "UPDATE backtest_results SET config_json='{\"selection_window\":{\"end\":\"2025-09-01\"}}' WHERE result_id='search'",
    "UPDATE backtest_results SET metrics_json='{\"total_trades\":44}' WHERE result_id='confirmed-S01'",
    "INSERT INTO backtest_result_trash VALUES ('sealed','today')",
])
def test_corrections_during_replay_invalidate_the_original_proof(mutation: str) -> None:
    with get_db() as c:
        claim, _ = _claim(c)
        c.executemany(
            """INSERT INTO backtest_results(result_id,strategy_id,result_type,metrics_json,config_json)
               VALUES(?,'S01',?,'{"verdict":"PASS"}','{}')""",
            [("sealed", "holdout"), ("search", "optimization")],
        )
        inputs, code = queue._inputs(c, claim, divergence_key)
        assert code is None
        c.execute(mutation)
        c.commit()
        assert queue.finish(c, claim, inputs, _reply(inputs), divergence_key, valid_paper_replay_tests) == "policy_changed"
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 1


def test_abandoned_leases_back_off_and_retry_without_admitting_late_results(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(queue, "_now", lambda: now)
    with get_db() as c:
        initial, inputs = _claim(c)
        _seed(c, "S02", original=False)
        c.execute("UPDATE paper_engine_revalidation SET owner_json='{}'")
        c.commit()
        assert queue.discover(c) == 1
        second = queue.claim_next(c)
        assert second and second["strategy_id"] == "S02"
        assert queue.finish(c, initial, inputs, _reply(inputs), divergence_key, valid_paper_replay_tests) == "superseded"
        queue.finish(c, second, {}, {"reason_code": "/private/path/secret"}, divergence_key, valid_paper_replay_tests)
        assert "private" not in json.dumps(queue.state_by_strategy(c))
        assert queue.claim_next(c) is None
        now += timedelta(hours=1)
        for _ in range(4):
            claim = queue.claim_next(c)
            assert claim
            now += timedelta(hours=1)
            queue.finish(c, claim, {}, {"reason_code": "runtime"}, divergence_key, valid_paper_replay_tests)
        assert queue.claim_next(c) is None
        assert all(item["status"] == "held" and item["attempts"] == 3 for item in queue.state_by_strategy(c).values())
        assert queue.discover(c) == 0


@pytest.mark.parametrize(("market", "declared", "status", "second", "hold"), [
    ("BTC", "BTC/USDT", "passed", False, "optimizer_market"),
    ("ETH", "TRX", "passed", False, "optimizer_market"),
    ("ETH/USDC", "ETH/USDC", "passed", False, "optimizer_market"),
    ("ETH", "ETH/USDT", "failed_gate", False, "missing_history"),
    ("ETH", "ETH/USDT", "passed", True, "missing_history"),
])
def test_replay_checks_search_before_cache_lookup_or_legacy_split(
    tmp_path: Path, market: str, declared: str, status: str, second: bool, hold: str,
) -> None:
    from forven import paper_replay

    with get_db() as c:
        _, inputs = _claim(c)
        for version in range(1, 3 if second else 2):
            wid, rid = f"workflow-{version}", f"search-{version}"
            c.execute(
                """INSERT INTO gauntlet_workflows(id,strategy_id,definition_version,status,created_at,updated_at)
                   VALUES (?,'S01',?,'passed','2026-01-01','2026-01-01')""", (wid, version),
            )
            c.execute(
                """INSERT INTO backtest_results(result_id,strategy_id,result_type,symbol,metrics_json,config_json)
                   VALUES (?,'S01','optimization',?,'{"n_trials":10}',?)""",
                (rid, market, json.dumps({"symbol": declared})),
            )
            c.executemany(
                """INSERT INTO gauntlet_steps(id,workflow_id,step_key,order_index,status,result_id,updated_at)
                   VALUES (?,?,?,?,?,?,'2026-01-01')""",
                [(rid, wid, "validation_optimization", 1, status, rid),
                 (wid, wid, "confirmation_backtest", 2, "passed", inputs["result_id"])],
            )
        with pytest.raises(paper_replay._Hold, match=f"^{hold}$"):
            paper_replay._project(c, inputs, {}, tmp_path, {})
        assert hold in queue._CODES


@pytest.mark.parametrize(("whole", "begin", "oos", "optimizer_start", "optimizer_end"), [
    (True, "2025-04-02T12", "2025-05-07T12", "2025-05-07T12", "2026-06-30T20"),
    (True, "2025-05-07T12", "2025-05-07T12", "2025-05-07T12", "2026-06-30T20"),
    (True, "2025-10-17T12", "2025-11-21T12", "2025-11-21T09", "2026-06-30T23"),
    (False, "2024-01-27T04", "2025-08-05T12", "2024-03-02T04", "2026-06-30T20"),
])
def test_upgrade_preserves_the_exact_scored_window(
    whole: bool, begin: str, oos: str, optimizer_start: str, optimizer_end: str,
) -> None:
    from forven.paper_replay import _Hold, _same_window, _scored_window

    end = "2026-06-30T20"
    data = dict(
        contract={"timeframe": "4h", "warmup": 210}, start=begin, end=end, whole_window=whole, as_of="snapshot",
        is_start=None if whole else begin, is_end=None if whole else "2025-08-05T08", oos_start=oos, oos_end=end,
    )
    window = {"start": optimizer_start, "end": optimizer_end}
    _scored_window(data, window)
    metrics = {"in_sample": {"start_date": data["is_start"], "end_date": data["is_end"]},
               "out_of_sample": {"start_date": oos, "end_date": end}}
    current = {"start_date": oos if whole else begin, "end_date": end,
               "metrics_json": json.dumps(metrics), "config_json": json.dumps({"whole_window": whole, "as_of": "snapshot"})}
    assert _same_window(data, current)
    metrics["out_of_sample"]["start_date"] = (datetime.fromisoformat(oos) - timedelta(hours=4)).isoformat()
    assert not _same_window(data, {**current, "metrics_json": json.dumps(metrics)})
    with pytest.raises(_Hold, match="missing_history"):
        _scored_window({**data, "oos_start": metrics["out_of_sample"]["start_date"]}, window)
    with pytest.raises(_Hold, match="missing_history"):
        _scored_window({**data, "end": "2026-07-01T00", "oos_end": "2026-07-01T00"}, window)


def test_validation_submitted_mid_replay_cannot_be_bypassed() -> None:
    with get_db() as c:
        claim, inputs = _claim(c)
        c.execute(
            """INSERT INTO backtest_results(result_id,strategy_id,result_type,config_json)
               VALUES('still-running','S01','param_jitter','{"status":"running"}')""",
        )
        c.commit()
        assert queue.finish(c, claim, inputs, _reply(inputs), divergence_key, valid_paper_replay_tests) == "validation_pending"
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 1


def test_newer_deleted_or_replaced_artifact_cannot_supply_a_reused_proof() -> None:
    with get_db() as c:
        claim, inputs = _claim(c)
        c.execute(
            """INSERT INTO backtest_results(result_id,strategy_id,result_type,config_json)
               VALUES('fresh','S01','param_jitter','{"status":"succeeded"}')""",
        )
        proof = _reply(inputs)
        proof["reused"] = {"fresh": queue._result_stamp(c.execute(
            "SELECT * FROM backtest_results WHERE result_id='fresh'").fetchone())}
        assert queue._reused_current(c, "S01", proof)
        c.execute("UPDATE backtest_results SET metrics_json='{\"verdict\":\"FAIL\"}' WHERE result_id='fresh'")
        assert not queue._reused_current(c, "S01", proof)
        c.execute("INSERT INTO backtest_result_trash VALUES ('fresh','today')")
        c.commit()
        assert queue.finish(c, claim, inputs, proof, divergence_key, valid_paper_replay_tests) == "policy_changed"
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 1


def test_queue_status_filter_bounds_and_global_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    import secrets

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from forven.routers.paper import router

    with get_db() as c:
        _seed(c, "S01")
        _seed(c, "S02", prior="live_graduated")
        _seed(c, "S03", prior="live_graduated")
        c.commit()
        assert queue.discover(c) == 3
    app = FastAPI()
    app.include_router(router)
    api_key, operator_key = secrets.token_urlsafe(), secrets.token_urlsafe()
    monkeypatch.setenv("FORVEN_API_KEY", api_key)
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", operator_key)
    with TestClient(app) as client:
        route = "/api/paper/revalidation"
        assert client.get(route).status_code == 401
        client.headers.update({"x-api-key": api_key})
        assert client.get(route).status_code == 401
        client.headers.update({"x-operator-key": operator_key})
        unfiltered = client.get(route).json()
        assert unfiltered["filtered_total"] == unfiltered["total"] == 3
        page = client.get(route, params={"status": "held", "limit": 1, "offset": 1}).json()
        assert page["counts"] == unfiltered["counts"]
        assert page["total"] == 3 and page["filtered_total"] == 2
        assert [item["strategy_id"] for item in page["items"]] == ["S03"]
        for params in ({"limit": 251}, {"limit": 0}, {"status": "live"}, {"offset": -1}):
            assert client.get(route, params=params).status_code == 422


@pytest.mark.parametrize(("condition", "expected"), [
    ("automatic", None), ("prior_same_admission", None), ("operator", "operator_review"),
    ("missing_event", "operator_review"), ("prior_no_admission", "operator_review"),
    ("different_confirmation", "operator_review"), ("different_event", "operator_review"),
    ("other_sweep", "operator_review"), ("unconfirmed", "operator_review"),
])
def test_only_documented_post_admission_housekeeping_allows_a_private_replay(
    condition: str, expected: str | None,
) -> None:
    from forven.gauntlet.engine import cancel_param_locked_workflows, cancel_workflow
    from forven.gauntlet.store import create_or_get_workflow

    with get_db() as c:
        _seed(c, "S01")
    workflow = create_or_get_workflow(strategy_id="S01")
    with get_db() as c:
        c.execute(
            """UPDATE gauntlet_steps SET result_id=?,status='passed'
               WHERE workflow_id=? AND step_key='confirmation_backtest'""",
            ("different" if condition == "different_confirmation" else "confirmed-S01", workflow["id"]),
        )
        c.execute("UPDATE strategy_events SET created_at='2026-01-10T00:00:00+00:00'")
    if condition == "operator":
        cancel_workflow(workflow["id"], actor="api", reason="strategy reached operator-owned stage (paper/live); gauntlet workflow cancelled")
    elif condition == "other_sweep":
        cancel_workflow(workflow["id"], actor="gauntlet_sweep", reason="strategy already at a terminal stage; zombie workflow cancelled")
    else:
        assert cancel_param_locked_workflows() == 1
    with get_db() as c:
        if condition == "missing_event":
            c.execute("DELETE FROM gauntlet_events WHERE event_type='workflow_cancelled'")
        elif condition == "different_event":
            c.execute("UPDATE gauntlet_events SET payload_json='{}' WHERE event_type='workflow_cancelled'")
        elif condition == "prior_no_admission":
            c.execute("UPDATE strategy_events SET created_at='2100-01-10'")
        elif condition == "prior_same_admission":
            c.execute(
                """INSERT INTO strategy_events(strategy_id,from_state,to_state,details_json,created_at)
                   SELECT strategy_id,from_state,to_state,details_json,'2100-01-10' FROM strategy_events""",
            )
        elif condition == "unconfirmed":
            c.execute("UPDATE gauntlet_steps SET status='cancelled' WHERE step_key='confirmation_backtest'")
        c.commit()
        before = [tuple(r) for r in c.execute("SELECT * FROM gauntlet_workflows")]
        assert queue.discover(c) == 1
        claim = queue.claim_next(c)
        assert claim is not None
        assert queue._inputs(c, claim, divergence_key)[1] == expected
        assert [tuple(r) for r in c.execute("SELECT * FROM gauntlet_workflows")] == before


def test_upgrade_recovers_legacy_warmup_holds_only_once() -> None:
    from forven.paper_replay import _Hold, _scored_window

    with get_db() as c:
        for sid in ("S01", "split", "failed", "missing", "edited", "passed", "hidden"):
            _seed(c, sid, original=sid != "missing")
        c.execute(
            """UPDATE backtest_results SET config_json=json_set(config_json,'$.whole_window',json('true')),
               metrics_json=? WHERE strategy_id<>'split'""",
            (json.dumps({"in_sample": {"start_date": "2025-01-01", "end_date": "2025-01-09T17", "total_trades": 0},
                         "out_of_sample": {"start_date": "2025-01-09T18", "end_date": "2026-01-01"}}),),
        )
        c.execute("UPDATE backtest_results SET deleted_at='today' WHERE strategy_id='hidden'")
        c.commit()
        assert queue.discover(c) == 7
        c.execute("ALTER TABLE paper_engine_revalidation DROP COLUMN replay_revision")
        c.execute("UPDATE paper_engine_revalidation SET status='held',reason_code='missing_history',attempts=1")
        c.execute("UPDATE paper_engine_revalidation SET reason_code='robustness' WHERE strategy_id='failed'")
        c.execute("UPDATE paper_engine_revalidation SET reason_code='passed',status='passed' WHERE strategy_id='passed'")
        c.execute("UPDATE strategies SET stage_changed_at='later' WHERE id='edited'")
        c.commit()
        assert queue.discover(c) == 1
        assert queue.discover(c) == 0
        claim = queue.claim_next(c)
        assert claim and claim["strategy_id"] == "S01" and claim["attempts"] == 1
        inputs, code = queue._inputs(c, claim, divergence_key)
        assert code is None
        window = {"start": inputs["oos_start"], "end": inputs["end"]}
        _scored_window(inputs, window)
        for change in ({"is_start": None}, {"is_end": "2025-01-09T16"}, {"is_start": "2024-12-31"}):
            with pytest.raises(_Hold, match="missing_history"):
                _scored_window({**inputs, **change}, window)
        c.execute("""UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.in_sample.total_trades',1)
                     WHERE strategy_id='S01'""")
        c.commit()
        assert queue._inputs(c, claim, divergence_key)[1] == "missing_history"
        queue.finish(c, claim, inputs, {"reason_code": "missing_history"}, divergence_key, valid_paper_replay_tests)
        c.execute("""UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.in_sample.total_trades',0)
                     WHERE strategy_id='S01'""")
        c.commit()
        assert queue.discover(c) == 0
        assert queue.claim_next(c) is None
        assert c.execute("SELECT count(*) FROM strategy_events").fetchone()[0] == 7


def test_forge_exposes_queue_progress_without_changing_probation_or_claiming_work(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import pipeline_explain

    with get_db() as c:
        _seed(c, "S01")
        c.commit()
        assert queue.discover(c) == 1
        before = queue.state_by_strategy(c)["S01"]
    monkeypatch.setattr(pipeline_explain, "_probation_entry", lambda *_: None)
    fleet = pipeline_explain.explain_pipeline(stage="paper")
    single = pipeline_explain.explain_strategy("S01")
    for row in (fleet["strategies"][0], single["strategy"]):
        assert row["evidence"]["paper_revalidation"] == before
        assert row["promotable"] is not True
    with get_db() as c:
        assert queue.state_by_strategy(c)["S01"] == before


def test_next_serial_pass_recovers_failed_publication_without_claiming_another_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with get_db() as c:
        abandoned, inputs = _claim(c)
        _position(c, "S01", "paper")
        _seed(c, "S02")
        c.commit()
        assert queue.discover(c) == 1
        assert queue.claim_next(c) is None
        with monkeypatch.context() as other:
            other.setattr(queue, "process_owner", lambda: {"owner_pid": -1})
            assert queue.claim_next(c, pass_id="next") is None
        second = queue.claim_next(c, pass_id="next")
        assert second and second["strategy_id"] == "S02"
        item = queue.state_by_strategy(c)["S01"]
        assert item["status"] == "retry" and item["reason_code"] == "open_position" and item["attempts"] == 0
        assert queue.finish(c, abandoned, inputs, _reply(inputs), divergence_key, valid_paper_replay_tests) == "superseded"


def test_upgrade_reads_legacy_infinite_regime_profit_factor_without_rewriting_report() -> None:
    metrics = json.dumps({
        "in_sample": {"start_date": "2025-01-01", "end_date": "2025-01-09T17", "total_trades": 0},
        "out_of_sample": {"start_date": "2025-01-09T18", "end_date": "2026-01-01",
                          "regimes": {"HIGH_VOL": {"profit_factor": float("inf")}}},
    })
    with get_db() as c:
        for sid, raw in (("legacy", metrics), ("invalid", "{")):
            _seed(c, sid)
            c.execute(
                """UPDATE backtest_results SET config_json=json_set(config_json,'$.whole_window',json('true')),
                   metrics_json=? WHERE strategy_id=?""", (raw, sid),
            )
        c.commit()
        assert queue.discover(c) == 2
        c.execute("UPDATE paper_engine_revalidation SET status='held',reason_code='missing_history'")
        c.commit()
        assert queue.discover(c) == 1
        assert queue.discover(c) == 0
        claim = queue.claim_next(c)
        assert claim and claim["strategy_id"] == "legacy"
        inputs, code = queue._inputs(c, claim, divergence_key)
        assert code is None
        assert queue._fingerprint(inputs)
        assert c.execute("SELECT metrics_json FROM backtest_results WHERE strategy_id='legacy'").fetchone()[0] == metrics
        assert queue.state_by_strategy(c)["invalid"]["status"] == "held"


def test_parallel_pass_claims_once_and_keeps_both_leases_until_publication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import threading

    from forven.gauntlet import engine, worker
    from forven.strategies import concurrency

    monkeypatch.setattr(queue, "_PASS_LOCK", threading.Lock())
    monkeypatch.setattr(queue, "_extra_replay_headroom", lambda: True)
    monkeypatch.setattr(worker, "_active", set())
    monkeypatch.setattr(engine, "_resolve_gauntlet_drain_workers", lambda: 3)
    monkeypatch.setenv("FORVEN_BACKTEST_SUBPROCESS_BUDGET", "3")
    with get_db() as c:
        for sid in ("S01", "S02", "S03"):
            _seed(c, sid)

    both, release = threading.Barrier(3), threading.Event()
    seen = []

    def compute(inputs: dict, *_: object) -> dict:
        seen.append(inputs["result_id"])
        if inputs["result_id"] != "confirmed-S03":
            both.wait(timeout=10)
            release.wait(timeout=10)
        return _reply(inputs)

    def dispatch() -> None:
        queue.start_pass(
            get_db, tmp_path, divergence_key, valid_paper_replay_tests, lambda: None,
            replay_slot=concurrency.try_replay_slot,
        )

    monkeypatch.setattr(queue, "_run_isolated", compute)
    dispatch()
    try:
        both.wait(timeout=10)
        dispatch()
        assert worker.has_capacity(for_claim=True)
        assert concurrency.active_backtest_subprocess_slots() == 2
        with get_db() as c:
            owners = [json.loads(row[0]) for row in c.execute(
                "SELECT owner_json FROM paper_engine_revalidation WHERE status='running'"
            )]
            assert len(owners) == 2 and owners[0]["pass_id"] == owners[1]["pass_id"]
            assert queue.claim_next(c, pass_id=owners[0]["pass_id"]) is None
            assert queue.claim_next(c) is None
    finally:
        release.set()
        assert queue._PASS_LOCK.acquire(timeout=15)
        queue._PASS_LOCK.release()
    assert sorted(seen) == ["confirmed-S01", "confirmed-S02", "confirmed-S03"]
    assert worker.runtime_status()["active_steps"] == concurrency.active_backtest_subprocess_slots() == 0
    with get_db() as c:
        assert queue.overview(c)["counts"]["passed"] == 3


def test_scheduled_paper_pass_finishes_claim_but_pauses_new_work_in_manual_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import threading
    from contextlib import nullcontext
    from types import SimpleNamespace

    from forven import system_pause
    from forven.gauntlet import peer_replay

    monkeypatch.setattr(queue, "_PASS_LOCK", threading.Lock())
    monkeypatch.setattr(queue, "_extra_replay_headroom", lambda: False)
    system_pause.set_system_mode("auto")
    with get_db() as c:
        _seed(c, "S01")
        _seed(c, "S02")

    papers: list[str] = []
    peers: list[str] = []
    monkeypatch.setattr(peer_replay, "pending", lambda conn: ["SP01"])
    peer_worker = SimpleNamespace(repair_one=lambda db, path, sid: peers.append(sid))

    def replay(inputs: dict, *_: object) -> dict:
        papers.append(inputs["strategy_id"])
        system_pause.set_system_mode("manual")
        return _reply(inputs)

    def dispatch(scheduled: bool) -> None:
        queue.start_pass(
            get_db, tmp_path, divergence_key, valid_paper_replay_tests, lambda: None,
            replay_slot=lambda _: nullcontext(True), peer_replays=peer_worker, scheduled=scheduled,
        )
        assert queue._PASS_LOCK.acquire(timeout=10)
        queue._PASS_LOCK.release()

    monkeypatch.setattr(queue, "_run_isolated", replay)
    dispatch(scheduled=True)
    with get_db() as c:
        checked = queue.state_by_strategy(c)
        assert checked["S01"]["status"] == "passed"
        assert checked["S02"]["status"] == "queued" and checked["S02"]["attempts"] == 0
        assert "Manual mode pauses automatic paper rechecks" in checked["S02"]["action"]
        assert queue.overview(c, status="queued")["items"] == [checked["S02"]]
    assert papers == ["S01"]
    assert peers == []

    dispatch(scheduled=False)
    assert papers == ["S01", "S02"]
    assert peers == ["SP01"]
    with get_db() as c:
        assert queue.overview(c)["counts"]["passed"] == 2


def test_scheduled_peer_pass_rechecks_manual_mode_between_candidates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import threading
    from contextlib import nullcontext
    from types import SimpleNamespace

    from forven import system_pause
    from forven.gauntlet import peer_replay

    monkeypatch.setattr(queue, "_PASS_LOCK", threading.Lock())
    monkeypatch.setattr(peer_replay, "pending", lambda conn: ["SP01", "SP02"])
    system_pause.set_system_mode("auto")
    peers: list[str] = []

    def repair(db: object, path: Path, sid: str) -> None:
        peers.append(sid)
        system_pause.set_system_mode("manual")

    queue.start_pass(
        get_db, tmp_path, divergence_key, valid_paper_replay_tests, lambda: None,
        replay_slot=lambda _: nullcontext(True), peer_replays=SimpleNamespace(repair_one=repair), scheduled=True,
    )
    assert queue._PASS_LOCK.acquire(timeout=10)
    queue._PASS_LOCK.release()
    assert peers == ["SP01"]


def test_manual_waiting_guidance_preserves_paper_retry_time_for_later() -> None:
    from forven import system_pause

    system_pause.set_system_mode("auto")
    with get_db() as c:
        claim, _ = _claim(c)
        queue._reschedule(c, claim, "open_position")
        running_time = queue.state_by_strategy(c, "S01")["S01"]["next_attempt_at"]
        assert running_time
    system_pause.set_system_mode("manual")
    with get_db() as c:
        item = queue.state_by_strategy(c, "S01")["S01"]
        assert item["reason_code"] == "open_position" and item["status"] == "retry"
        assert item["automatic_paused"] is True
        assert item["next_attempt_at"] == running_time
        assert "Settings → Automation" in item["action"]
        assert queue.overview(c, status="retry")["items"] == [item]
    system_pause.set_system_mode("auto")
    with get_db() as c:
        item = queue.state_by_strategy(c, "S01")["S01"]
        assert item["next_attempt_at"] == running_time
        assert item["automatic_paused"] is False
        assert "Manual mode" not in item["action"]


def test_scheduler_distinguishes_automatic_paper_check_from_run_now(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from forven import scheduler

    origins: list[bool] = []

    def start(*args: object, scheduled: bool, **kwargs: object) -> None:
        origins.append(scheduled)

    async def tick(*args: object, **kwargs: object) -> dict:
        return {"ok": True}

    monkeypatch.setattr(queue, "start_pass", start)
    monkeypatch.setattr(scheduler, "_run_sync_job", tick)
    job = {
        "id": "forven-gauntlet-step-loop", "name": "Gauntlet Workflow Advancer",
        "command": "gauntlet-step-loop", "payload": '{"kind":"gauntlet_step_loop"}',
    }
    assert asyncio.run(scheduler.run_job({**job, "_scheduled_due": "2026-12-31T20:00:00Z"})) == ("ok", None)
    assert asyncio.run(scheduler.run_job(job)) == ("ok", None)
    assert origins == [True, False]


@pytest.mark.parametrize(("saved", "expected"), [
    ({}, "manual"),
    ({"paused": True}, "auto"),
    ({"generation_paused": "true"}, "semi_auto"),
    ({"system_mode": " Manual ", "generation_paused": False}, "manual"),
    ({"system_mode": "semi-auto"}, "semi_auto"),
])
def test_recheck_reader_matches_saved_and_legacy_autonomy(saved: dict, expected: str) -> None:
    from forven.db import kv_set
    from forven.system_mode_state import read_system_mode
    from forven.system_pause import get_system_mode

    kv_set("system_state", saved)
    with get_db() as c:
        assert read_system_mode(c) == get_system_mode() == expected
