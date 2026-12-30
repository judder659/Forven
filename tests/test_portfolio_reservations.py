"""The rehearsal ledger only writes to temporary SQLite. No signing client is used."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from forven import db
from forven.portfolio import read_model, rollout
from forven.portfolio import reservations as r
from forven.portfolio import settlement as s
from forven.portfolio.allocation import allocate
from forven.portfolio.authority import Grant, Mandate
from forven.portfolio.dispatch import Receipt, RecordingVenue, dispatch
from forven.portfolio.examples import (
    SCOPE,
    T,
    account,
    batch,
    intent,
    policy,
    rehearsal,
)
from forven.portfolio.execution import Fill
from forven.portfolio.models import Batch, Exposure, Quote, VenuePosition
from forven.portfolio.reservations import Conflict, Fence, Proof
from forven.portfolio.settlement import Protection, Reference, Terminal


def proposal(name: str = "A23", **changes: Any) -> Batch:
    signal = intent(
        name,
        worst_price=".1",
        stop=".108",
        fees_per_unit=0,
        full_risk_usd="3.2",
        first_quote=Quote(
            at_ms=T - 50,
            received_ms=T - 30,
            bid=".1",
            ask=".101",
            bid_units=1000,
            ask_units=1000,
        ),
    )
    return batch(signal, mode="rehearsal", policy=policy(total_usd=1), **changes)


def claim(intent_id: str) -> dict:
    return next(
        row for row in r.inspect(SCOPE)["claims"] if row["intent_id"] == intent_id
    )


def proof(intent_id: str, **kwargs: Any) -> Proof:
    state = r.inspect(SCOPE)["owner"]
    row = claim(intent_id)
    terms = json.loads(row["terms"])
    at = kwargs.get("as_of_ms", T + 2)
    mark = Decimal(terms["initial_mark"])
    tick = Decimal(terms["tick"])
    return Proof(
        **{
            "as_of_ms": T + 2,
            "snapshot_id": state["snapshot_id"],
            "generation": state["generation"],
            "policy_revision": state["revision"],
            "intent_digest": terms["intent_digest"],
            "metadata_revision": terms["metadata"],
            "asset": terms["asset"],
            "quote": Quote(
                at_ms=at - 1,
                received_ms=at,
                bid=mark,
                ask=mark + tick,
                bid_units=1000,
                ask_units=1000,
            ),
            "limit": terms["worst"],
            "mark": terms["initial_mark"],
            "stop": terms["stop"],
            "units": row["quantity"],
            "step": terms["step"],
            "halted": False,
            "gates_clear": True,
            "reconciled": True,
            "protection_ready": True,
            **kwargs,
        }
    )


def fill(qty: int = 40, execution: str = "fill-1", **kwargs: Any) -> Fill:
    return Fill(
        **{
            "at_ms": T + 10,
            "received_ms": T + 15,
            "fill_id": execution,
            "price": ".1",
            "units": qty,
            "fee_usd": 0,
            **kwargs,
        }
    )


def order(i: str) -> Reference:
    return Reference(client_id=claim(i)["client_id"], venue_id="exchange-1")


def terminal(i: str, qty: int = 40, **changes: Any) -> Terminal:
    return Terminal(
        **{
            "at_ms": T + 20,
            "received_ms": T + 22,
            "order": order(i),
            "status": "cancelled",
            "cumulative_units": qty,
            "signed_position": -qty,
            **changes,
        }
    )


def protect(i: str, qty: int = 40, **changes: Any) -> Protection:
    return Protection(
        **{
            "at_ms": T + 20,
            "trade_id": "SIM-" + claim(i)["decision_id"],
            "protection_id": "stop",
            "units": qty,
            "stop": ".108",
            **changes,
        }
    )


def prepare(fence: Fence, i: str) -> None:
    r.bind(fence, i, T)
    r.preflight(fence, i, proof(i), T + 2, sending=False)


def send(fence: Fence, i: str) -> None:
    prepare(fence, i)
    r.preflight(fence, i, proof(i), T + 3, sending=True)


@pytest.fixture
def entry(forven_db: Path) -> tuple[Fence, str]:
    b = proposal()
    f = rollout.install(b, "process-a", T)
    [i] = r.reserve(b, f, T)
    return f, i


def test_partial_timeout_restart_cancel_and_protective_exit(
    entry: tuple[Fence, str],
) -> None:
    f, i = entry
    assert r.inspect(SCOPE)["reserved_usd"] == "0.8"
    send(f, i)
    ref = order(i)
    assert s.apply_fill(f, i, ref, fill())
    s.acknowledge(f, i, ref, T + 16)
    s.unknown(f, i, T + 17, "timeout")
    s.protect(f, i, protect(i))
    state = r.inspect(SCOPE)
    assert state["open_usd"] == "0.32" and state["reserved_usd"] == "0.48"
    assert state["reserved_margin_usd"] == "6.12" and state["open_margin_usd"] == "4.08"
    assert state["uncertain"] == [i]
    with pytest.raises(Conflict, match="quiescence_required"):
        rollout.recover(f, "process-b", T + 18, quiescent=False)
    assert r.inspect(SCOPE)["owner"]["state"] == "management_only"
    f2 = rollout.recover(f, "process-b", T + 19, quiescent=True)
    with pytest.raises(Conflict, match="owner_changed"):
        s.settle(f, i, terminal(i))
    assert not s.apply_fill(f2, i, ref, fill(received_ms=T + 41))
    assert r.inspect(SCOPE)["reserved_usd"] == "0.48"
    s.settle(f2, i, terminal(i))
    s.settle(f2, i, terminal(i, received_ms=T + 44))
    state = r.inspect(SCOPE)
    assert state["open_usd"] == "0.32" and state["reserved_usd"] == "0"
    assert state["open_margin_usd"] == "4.08" and state["reserved_margin_usd"] == "0"
    assert state["positions"][0]["protection_id"] == "stop"
    exit_order = Reference(client_id="stop", venue_id="exit")
    close = fill(40, "exit-1", at_ms=T + 45, received_ms=T + 46, price=".109")
    assert s.reduce(f2, i, exit_order, close)
    assert not s.reduce(f2, i, exit_order, close)
    assert r.inspect(SCOPE)["open_usd"] == "0" and not r.inspect(SCOPE)["positions"]
    receipt = read_model.decision(claim(i)["decision_id"])
    assert [e["kind"] for e in receipt["events"]].count("entry_fill") == 1
    assert [e["kind"] for e in receipt["events"]].count("exit_fill") == 1
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM trades").fetchone()[0] == 0
        assert (
            conn.execute("SELECT count(*) FROM portfolio_positions").fetchone()[0] == 0
        )


@pytest.mark.parametrize(
    "phase",
    ["reserved", "bound", "preparing", "sending", "acknowledged", "partial", "filled"],
)
def test_restart_at_every_point_never_resends(
    entry: tuple[Fence, str], phase: str
) -> None:
    f, i = entry
    if phase == "bound":
        r.bind(f, i, T)
    elif phase == "preparing":
        prepare(f, i)
    elif phase != "reserved":
        send(f, i)
        if phase == "acknowledged":
            s.acknowledge(f, i, order(i), T + 9)
        elif phase in {"partial", "filled"}:
            s.apply_fill(f, i, order(i), fill(40 if phase == "partial" else 100))
    f2 = rollout.recover(f, "restarted", T + 1200, quiescent=True)
    state = r.inspect(SCOPE)
    row = claim(i)
    if phase in r.UNSENT:
        assert (
            row["state"] == "expired"
            and state["reserved_usd"] == "0"
            and not state["positions"]
        )
    else:
        assert row["state"] == ("filled" if phase == "filled" else "unknown")
        assert Decimal(state["open_usd"]) + Decimal(state["reserved_usd"]) == Decimal(
            ".8"
        )
        assert row["trade_id"] and state["positions"]
    v = RecordingVenue(TimeoutError())
    for fence in (f, f2):
        with pytest.raises(Conflict):
            dispatch(fence, i, v, lambda: proof(i), lambda: T + 1230)
    assert v.calls == []


def test_bind_rollback_leaves_exactly_one_retryable_unsent_claim(
    entry: tuple[Fence, str],
) -> None:
    f, i = entry
    with db.get_db() as conn:
        conn.execute("""CREATE TRIGGER block_registration BEFORE INSERT ON portfolio_rehearsal_positions
                        BEGIN SELECT RAISE(ABORT,'fault'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        r.bind(f, i, T)
    assert claim(i)["state"] == "reserved" and r.inspect(SCOPE)["reserved_usd"] == "0.8"
    with db.get_db() as conn:
        assert (
            conn.execute("SELECT count(*) FROM portfolio_rehearsal_trades").fetchone()[
                0
            ]
            == 0
        )
        conn.execute("DROP TRIGGER block_registration")
    assert r.bind(f, i, T) == r.bind(f, i, T)


def test_racing_budgets_and_duplicate_dispatch(forven_db: Path) -> None:
    a = proposal()
    b = proposal(run_id="another")
    f = rollout.install(a, "process-a", T)
    start = Barrier(2)

    def try_reserve(request: Batch) -> str:
        start.wait(timeout=5)
        try:
            return r.reserve(request, f, T)[0]
        except Conflict as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(try_reserve, [a, b]))
    assert sorted(results) == sorted([a.intents[0].intent_id, "generation_changed"])
    i = a.intents[0].intent_id
    r.bind(f, i, T)
    venue = RecordingVenue(TimeoutError())

    def try_send(_: int) -> str:
        start.wait(timeout=5)
        try:
            return dispatch(f, i, venue, lambda: proof(i), lambda: T + 5)
        except Conflict as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(try_send, [0, 1]))
    assert results.count("unknown") == 1
    assert [call[0] for call in venue.calls] == ["leverage", "order"]
    assert r.inspect(SCOPE)["reserved_usd"] == "0.8"


