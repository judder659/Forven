"""Observation probes. Passes on the snapshot's accounting discrepancies."""

import pytest

from forven import billing_guard, db
from forven.research_missions import research_routes as routes
from forven.research_missions.models import MissionError
from tests.test_research_routes import (
    clock as clock,
    stamp,
    _REMOTE,
    _START,
    plan,
    reserve,
    send,
    proof,
)


def test_late_matching_receipt_after_rejection_does_not_stop_fallback(
    clock: list[int],
) -> None:
    task = plan(local_only=False, allow_fallback=True)
    candidates = (proof(), proof(_REMOTE))
    first = reserve(task, *candidates)
    receipt = send(first, task, *candidates)
    with db.get_db_immediate() as conn:
        routes.reject(conn, first)
    with (
        pytest.raises(MissionError, match="No sent attempt"),
        db.get_db_immediate() as conn,
    ):
        routes.settle(conn, first, receipt)
    with db.get_db() as conn:
        assert routes.usage(conn)["unresolved"] == 0
        assert routes.usage(conn)["settled_tokens"] == 0
        routes.check_ledger(conn)
    second = reserve(task, *candidates)
    send(second, task, *candidates)
    with db.get_db() as conn:
        assert [r["state"] for r in routes.history(conn)] == ["dispatched", "released"]


def test_disputed_settlement_does_not_reach_profile(clock: list[int]) -> None:
    task = plan()
    key = reserve(task)
    receipt = send(key, task)
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, receipt) == "settled"
        assert routes.settle(conn, key, {**receipt, "input_tokens": 111}) == "held"
    with db.get_db() as conn:
        assert routes.history(conn)[0]["state"] == "held"
        with pytest.raises(MissionError, match="disputed"):
            routes.check_ledger(conn)
        assert (
            conn.execute(
                "SELECT state FROM agent_call_reservations WHERE id=?", (key,)
            ).fetchone()[0]
            == "settled"
        )
        projection = billing_guard._today(conn, _START)
        assert (
            not projection.unknown
            and projection.reserved == 0
            and projection.recorded == 0.000016
        )
        from forven.agent_billing import require_call_capacity

        require_call_capacity(conn, _START, 0.000100, 84)


def test_split_disagreement_not_detected_by_recording_planner(clock: list[int]) -> None:
    task = plan()
    key = reserve(task)
    receipt = send(key, task)
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, receipt) == "settled"
        conn.execute(
            "UPDATE agent_model_calls SET input_tokens=input_tokens-1,output_tokens=output_tokens+1 WHERE id=?",
            (key,),
        )
        routes.check_ledger(conn)
        assert routes.history(conn)[0]["state"] == "settled"
        assert routes.settle(conn, key, receipt) == "settled"
    with pytest.raises(MissionError):
        reserve(plan(options=("c" * 64, "d" * 64)))
    clock[0] = 180
    assert reserve(
        plan(source_at=stamp(180), options=("c" * 64, "d" * 64)),
        proof(verified_at=stamp(180)),
    )


def test_recording_uses_global_remote_despite_explicit_local_brain_selection(
    clock: list[int],
) -> None:
    from forven import brain
    from forven.research_missions import repository as repo
    from tests.test_research_routes import _LOCAL

    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE agents SET model='lmstudio', model_id='fixture-local' WHERE id='brain'"
        )
    db.kv_set(
        "forven:model-routing",
        {
            "provider_priority": ["openai"],
            "default_models": {"openai": "fixture-remote"},
            "fallback_chains": {},
        },
    )
    assert brain.resolve_brain_provider_model() == tuple(_LOCAL.split(":", 1))
    task = plan(local_only=False, allow_fallback=False)
    evidence = (proof(_LOCAL), proof(_REMOTE))
    with db.get_db() as conn:
        conn.execute("BEGIN")
        assert routes.dry_run(conn)["route_id"] == repo.digest(_REMOTE)
        assert routes.explain_recording(conn, task, evidence)["destination"] == "remote"
    key = reserve(task, *evidence)
    send(key, task, *evidence)
    with db.get_db() as conn:
        (item,) = routes.history(conn)
        assert (
            item["route_id"] == repo.digest(_REMOTE) and item["state"] == "dispatched"
        )
        assert item["fallback_count"] == 0
