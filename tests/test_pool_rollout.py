"""R8.16, P7.03, P8.01 and P9.01. Only recorder authority in scratch SQLite."""

from decimal import Decimal as D
from typing import Any

import pytest
from pydantic import ValidationError

from forven.live_pool import admit
from forven.portfolio import ownership as own
from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_rollout as roll
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.pool_orders import begin_send, reserve
from forven.portfolio.pool_paper import DAY
from tests.pool_book import book
from tests.pool_fixtures import make_batch
from tests.pool_order_fixtures import session
from tests.pool_release import (
    ACTOR,
    approved,
    control,
    evidence,
    handoff,
    proposal,
    switch,
)
from tests.test_pool_exits import opened
from tests.test_pool_lifecycle import _cycle


@pytest.mark.parametrize(
    "change",
    [
        {"fit": {}},
        {"audit": {}},
        {"engineering": False},
        {"economic": False},
        {"controls": {}},
        {"reviewed_by": ACTOR},
        {"prospective": False},
        {"preregistered": False},
        {"isolated_restore": False},
        {"eligible_signals": ("one",) * 32},
        {"recovery": False},
        {"missed_stops": 1},
        {"coverage": False},
        {"operator_ui": False},
        {"duplicates": 1},
        {"unexplained": 1},
        {"unauthorized": 1},
        {"mismatches": 1},
        {"restored": "wrong"},
        {"monitored_ms": 7 * DAY - 1},
        {"rollback_compatible": False},
        {"expires_ms": T - 100},
    ],
)
def test_evidence_required_without_fallback(change: dict[str, Any]) -> None:
    b, s = make_batch(stage="select", cap=".01")
    c, w, a = book(b, s)
    p = proposal(w, b, s, a)
    with pytest.raises(Conflict, match="release_evidence"):
        switch(c, w, b, p, proof=evidence(p).model_copy(update=change))
    assert not roll.active(c, w.account)
    assert own.authorize(c, w, T)["state"] == "paused"
    with pytest.raises(Conflict, match="resume"):
        control(c, w, b, "resume", T)


def test_pilot_scope_confirmation_and_recheck() -> None:
    b, s = make_batch(stage="select", cap=".01")
    c, w, a = book(b, s)
    with pytest.raises(ValidationError):
        proposal(w, b, s, a, stress_fraction=".01000001")
    p = proposal(w, b, s, a)
    h = handoff(c, w, b)
    proof = evidence(p)
    command = approved(c, w, "arm", p.key, (p, proof, h), T - 100)
    with pytest.raises(Conflict, match="confirmation"):
        roll.arm(
            c,
            w,
            command.model_copy(update={"confirmation": "none"}),
            p,
            proof,
            h,
            ACTOR,
            T - 100,
        )
    with pytest.raises(Conflict):
        roll.arm(c, w, command, p, proof, h, "other", T - 100)
    receipt = roll.arm(c, w, command, p, proof, h, ACTOR, T - 100)
    assert roll.arm(c, w, command, p, proof, h, ACTOR, T - 100) == receipt
    assert own.authorize(c, w, T - 100)["state"] == "paused"
    with pytest.raises(Conflict, match="recheck"):
        control(c, w, b, "resume", T - 100)
    control(c, w, b, "resume", T - 99)
    with pytest.raises(Conflict, match="mandate_expired"):
        own.authorize(c, w, T + DAY, effect="open")
    own.authorize(c, w, T + DAY, effect="exit")


@pytest.mark.parametrize(
    "field,value",
    [
        ("build", "wrong"),
        ("snapshot", "older"),
        ("checkpoint", "another"),
        ("cost_bps", D("30.0001")),
        ("routes_certified", False),
        ("authority_current", False),
        ("release", "unknown"),
        ("recovery_available", False),
    ],
)
def test_recheck_before_actual_effect(field: str, value: Any) -> None:
    x = session()
    reservation = x.reserve()
    check = x.boundary()
    broken = check.model_copy(
        update={"runtime": check.runtime.model_copy(update={field: value})}
    )
    with pytest.raises(Conflict):
        begin_send(x.c, x.w, reservation, broken, T, batch=x.b, settings=x.s)
    assert not x.venue.sent


