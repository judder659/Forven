"""One held-back draw remains spent even if its verdict cannot be trusted now."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest
from fastapi import HTTPException

from forven import db, policy, research_holdout
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.evolution import _is_pending_evidence_gate_reason
from forven.gauntlet import status, tasks
from forven.robustness import engine
from tests.test_research_holdout import CUTOFF, _gauntlet_candidate, _insert_holdout, _insert_strategy
from tests.test_research_holdout import holdout_on as holdout_on

pytestmark = pytest.mark.usefixtures("forven_db", "holdout_on")


def _amend(**changes: object) -> None:
    with db.get_db() as conn:
        row = conn.execute("SELECT config_json FROM backtest_results WHERE result_id='held'").fetchone()
        config = json.loads(row[0])
        conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id='held'", (json.dumps({**config, **changes}),))


def _forbid_resubmission(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("The first held-back draw has already been spent.")

    monkeypatch.setattr(engine, "run_holdout_submit", forbidden)


def test_supervised_paper_is_a_pending_gate_even_with_an_empty_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert_strategy("S-H")
    assert engine.holdout_state("S-H")["state"] == "missing"
    monkeypatch.setenv("FORVEN_SUPERVISED_PAPER", "1")
    state = engine.ensure_holdout("S-H", source="user")
    assert state == {"state": "read_only", "family": "donchian"}
    summary = engine.holdout_summary("S-H")
    assert summary["state"] == "read_only" and summary["latest"] is None
    for stage in ("paper", "live"):
        message, code = engine.holdout_gate_reason("S-H", submit=True, stage=stage)
        assert code == "holdout_pending" and "sealed" in message
        assert policy._extract_reason_code(message) == code
        assert _is_pending_evidence_gate_reason(message)
    assert engine.holdout_family_shots("donchian", CUTOFF) == 0


def test_supervised_paper_refuses_direct_submission_and_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert_strategy("S-H")
    monkeypatch.setenv("FORVEN_SUPERVISED_PAPER", "1")
    for run in (engine.run_holdout_submit, engine._run_holdout_analysis):
        with pytest.raises(HTTPException) as refused:
            run("S-H")
        assert refused.value.status_code == 409
        assert "supervised paper" in refused.value.detail
    assert engine.holdout_rows("S-H") == []
    assert engine.holdout_family_shots("donchian", CUTOFF) == 0


@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
def test_supervised_paper_preserves_prior_decisions_and_family_usage(
    verdict: str, monkeypatch: pytest.MonkeyPatch, holdout_on: dict,
) -> None:
    _insert_holdout("S-H", status="succeeded", verdict=verdict, rid="held")
    _insert_strategy("S-SIB")
    holdout_on["max_family_shots"] = 1
    monkeypatch.setenv("FORVEN_SUPERVISED_PAPER", "1")
    assert engine.ensure_holdout("S-H")["state"] == verdict.lower()
    assert engine.holdout_summary("S-H")["latest"]["result"]["verdict"] == verdict
    assert engine.ensure_holdout("S-SIB")["state"] == "budget_exhausted"
    assert engine.holdout_family_shots("donchian", CUTOFF) == 1


@pytest.mark.parametrize("reason", [
    "soft_delete", "trash", "old_engine", "source", "data", "symbol", "timeframe", "ambiguous", "missing",
    "bad_json", "missing_config", "inconsistent", "contradicted", "empty_measurement", "invalid_measurement",
])
def test_unverifiable_verdict_neither_advances_nor_draws_again(
    reason: str, monkeypatch: pytest.MonkeyPatch, holdout_on: dict,
) -> None:
    _insert_holdout("S-H", status="succeeded", verdict="PASS", rid="held")
    _forbid_resubmission(monkeypatch)
    if reason == "old_engine":
        _amend(engine_version=BACKTEST_ENGINE_VERSION - 1)
    elif reason == "source":
        _amend(execution_identity={"runtime_type": "donchian_breakout", "hash": "old"})
    elif reason == "data":
        _amend(data_fingerprint="wrong-data-semantics")
    elif reason == "inconsistent":
        _amend(request={"strategy_id": "another", "family": "donchian", "cutoff": CUTOFF.isoformat()})
    elif reason == "ambiguous":
        _insert_holdout("S-H", status="succeeded", verdict="FAIL", rid="another")
    else:
        with db.get_db() as conn:
            if reason == "soft_delete":
                conn.execute("UPDATE backtest_results SET deleted_at=datetime('now')")
            elif reason == "trash":
                conn.execute("INSERT INTO backtest_result_trash VALUES ('held', datetime('now'))")
            elif reason == "symbol":
                conn.execute("UPDATE strategies SET symbol='SOL/USDT'")
            elif reason == "timeframe":
                conn.execute("UPDATE strategies SET timeframe='4h'")
            elif reason == "missing_config":
                conn.execute("UPDATE backtest_results SET config_json='[]'")
            else:
                payloads = {
                    "missing": "{}",
                    "bad_json": "{bad",
                    "contradicted": '{"verdict":"PASS","out_of_sample":{"total_return_pct":-0.02,"total_trades":10}}',
                    "empty_measurement": '{"verdict":"PASS","out_of_sample":{}}',
                    "invalid_measurement": '{"verdict":"PASS","out_of_sample":{"total_return_pct":"NaN","total_trades":10}}',
                }
                conn.execute("UPDATE backtest_results SET metrics_json=?", (payloads[reason],))

    state = engine.holdout_state("S-H")
    assert state["state"] == "review" and state["reason"]
    assert engine.ensure_holdout("S-H") == state
    for stage in ("paper", "live"):
        message, code = engine.holdout_gate_reason("S-H", submit=True, stage=stage)
        assert code == "holdout_review" and "operator review" in message
        assert policy._extract_reason_code(message) == code
        assert _is_pending_evidence_gate_reason(message)
        assert code in policy._EVIDENCE_ABSENCE_REASON_CODES
    summary = engine.holdout_summary("S-H")
    assert summary["state"] == "review" and summary["latest"] is None
    if reason != "missing_config":
        assert engine.holdout_family_shots("donchian", CUTOFF) == (2 if reason == "ambiguous" else 1)
        holdout_on["max_family_shots"] = 1
        _insert_strategy("S-SIB")
        assert engine.holdout_state("S-SIB")["state"] == "budget_exhausted"


@pytest.mark.parametrize(("verdict", "net"), [("PASS", 0.05), ("FAIL", -0.02)])
@pytest.mark.parametrize("legacy", [True, False])
def test_retains_a_real_verdict_and_never_repeats_it_at_the_quarterly_roll(
    verdict: str, net: float, legacy: bool, monkeypatch: pytest.MonkeyPatch, holdout_on: dict,
) -> None:
    _insert_holdout("S-H", status="succeeded", verdict=verdict, rid="held")
    _forbid_resubmission(monkeypatch)
    if not legacy:
        _amend(engine_version=BACKTEST_ENGINE_VERSION)
        with db.get_db() as conn:
            payload = {"verdict": verdict, "out_of_sample": {"total_return_pct": net, "total_trades": 9}}
            conn.execute("UPDATE backtest_results SET metrics_json=?", (json.dumps(payload),))
    holdout_on["cutoff"] = "2026-04-01"
    assert engine.ensure_holdout("S-H")["state"] == verdict.lower()
    assert engine.holdout_summary("S-H")["latest"]["result"]["verdict"] == verdict
    reason = engine.holdout_gate_reason("S-H", submit=True)
    if verdict == "PASS":
        assert reason is None
    else:
        assert reason[1] == "holdout_reject"


@pytest.mark.parametrize("field", ["total_trades", "total_return_pct"])
@pytest.mark.parametrize("value", [None, "", "NaN", "Infinity", -float("inf"), True])
def test_nonmeasurements_cannot_decide_the_one_shot(field: str, value: object) -> None:
    oos = {"total_trades": 20, "total_return_pct": 0.05, field: value}
    outcome, reasons = research_holdout.verdict({"out_of_sample": oos}, {"status": "pass"}, 5)
    assert outcome == "REVIEW" and reasons


def test_measured_zero_is_distinct_from_absence() -> None:
    oos = {"total_trades": 0, "total_return_pct": 0}
    outcome, reasons = research_holdout.verdict({"out_of_sample": oos}, {"status": "pass"}, 5)
    assert outcome == "FAIL" and len(reasons) == 2


def test_held_back_gate_requests_operator_review_instead_of_draining_or_archiving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_resubmission(monkeypatch)
    monkeypatch.setattr(status, "get_strategy_gauntlet_status", lambda sid, **kw: {"ok": True, "missing_required": [], "tests": {}})
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a, **k: None)
    _gauntlet_candidate(monkeypatch, "S-H", verdict=None)
    _insert_holdout("S-H", status="succeeded", verdict="PASS", rid="held")
    _amend(engine_version=BACKTEST_ENGINE_VERSION - 1)
    for _ in range(6):
        outcome = tasks.run_paper_promotion_gate({"id": "wf-h", "strategy_id": "S-H"}, {"step_key": "paper_promotion_gate"})
        assert outcome["status"] == "blocked_operator"
        assert outcome["merit"] is False and outcome["retryable"] is False
        assert outcome["reason_code"] == outcome["transition"]["gate_reason_code"] == "holdout_review"
    with db.get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id='S-H'").fetchone()[0] == "gauntlet"


def test_holdout_reservation_is_serialized_across_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert_strategy("S-H")
    calls: list[str] = []

    def submit(sid: str, **kwargs: object) -> dict:
        calls.append(sid)
        _insert_holdout(sid, status="running", rid="held")
        return {"result_id": "held"}

    monkeypatch.setattr(engine, "run_holdout_submit", submit)
    lock_script = (
        "import sys\nfrom filelock import FileLock\n"
        "with FileLock(sys.argv[1], timeout=2):\n print('locked',flush=True)\n sys.stdin.readline()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", lock_script, str(db.FORVEN_DB) + ".holdout.lock"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as process:
        try:
            assert process.stdout.readline().strip() == "locked"
            with pytest.raises(HTTPException) as busy:
                engine.ensure_holdout("S-H")
            assert busy.value.status_code == 503 and not calls
            assert engine.holdout_gate_reason("S-H", submit=True)[1] == "holdout_pending"
        finally:
            process.communicate(input="release\n", timeout=10)
    assert engine.ensure_holdout("S-H")["submitted"] is True
    assert engine.ensure_holdout("S-H")["state"] == "running"
    assert calls == ["S-H"]


@pytest.mark.parametrize(("mode", "stage"), [("strict", "paper"), ("research", "live")])
def test_holdout_summary_names_the_hop_that_seals_the_test(
    mode: str, stage: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(policy, "load_pipeline_config", lambda: {"paper_door": {"mode": mode, "holdout_stage": "live"}})
    _insert_strategy("S-H")
    assert engine.holdout_summary("S-H")["holdout_stage"] == stage


def test_review_action_reaches_both_reports_without_inviting_a_repeat() -> None:
    from forven.agent.reports import fetch_gate_report
    from forven.pipeline_explain import _classify_gate_reason, _paper_check_override

    reason = policy.GateRejection("held-back decision", reason_code="holdout_review")
    code, kind, action = _classify_gate_reason(reason)
    assert code == "holdout_review" and kind == "evidence" and action[0] == "review_strategy"
    assert "Do not repeat" in action[1]
    assert _paper_check_override({"key": "held_back", "ok": False, "code": code}, "", "", ("", "")) == (
        kind, code, action,
    )

    def legacy_get(path: str) -> dict:
        if path.endswith("/container"):
            return {"strategy": {"stage": "paper"}}
        return {"steps": [{"status": "failed", "reason_code": code, "detail": "Review needed"}]}

    report = fetch_gate_report(legacy_get, "S-H")
    assert report["promotion_ready"] is False and report["agent_may_promote"] is False
    assert report["failed_gates"][0]["reason_code"] == code and "Do not repeat" in report["next_actions"][0]


def test_changed_parameters_do_not_reopen_an_already_measured_draw(monkeypatch: pytest.MonkeyPatch) -> None:
    _insert_strategy("S-H")
    _insert_holdout("S-H", status="running", rid="held")
    _amend(job_id="job")
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET params=?", (json.dumps({"n": 50}),))
        conn.execute("UPDATE backtest_results SET metrics_json=?", (json.dumps({"status": "running"}),))
    assert not engine._update_result_row(
        result_id="held", job_id="job", status="succeeded", metrics={"verdict": "PASS"}, config_updates={},
    )
    assert engine.holdout_family_shots("donchian", CUTOFF) == 1
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET params=?", (json.dumps({"n": 20}),))
    _forbid_resubmission(monkeypatch)
    assert engine.ensure_holdout("S-H")["state"] == "review"


@pytest.mark.parametrize("delete_type", ["tombstone", "deleted_at"])
def test_retention_does_not_restore_a_spent_holdout(
    monkeypatch: pytest.MonkeyPatch, delete_type: str,
) -> None:
    from forven.maintenance import prune_trashed_backtest_results

    _insert_holdout("S-H", status="succeeded", verdict="PASS", rid="held")
    _forbid_resubmission(monkeypatch)
    with db.get_db() as conn:
        if delete_type == "tombstone":
            conn.execute("INSERT INTO backtest_result_trash VALUES ('held','2020-01-01')")
        else:
            conn.execute("UPDATE backtest_results SET deleted_at='2020-01-01'")
        conn.execute(
            "INSERT INTO backtest_results(result_id, strategy_id, result_type, deleted_at) "
            "VALUES('ordinary','S-H','backtest','2020-01-01')"
        )
    assert prune_trashed_backtest_results(7, batch=1) == 1
    assert engine.holdout_family_shots("donchian", CUTOFF) == 1
    assert engine.ensure_holdout("S-H")["state"] == "review"
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM backtest_results WHERE result_id='ordinary'").fetchone()
        conn.execute("DELETE FROM backtest_result_trash WHERE result_id='held'")
        conn.execute("UPDATE backtest_results SET deleted_at=NULL WHERE result_id='held'")
    assert engine.holdout_state("S-H")["state"] == "pass"


@pytest.mark.parametrize("changed", ["params", "symbol", "cutoff"])
def test_never_unseals_market_data_for_a_changed_reservation(
    monkeypatch: pytest.MonkeyPatch, holdout_on: dict, changed: str,
) -> None:
    _insert_strategy("S-H")
    monkeypatch.setattr(engine, "_submit_result", lambda **kwargs: kwargs)
    monkeypatch.setattr(research_holdout, "unsealed", lambda: pytest.fail("Unauthorised held-back window"))
    queued = engine.ensure_holdout("S-H")
    assert queued["state"] == "running"
    # Run the same adapter, intercepting the queue so the strategy can change first.
    run = engine.run_holdout_submit("S-H")["runner"]
    if changed == "cutoff":
        holdout_on["cutoff"] = "2026-04-01"
    else:
        with db.get_db() as conn:
            if changed == "params":
                conn.execute("UPDATE strategies SET params=?", (json.dumps({"n": 50}),))
            else:
                conn.execute("UPDATE strategies SET symbol='ETH/USDT'")
    with pytest.raises(HTTPException) as mismatch:
        run()
    assert mismatch.value.status_code == 409 and "reservation changed" in mismatch.value.detail


@pytest.mark.parametrize("empty", [None, "", "  ", "{}"])
def test_implicit_and_explicit_builtin_defaults_share_one_holdout_draw(
    empty: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.util import params_fingerprint
    from tests.test_optimization_executor_integrity import _Deferred

    _insert_strategy("S-H")
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET params=? WHERE id='S-H'", (empty,))
    executor = _Deferred()
    monkeypatch.setattr(engine, "_ROBUSTNESS_EXECUTOR", executor)
    monkeypatch.setattr(engine, "_robustness_system_running", 0)
    assert engine.holdout_state("S-H", check_budget=False)["state"] == "missing"
    first = engine.ensure_holdout("S-H")
    try:
        assert first["submitted"] is True
        queued = engine.holdout_rows("S-H")[0]
        config = queued["config"]
        assert config["params_hash"] == params_fingerprint({})
        with db.get_db() as conn:
            conn.execute("UPDATE strategies SET params='{}' WHERE id='S-H'")
        assert engine.ensure_holdout("S-H")["state"] == "running"
        assert engine._update_result_row(
            result_id=first["result_id"], job_id=config["job_id"], status="succeeded",
            metrics={"verdict": "PASS", "out_of_sample": {"total_trades": 14, "total_return_pct": .12}},
            config_updates=None,
        )
        with db.get_db() as conn:
            conn.execute("UPDATE strategies SET params=NULL WHERE id='S-H'")
        assert engine.ensure_holdout("S-H")["state"] == "pass"
        assert len(executor.jobs) == 1
    finally:
        for _, future in executor.jobs:
            future.cancel()


@pytest.mark.parametrize("malformed", ["null", "[1]", "broken"])
def test_invalid_builtin_defaults_cannot_spend_or_authorize_a_draw(
    malformed: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_strategy("S-H")
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET params=? WHERE id='S-H'", (malformed,))
    _forbid_resubmission(monkeypatch)
    assert engine.ensure_holdout("S-H")["state"] == "review"