@pytest.mark.parametrize(
    "mutation",
    [
        {"metadata_revision": "v2"},
        {"generation": 50},
        {"limit": ".099"},
        {"units": 101},
        {"step": ".1"},
        {"stop": ".11"},
        {"as_of_ms": T - 1},
        {"halted": True},
        {"gates_clear": False},
        {"reconciled": False},
        {"protection_ready": False},
        {"policy_revision": "other"},
        {"mark": ".111"},
        {"asset": "ETH"},
        {
            "quote": Quote(
                at_ms=T - 1,
                received_ms=T,
                bid=".1",
                ask=".101",
                bid_units=1000,
                ask_units=1000,
            )
        },
        {
            "quote": Quote(
                at_ms=T + 1,
                received_ms=T + 3,
                bid=".1",
                ask=".101",
                bid_units=1000,
                ask_units=1000,
            )
        },
        {
            "quote": Quote(
                at_ms=T + 1,
                received_ms=T + 2,
                bid=".1",
                ask=".101",
                bid_units=0,
                ask_units=1000,
            )
        },
        {
            "quote": Quote(
                at_ms=T + 1,
                received_ms=T + 2,
                bid=".1",
                ask=".1",
                bid_units=100,
                ask_units=1000,
            )
        },
        {
            "quote": Quote(
                at_ms=T + 1,
                received_ms=T + 2,
                bid=".099",
                ask=".1",
                bid_units=100,
                ask_units=1000,
            )
        },
        {
            "quote": Quote(
                at_ms=T + 1,
                received_ms=T + 2,
                bid=".1",
                ask=".109",
                bid_units=100,
                ask_units=1000,
            )
        },
        {"snapshot_id": "other"},
        {"intent_digest": "other"},
    ],
)
@pytest.mark.parametrize("stage", [0, 1])
def test_invalid_or_changed_proof_makes_no_order_and_releases_only_unsent(
    entry: tuple[Fence, str],
    mutation: dict,
    stage: int,
) -> None:
    f, i = entry
    venue = RecordingVenue(TimeoutError())
    evidence = iter([{}] * stage + [mutation])
    with pytest.raises(Conflict):
        dispatch(f, i, venue, lambda: proof(i, **next(evidence)), lambda: T + 5)
    assert [c[0] for c in venue.calls] == ["leverage"] * stage
    assert r.inspect(SCOPE)["reserved_usd"] == "0" and not r.inspect(SCOPE)["positions"]