def test_account_and_tighter_floors_cannot_be_forged() -> None:
    for fields in [
        {"equity_usd": D(4200)},
        {"drawdown_floor_usd": D(0)},
        {"high_water_usd": D(3999)},
    ]:
        x = session()
        x.b = x.b.model_copy(
            update={"snapshot": x.b.snapshot.model_copy(update=fields)}
        )
        with pytest.raises(Conflict, match="account_mark"):
            reserve(x.c, x.w, x.b, x.s, x.boundary(), T, expected=admit(x.b, x.s))


def test_withdrawal_revokes_pending_entry_not_authorized_reductions() -> None:
    x = session()
    r = x.reserve()
    control(x.c, x.w, x.b, "disarm", T)
    with pytest.raises(Conflict):
        begin_send(x.c, x.w, r, x.boundary(), T, batch=x.b, settings=x.s)
    assert not roll.active(x.c, x.w.account)
    own.authorize(x.c, x.w, T, effect="exit")
    own.authorize(x.c, x.w, T, effect="protect")
    with pytest.raises(Conflict):
        own.authorize(x.c, x.w, T, effect="open")


def test_switch_requires_matching_snapshots_and_no_ambiguity() -> None:
    x = session()
    c, w, b = x.c, x.w, x.b
    h = handoff(c, w, b, T)
    roll.quiescent(c, w, h, T)
    for field, value in [
        ("at_ms", T - 1),
        ("positions", {}),
        ("orders", ("unknown",)),
        ("history_verified", False),
        ("cursor", "fill"),
        ("carry", ("carry",)),
    ]:
        with pytest.raises(Conflict):
            roll.quiescent(
                c,
                w,
                h.model_copy(update={"last": h.last.model_copy(update={field: value})}),
                T,
            )
    x.reserve()
    with pytest.raises(Conflict, match="unsettled"):
        roll.quiescent(c, w, h, T)
    x.send(outcomes=("lost",))
    with pytest.raises(Conflict):
        roll.quiescent(c, w, h, T)


@pytest.mark.parametrize("second", ["long", "short"])
def test_same_owner_keeps_legs_and_different_owner_must_wait(second: str) -> None:
    x = opened(second)
    c, w, b = x.c, x.w, x.b
    control(c, w, b, "pause", T + 10)
    h = handoff(c, w, b, T + 61000)
    roll.quiescent(c, w, h, T + 61000)
    with pytest.raises(Conflict, match="quiescent"):
        roll.quiescent(c, w, h.model_copy(update={"changing_owner": True}), T + 61000)
    old = roll.active(c, w.account)
    with pytest.raises(Conflict):
        own.fence(c, w, T + 61000, stopped=True, new_owner=True)
    next_writer = own.fence(c, w, T + 61000, stopped=True)
    with pytest.raises(Conflict, match="owner_changed"):
        own.authorize(c, w, T + 61000, effect="exit")
    p = old.model_copy(
        update={
            "change": "renew",
            "previous": old.key,
            "epoch": next_writer.epoch,
            "start_ms": T + 121001,
        }
    )
    switch(c, next_writer, b, p, T + 121001)
    assert own.authorize(c, next_writer, T + 121001)["state"] == "paused"
    assert handoff(c, next_writer, b, T + 121001).last.book == h.last.book
    assert handoff(c, next_writer, b, T + 121001).last.protection == h.last.protection


def test_drift_latches_and_halt_cannot_be_silently_downgraded() -> None:
    x = session()
    c, w, b = x.c, x.w, x.b
    normal = x.boundary().runtime
    assert roll.supervise(c, w, T, normal.model_copy(update={"cost_bps": D(31)})) == (
        "cost_drift",
    )
    assert not roll.supervise(c, w, T + 1, normal)
    assert own.authorize(c, w, T + 1)["state"] == "reduce_only"
    with pytest.raises(Conflict):
        control(c, w, b, "resume", T + 1)
    control(c, w, b, "halt", T + 2)
    with pytest.raises(Conflict, match="recovery"):
        control(c, w, b, "pause", T + 3)
    with pytest.raises(Conflict, match="halted"):
        own.authorize(c, w, T + 3, effect="exit")
    control(c, w, b, "recover", T + 4)
    assert own.authorize(c, w, T + 5)["state"] == "paused"
    control(c, w, b, "resume", T + 5)


