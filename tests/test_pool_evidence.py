"""No historical or sealed data are loaded by these tests."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from forven.portfolio.evidence import (
    Seal,
    audit,
    classify,
    holdout_action,
    record_design,
)
from forven.portfolio.ledger import Conflict
from forven.portfolio.schema import install
from tests.test_research_holdout import _insert_holdout, _insert_strategy
from tests.test_research_holdout import holdout_on as holdout_on


def test_dated_audit_partitions_and_overlaps() -> None:
    records = []
    for n, reason, rob in [
        (732, "paper_only", "missing"),
        (107, "engine_mismatch", "missing"),
        (7, "other", "missing"),
        (13, None, "failed"),
        (1, None, "missing"),
        (8, None, "pass"),
    ]:
        evidence = classify(
            [
                {"key": "execution_verified", "code": reason, "ok": not reason},
                {"key": "engine_fresh", "ok": True},
                {"key": "backtest_trades", "ok": True},
                {"key": "robustness", "ok": rob == "pass", "code": f"robustness_{rob}"},
            ]
        )
        records.extend([{"evidence": evidence}] * n)
    data = audit(records)
    assert data["count"] == 868
    assert data["partition"] == {
        "paper_only": 732,
        "engine_mismatch": 107,
        "stale_reference": 7,
        "current": 22,
    }
    assert data["current_robustness"] == {"fail": 13, "missing": 1, "pass": 8}
    assert data["overlapping"]["robustness_missing"] == 847
    assert audit([{"eligible": True}])["partition"] == {"unclassified": 1}
    assert (
        classify(
            [
                {"key": "execution_verified", "ok": True},
                {"key": "engine_fresh", "ok": True},
            ]
        )["first"]
        == "missing_history"
    )


def _seal() -> Seal:
    return Seal(
        cohort="a",
        family="f",
        binding="v1",
        declared_ms=3,
        first_read_ms=4,
        start_ms=1,
        end_ms=9,
        global_start_ms=1,
        protected_since_ms=1,
        known_clean=True,
    )


@pytest.mark.parametrize(
    "source",
    [
        "cache",
        "feature",
        "export",
        "dataset",
        "agent",
        "selection",
        "restore",
        "warmup",
    ],
)
def test_no_retroactive_lane(source: str) -> None:
    c = sqlite3.connect(":memory:")
    install(c)
    c.execute("BEGIN IMMEDIATE")
    s = _seal()
    assert record_design(c, s) == record_design(c, s)
    for change in [
        {"exposures": (source,)},
        {"first_read_ms": 3},
        {"start_ms": 0},
        {"end_ms": 10},
        {"family_budget": 5},
    ]:
        with pytest.raises(Conflict):
            record_design(c, s.model_copy(update=change))
    assert c.execute("SELECT COUNT(*) FROM pool_seals").fetchone()[0] == 1


def test_holdout_action_cannot_publish_or_retest() -> None:
    for status, answer in [
        ("pass", "reuse_pass"),
        ("fail", "retain_failure"),
        ("running", "wait"),
        ("review", "review_original"),
        ("exempt", "review_original"),
        ("error", "review_original"),
        ("budget_exhausted", "review_original"),
    ]:
        assert (
            holdout_action(
                {"state": status, "result_id": "x"},
                prerequisites=False,
                fit="unknown",
                authorized=False,
                seal=_seal(),
            )
            == answer
        )
    for fit, ready, auth, out in [
        ("trial", True, False, "approval_required"),
        ("neither", True, True, "prerequisites"),
        ("unknown", True, True, "prerequisites"),
        ("normal_only", False, True, "prerequisites"),
        ("trial", True, True, "request_locked_workflow"),
    ]:
        assert (
            holdout_action(
                {"state": "missing"},
                prerequisites=ready,
                fit=fit,
                authorized=auth,
                seal=_seal(),
            )
            == out
        )


@pytest.mark.usefixtures("forven_db")
def test_family_race(monkeypatch: pytest.MonkeyPatch, holdout_on: dict) -> None:
    from forven.robustness import engine

    holdout_on["max_family_shots"] = 1
    barrier = Barrier(2)
    reservations: list[str] = []
    for sid in ("S-A", "S-B"):
        _insert_strategy(sid)

    def reserve(sid: str, *, source: str) -> dict:
        reservations.append(sid)
        _insert_holdout(sid, status="running", rid="job-" + sid)
        return {"result_id": "job-" + sid}

    monkeypatch.setattr(engine, "run_holdout_submit", reserve)

    def compete(sid: str) -> str:
        barrier.wait(timeout=5)
        return engine.ensure_holdout(sid)["state"]

    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(compete, ["S-A", "S-B"])) == [
            "budget_exhausted",
            "running",
        ]
    assert len(reservations) == 1
    winner, = reservations
    assert engine.holdout_state(winner)["result_id"] == "job-" + winner
    loser, = {"S-A", "S-B"} - {winner}
    assert engine.holdout_state(loser)["state"] == "budget_exhausted"