@pytest.mark.parametrize(
    "change",
    [
        {"cumulative_units": 0},
        {"signed_position": 0},
        {"status": "refused"},
        {"order": Reference(client_id="someone", venue_id="exchange-1")},
    ],
)
def test_inconsistent_terminal_evidence_never_frees_capacity(
    entry: tuple[Fence, str], change: dict
) -> None:
    f, i = entry
    send(f, i)
    s.apply_fill(f, i, order(i), fill())
    with pytest.raises(Conflict):
        s.settle(f, i, terminal(i, **change))
    assert (
        r.inspect(SCOPE)["reserved_usd"] == "0.48"
        and r.inspect(SCOPE)["owner"]["incident"]
    )


def test_missing_order_id_or_absent_from_book_cannot_prove_cancellation(
    entry: tuple[Fence, str],
) -> None:
    f, i = entry
    v = RecordingVenue(Receipt(order=None))
    assert dispatch(f, i, v, lambda: proof(i), lambda: T + 5) == "unknown"
    with pytest.raises(Conflict, match="send_possible"):
        s.release(f, i, T + 1200, "not_in_book", version=claim(i)["version"])
    assert r.inspect(SCOPE)["reserved_usd"] == "0.8"
    s.settle(f, i, terminal(i, 0, status="refused"))
    assert not r.inspect(SCOPE)["positions"] and r.inspect(SCOPE)["reserved_usd"] == "0"