def test_ten_cycles_permit_review_only_then_explicit_rollback() -> None:
    x = session()
    c, w, b = x.c, x.w, x.b
    p = roll.active(c, w.account)
    for n in range(1, 10):
        life.settle(c, w, "S1", _cycle(x.access["S1"], n, dollars=".10"), T + n)
    control(c, w, b, "pause", T + 10)
    q = p.model_copy(
        update={
            "change": "limits",
            "previous": p.key,
            "max_loss_usd": D("35"),
            "start_ms": T + 20,
        }
    )
    with pytest.raises(Conflict, match="expansion"):
        switch(c, w, b, q, T + 20)
    life.settle(c, w, "S1", _cycle(x.access["S1"], 10, dollars=".1"), T + 20)
    assert roll.cycles(c, p, T + 20) == 10 and roll.active(c, w.account) == p
    with pytest.raises(Conflict, match="expansion"):
        switch(c, w, b, q.model_copy(update={"build": "different"}), T + 21)
    switch(c, w, b, q, T + 22)
    assert roll.active(c, w.account) == q
    assert own.authorize(c, w, T + 22)["state"] == "paused"
    old = p.model_copy(
        update={
            "change": "rollback",
            "previous": q.key,
            "restore": p.key,
            "start_ms": T + 23,
        }
    )
    with pytest.raises(Conflict, match="rollback"):
        switch(c, w, b, old.model_copy(update={"max_loss_usd": D("41")}), T + 23)
    switch(c, w, b, old, T + 23)
    assert roll.active(c, w.account) == old
    assert life.get(c, w.account, "S1").total_usd == D(1)


def test_reservation_release_is_durable_and_does_not_alter_the_authorized_tier() -> (
    None
):
    from forven.portfolio.models import identity
    from forven.portfolio.pool_example import preference
    from forven.portfolio.pool_orders import evaluate, preference_for

    x = session(signals=(("S1", "BTC", "long"), ("slow", "BTC", "long")))
    c, w, b = x.c, x.w, x.b
    initial = roll.active(c, w.account)
    for n in range(1, 11):
        life.settle(c, w, "S1", _cycle(x.access["S1"], n, dollars=".1"), T + n)
    control(c, w, b, "pause", T + 11)
    r = preference(".12").model_copy(
        update={"starts_ms": T + 24, "expires_ms": T + 500}
    )
    q = initial.model_copy(
        update={
            "reservation": r,
            "change": "reservation",
            "previous": initial.key,
            "start_ms": T + 20,
        }
    )
    with pytest.raises(Conflict, match="evidence"):
        switch(c, w, b, q, T + 20)
    proof = evidence(q, T + 20)
    switch(
        c,
        w,
        b,
        q,
        T + 20,
        proof=proof.model_copy(
            update={"reservation_review": identity(proof.study, r.key, "review_only")}
        ),
    )
    generation = control(c, w, b, "resume", T + 22).generation
    signals = tuple(
        i.model_copy(update={"bar_ms": T + 12, "cutoff_ms": T + 12, "known_ms": T + 22})
        for i in b.intents
    )
    x.b = b.model_copy(
        update={
            "intents": signals,
            "snapshot": b.snapshot.model_copy(
                update={"generation": generation, "as_of_ms": T + 30}
            ),
        }
    )
    x.s = x.s.model_copy(
        update={
            "requests": {
                i.intent_id: x.s.requests[old.intent_id]
                for i, old in zip(signals, b.intents, strict=True)
            }
        }
    )
    decisions = evaluate(c, w.account, x.b, x.s)
    assert any(
        d.strategy == "slow" and d.status == "accepted" and d.reservation == r.key
        for d in decisions
    ), [d.reasons for d in decisions]
    reservation = reserve(
        c, w, x.b, x.s, x.boundary(T + 30), T + 30, expected=decisions
    )
    assert c.execute("SELECT count(*) FROM pool_hold_releases").fetchone()[0] == 1
    assert evaluate(c, w.account, x.b, x.s) == decisions
    c.commit()
    c.execute("BEGIN IMMEDIATE")
    assert not preference_for(
        c, w.account, x.b.model_copy(update={"deadline_ms": T + 250}), x.s
    )
    boundary = x.boundary(T + 31)
    assert begin_send(c, w, reservation, boundary, T + 31, batch=x.b, settings=x.s)