@pytest.mark.parametrize(
    "qty,price,expected",
    [(101, ".1", "overfill"), (100, ".099", "fill_outside_bounds")],
)
def test_unexpected_execution_is_visible_under_management_only(
    entry: tuple[Fence, str],
    qty: int,
    price: str,
    expected: str,
) -> None:
    f, i = entry
    send(f, i)
    s.apply_fill(f, i, order(i), fill(qty, price=price))
    state = r.inspect(SCOPE)
    assert state["owner"]["incident"] == expected and state["positions"][0][
        "units"
    ] == str(qty)
    assert Decimal(state["open_usd"]) > Decimal(".8")
    with pytest.raises(Conflict, match="event_identity_conflict"):
        s.apply_fill(f, i, order(i), fill(10))
    assert r.inspect(SCOPE)["open_usd"] == state["open_usd"]


def test_delayed_fill_after_release_reinstates_the_exposure(
    entry: tuple[Fence, str],
) -> None:
    f, i = entry
    send(f, i)
    s.settle(f, i, terminal(i, 0))
    assert not r.inspect(SCOPE)["positions"]
    s.apply_fill(f, i, order(i), fill(received_ms=T + 35))
    state = r.inspect(SCOPE)
    assert state["owner"]["incident"] == "late_fill"
    assert state["reserved_usd"] == "0.48" and state["open_usd"] == "0.32"
    assert len(state["positions"]) == 1


def next_batch(original: Batch, revision: str = "r2", **changes: Any) -> Batch:
    generation = r.inspect(SCOPE)["owner"]["generation"] + 1
    return original.model_copy(
        update={
            "snapshot": account(generation=generation, as_of_ms=T + 40, **changes),
            "policy": original.policy.model_copy(update={"revision": revision}),
        }
    )


def test_review_dedup_staleness_and_business_key_across_revisions(
    entry: tuple[Fence, str],
) -> None:
    f, i = entry
    old = proposal()
    assert r.reserve(old, f, T) == (i,)
    with pytest.raises(Conflict, match="pending_claims"):
        rollout.review(f, next_batch(old), T + 41)
    s.release(f, i, T + 20, "operator_cancelled", version=1)
    new = next_batch(old)
    preview = rollout.review(f, new, T + 41)
    confirmation = "CONFIRM SIMULATION " + preview.review_id
    with pytest.raises(Conflict, match="confirmation_required"):
        rollout.apply(preview, new, "request-1", "", T + 42)
    with pytest.raises(Conflict, match="preview_stale"):
        rollout.apply(preview, new, "request-1", confirmation, T + 1001)
    result = rollout.apply(preview, new, "request-1", confirmation, T + 42)
    assert result["revision"] == "r2" and result["state"] == "rehearsal"
    assert rollout.apply(preview, new, "request-1", confirmation, T + 5000) == result
    with pytest.raises(Conflict, match="request_changed"):
        rollout.apply(preview, old, "request-1", confirmation, T + 43)
    with pytest.raises(Conflict, match="policy_changed"):
        r.reserve(old, f, T + 50)
    with pytest.raises(Conflict, match="intent_already_claimed"):
        r.reserve(new, f, T + 50)
    assert len(r.inspect(SCOPE)["claims"]) == 1


def test_review_invalidated_by_incident_or_other_owner_action(
    entry: tuple[Fence, str],
) -> None:
    f, _ = entry
    target = next_batch(proposal())
    preview = rollout.review(f, target, T + 41, rollback=True)
    rollout.hold(f, T + 42)
    with pytest.raises(Conflict, match="preview_stale"):
        rollout.apply(
            preview, target, "id", "CONFIRM SIMULATION " + preview.review_id, T + 43
        )
    assert r.inspect(SCOPE)["owner"]["revision"] == "r1"


def test_rollback_keeps_unknown_remainder_and_requires_accurate_survivors(
    entry: tuple[Fence, str],
) -> None:
    f, i = entry
    v = RecordingVenue(Receipt(order=order(i), fills=(fill(),), protection=protect(i)))
    clock = iter([T, T + 2, T + 4, T + 23])
    assert dispatch(f, i, v, lambda: proof(i), lambda: next(clock)) == "unknown"
    old = proposal()
    target = next_batch(old, reconciled=False)
    preview = rollout.review(f, target, T + 41, rollback=True)
    state = rollout.apply(
        preview, target, "rollback-1", "CONFIRM SIMULATION " + preview.review_id, T + 42
    )
    assert state["state"] == "management_only"
    assert (
        r.inspect(SCOPE)["reserved_usd"] == "0.48"
        and r.inspect(SCOPE)["open_usd"] == "0.32"
    )
    assert r.inspect(SCOPE)["positions"][0]["protection_id"] == "stop"
    with pytest.raises(Conflict, match="pending_claims"):
        rollout.review(f, next_batch(old, "r3"), T + 43)
    s.settle(f, i, terminal(i, received_ms=T + 46))
    with pytest.raises(Conflict, match="position_mismatch"):
        rollout.review(f, next_batch(old, "r3"), T + 48)
    leg = Exposure(
        key="key",
        trade_id=claim(i)["trade_id"],
        strategy_id="A23",
        asset="DOGE",
        side="short",
        family="pullback",
        cluster="alts",
        stage="probation",
        units=40,
        entry=".1",
        stop=".108",
        margin_usd="4.08",
        remaining_cost_usd=0,
        protected=True,
    )
    verified = next_batch(
        old,
        "r3",
        exposures=(leg,),
        positions=(VenuePosition(asset="DOGE", signed_units=-40),),
    )
    reviewed = rollout.review(f, verified, T + 49)
    result = rollout.apply(
        reviewed, verified, "after", "CONFIRM SIMULATION " + reviewed.review_id, T + 50
    )
    assert (
        result["state"] == "rehearsal"
        and result["generation"] == verified.snapshot.generation
    )
    with db.get_db() as conn:
        assert [
            tuple(row)
            for row in conn.execute(
                "SELECT revision,parent_revision,action FROM portfolio_policies ORDER BY rowid"
            )
        ] == [("r1", None, "install"), ("r2", "r1", "rollback"), ("r3", "r2", "revise")]


def test_mainnet_rejection_expiry_and_broken_registration(
    entry: tuple[Fence, str],
) -> None:
    f, i = entry
    with pytest.raises(Conflict, match="rehearsal_scope_required"):
        r.inspect(SCOPE.model_copy(update={"network": "mainnet"}))
    with pytest.raises(Conflict, match="rehearsal_scope_required"):
        rollout.install(batch(), "owner", T)
    with pytest.raises(Conflict, match="owner_exists"):
        rollout.install(proposal(), "owner", T)
    with pytest.raises(Conflict, match="recording_venue_required"):
        dispatch(f, i, object(), lambda: proof(i), lambda: T)
    r.bind(f, i, T)
    with db.get_db() as conn:
        conn.execute("DELETE FROM portfolio_rehearsal_positions")
    v = RecordingVenue(TimeoutError())
    with pytest.raises(Conflict, match="registration_missing"):
        dispatch(f, i, v, lambda: proof(i), lambda: T + 5)
    assert not v.calls


def test_missing_protection_and_partial_exit_preserve_unknown_remainder(
    entry: tuple[Fence, str],
) -> None:
    f, i = entry
    send(f, i)
    s.apply_fill(f, i, order(i), fill())
    s.unprotected(f, i, T + 20)
    assert r.inspect(SCOPE)["owner"]["incident"] == "protection_missing"
    s.reduce(
        f,
        i,
        Reference(client_id="stop", venue_id="exit"),
        fill(10, "exit", at_ms=T + 23, received_ms=T + 24),
    )
    state = r.inspect(SCOPE)
    assert state["open_usd"] == "0.24" and state["reserved_usd"] == "0.48"
    with pytest.raises(Conflict, match="protection_mismatch"):
        s.protect(f, i, protect(i, 40))
    s.protect(f, i, protect(i, 30, at_ms=T + 25))


def test_distinct_signals_race_for_the_same_wallet(forven_db: Path) -> None:
    sig1 = proposal().intents[0]
    sig2 = proposal("A31").intents[0]
    from forven.portfolio.models import Member

    members = ("A23", "A31")
    attempts = [
        batch(
            signal,
            policy=policy(total_usd=1),
            mode="rehearsal",
            expected=members,
            members=tuple(
                Member(
                    strategy_id=k,
                    outcome="candidates" if k == signal.strategy_id else "no_signal",
                )
                for k in members
            ),
        )
        for signal in (sig1, sig2)
    ]
    f = rollout.install(attempts[0], "owner", T)
    start = Barrier(2)

    def reserve(request: Batch) -> int:
        start.wait(timeout=5)
        try:
            return len(r.reserve(request, f, T))
        except Conflict:
            return 0

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(reserve, attempts)) == 1
    assert r.inspect(SCOPE)["reserved_usd"] == "0.8"


def test_sibling_needs_settlement_and_verified_protection(forven_db: Path) -> None:
    plan = rehearsal().frames[0].batch.model_copy(update={"mode": "rehearsal"})
    f = rollout.install(plan, "owner", T)
    proposals = r.reserve(plan, f, T)
    first, second = sorted(
        proposals, key=lambda i: json.loads(claim(i)["terms"])["asset"]
    )
    send(f, first)
    s.apply_fill(f, first, order(first), fill(125, price=".1"))
    r.bind(f, second, T + 10)
    with pytest.raises(Conflict, match="outstanding_order"):
        r.preflight(f, second, proof(second, as_of_ms=T + 15), T + 15, sending=False)
    s.protect(f, first, protect(first, 125, stop=".105"))
    r.preflight(f, second, proof(second, as_of_ms=T + 22), T + 23, sending=False)
    with pytest.raises(Conflict, match="decision_expired"):
        r.preflight(f, second, proof(second, as_of_ms=T + 24), T + 2000, sending=True)


def test_tampered_decision_cannot_be_displayed_as_original(
    entry: tuple[Fence, str],
) -> None:
    _, i = entry
    decision = claim(i)["decision_id"]
    with db.get_db() as conn:
        conn.execute(
            "UPDATE portfolio_decisions SET payload=json_set(payload,'$.risk_usd','0')"
        )
    with pytest.raises(Conflict, match="decision_changed"):
        read_model.decision(decision)


@pytest.mark.parametrize(
    "phase", ["bound", "preparing", "sending", "response", "during_fill", "partial"]
)
def test_abrupt_process_death_preserves_durable_boundary(
    entry: tuple[Fence, str],
    forven_db: Path,
    phase: str,
) -> None:
    """Exercise real SQLite recovery, bypassing Python cleanup and context manager exits."""
    import os
    import subprocess
    import sys

    f, i = entry
    script = """
import os,sys
from forven import db
from tests.test_portfolio_reservations import T,r,s,proof,order,fill
f,i,phase = r.Fence.model_validate_json(sys.argv[1]),sys.argv[2],sys.argv[3]
assert str(db.FORVEN_DB) == sys.argv[4]
def crash(at):
    if phase == at:
        os._exit(71)
r.bind(f,i,T)
crash("bound")
r.preflight(f,i,proof(i),T+2,sending=False)
crash("preparing")
r.preflight(f,i,proof(i),T+3,sending=True)
crash("sending")
receipt = order(i)
crash("response")
s.acknowledge(f,i,receipt,T+5)
if phase == "during_fill":
    s._save = lambda *a,**k: os._exit(71)
s.apply_fill(f,i,receipt,fill())
crash("partial")
"""
    child = subprocess.run(
        [sys.executable, "-c", script, f.model_dump_json(), i, phase, str(forven_db)],
        timeout=30,
        capture_output=True,
        env={**os.environ, "FORVEN_HOME": str(forven_db.parent)},
    )
    assert child.returncode == 71, child.stderr.decode()
    f2 = rollout.recover(f, "replacement", T + 2000, quiescent=True)
    state = r.inspect(SCOPE)
    assert state["uncertain"] == ([] if phase in r.UNSENT else [i])
    assert state["reserved_usd"] == (
        "0" if phase in r.UNSENT else "0.48" if phase == "partial" else "0.8"
    )
    assert state["open_usd"] == ("0.32" if phase == "partial" else "0")
    assert rollout.expire(f2, T + 5000) == 0
    if phase in {"partial", "during_fill"}:
        assert s.apply_fill(f2, i, order(i), fill(received_ms=T + 5001)) == (
            phase == "during_fill"
        )
        assert r.inspect(SCOPE)["open_usd"] == "0.32"


def test_preflight_expires_or_stops_when_ledger_is_corrupt(
    entry: tuple[Fence, str],
) -> None:
    f, i = entry
    r.bind(f, i, T)
    assert not rollout.expire(f, T + 15)
    with db.get_db() as conn:
        conn.execute("UPDATE portfolio_reservations SET quantity='200'")
    with pytest.raises(Conflict, match="reservation_changed"):
        r.preflight(f, i, proof(i), T + 2, sending=False)
    assert rollout.expire(f, T + 1000) == 1
    assert r.inspect(SCOPE)["reserved_usd"] == "0" and claim(i)["state"] == "expired"


def external_order(source: str) -> tuple[Batch, Grant]:
    base = proposal()
    signal = base.intents[0].model_copy(
        update={
            "source": source,
            "request_id": "request-1",
            "full_units": Decimal(100),
            "stage": "graduated",
            "stage_fraction": Decimal(1),
        }
    )
    plan = batch(signal, policy=base.policy, mode="rehearsal")
    [decision] = allocate(plan)
    assert decision.approved_units == 100
    mandate = (
        Mandate(
            revision="budget-1",
            strategy_id=signal.strategy_id,
            assets=("DOGE",),
            sides=("short",),
            max_notional_usd="10.2",
            capital_usd="10.20",
            max_leverage=1,
            max_order_usd="10.20",
            expires_ms=T + 100,
        )
        if source == "bot"
        else None
    )
    return plan, Grant(
        source=source,
        scope=SCOPE,
        request_id=signal.request_id,
        decision_id=decision.decision_id,
        approved_ms=T,
        expires_ms=T + 150,
        confirmed=True,
        mandate=mandate,
    )


@pytest.mark.parametrize("source", ["manual", "bot"])
def test_external_review_required_and_bound_to_owner_and_request(
    forven_db: Path, source: str
) -> None:
    plan, grant = external_order(source)
    owner = rollout.install(plan, "worker", T)
    for wrong in (
        (),
        (grant, grant),
        (grant.model_copy(update={"confirmed": False}),),
        (
            grant.model_copy(
                update={"scope": SCOPE.model_copy(update={"wallet": "other"})}
            ),
        ),
        (grant.model_copy(update={"decision_id": "old"}),),
        (grant.model_copy(update={"request_id": "different"}),),
        (grant.model_copy(update={"expires_ms": T}),),
        (grant.model_copy(update={"approved_ms": T + 1}),),
    ):
        with pytest.raises(Conflict):
            r.reserve(plan, owner, T, grants=wrong)
        assert not r.inspect(SCOPE)["claims"]
    with pytest.raises(Conflict, match="roster_changed"):
        r.reserve(proposal(), owner, T)
    [i] = r.reserve(plan, owner, T, grants=(grant,))
    assert r.reserve(plan, owner, T + 1, grants=(grant,)) == (i,)
    assert claim(i)["expires_ms"] == T + (100 if grant.mandate else 150)
    with pytest.raises(Conflict, match="event_identity_conflict"):
        r.reserve(
            plan,
            owner,
            T + 1,
            grants=(grant.model_copy(update={"expires_ms": T + 151}),),
        )
    venue = RecordingVenue(TimeoutError())
    assert (
        dispatch(
            owner, i, venue, lambda: proof(i, grant_digest=grant.digest), lambda: T + 7
        )
        == "unknown"
    )
    assert [step for step, _ in venue.calls] == ["leverage", "order"]
    assert venue.calls[-1][1]["units"] == "100"
    with pytest.raises(Conflict):
        dispatch(
            owner, i, venue, lambda: proof(i, grant_digest=grant.digest), lambda: T + 8
        )
    assert len(venue.calls) == 2 and r.inspect(SCOPE)["reserved_usd"] == "0.8"


@pytest.mark.parametrize("source", ["manual", "bot"])
@pytest.mark.parametrize("phase", ["prepare", "send", "expired"])
def test_revocation_before_venue_effects(
    forven_db: Path, source: str, phase: str
) -> None:
    plan, grant = external_order(source)
    owner = rollout.install(plan, "worker", T)
    [i] = r.reserve(plan, owner, T, grants=(grant,))
    evidence = iter(
        (
            None if phase == "prepare" else grant.digest,
            grant.digest if phase == "expired" else None,
        )
    )
    clock = iter((T, T + 5, T + 150 if phase == "expired" else T + 6, T + 151))
    venue = RecordingVenue(TimeoutError())
    with pytest.raises(Conflict, match="evidence_changed|decision_expired"):
        dispatch(
            owner,
            i,
            venue,
            lambda: proof(i, grant_digest=next(evidence)),
            lambda: next(clock),
        )
    assert [step for step, _ in venue.calls] == (
        [] if phase == "prepare" else ["leverage"]
    )
    assert r.inspect(SCOPE)["reserved_usd"] == "0"


@pytest.mark.parametrize(
    "changes",
    [
        {"strategy_id": "different"},
        {"assets": ("BTC",)},
        {"sides": ("long",)},
        {"max_order_usd": "10.19"},
        {"max_notional_usd": "10.19"},
        {"capital_usd": "10.19"},
        {"expires_ms": T},
        {"max_leverage": ".5"},
    ],
)
def test_bot_ceiling_uses_upper_price_before_reserving(
    forven_db: Path, changes: dict
) -> None:
    plan, grant = external_order("bot")
    owner = rollout.install(plan, "worker", T)
    assert grant.mandate is not None
    invalid = grant.model_copy(
        update={"mandate": grant.mandate.model_copy(update=changes)}
    )
    with pytest.raises(Conflict, match="mandate_invalid|mandate_budget"):
        r.reserve(plan, owner, T, grants=(invalid,))
    assert not r.inspect(SCOPE)["claims"]


def test_manual_improved_limit_still_needs_new_confirmation(forven_db: Path) -> None:
    plan, grant = external_order("manual")
    owner = rollout.install(plan, "worker", T)
    [i] = r.reserve(plan, owner, T, grants=(grant,))
    r.bind(owner, i, T)
    with pytest.raises(Conflict, match="payload_changed"):
        r.preflight(
            owner,
            i,
            proof(i, limit=".101", mark=".101", grant_digest=grant.digest),
            T + 5,
            sending=False,
        )
