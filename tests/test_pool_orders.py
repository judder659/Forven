"""Fault injections at the account lock, send, readback, cancellation and recovery."""

from decimal import Decimal as D

import pytest

from forven.live_pool import admit
from forven.portfolio import pool_protection as guard
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.ownership import authorize, fence, pending
from forven.portfolio.pool_ledger import legs, signed
from forven.portfolio.pool_orders import acknowledge, begin_send, order, reserve, unsent
from forven.portfolio.pool_settle import fill, terminal
from tests.pool_order_fixtures import session


@pytest.mark.parametrize(
    "field,value",
    [
        ("units", D(".00031")),
        ("limit", D("100501")),
        ("side", "sell"),
        ("scope", "different"),
        ("stop", D(95001)),
        ("leverage", D(3)),
        ("reduce_only", True),
        ("signer", "foreign"),
        ("epoch", 99),
    ],
)
def test_final_wire_cannot_change(field: str, value: object) -> None:
    x = session()
    r = x.reserve()
    wire = r.wires[0].model_copy(update={field: value})
    with pytest.raises(Conflict):
        begin_send(
            x.c,
            x.w,
            r.model_copy(update={"wires": (wire,)}),
            x.boundary(),
            T,
            batch=x.b,
            settings=x.s,
        )
    assert not x.venue.sent and not order(x.c, x.w.account, wire.intent)["sent_ms"]


@pytest.mark.parametrize(
    "change",
    [
        {"no_gaps": False},
        {"heartbeat_ms": T - 60000},
        {"nonce_ms": T - 1001},
        {"decisions": {}},
        {"positions": {"BTC": D(".001")}},
        {"cross_leverage": {"BTC": 3}},
        {"scope": "wrong"},
        {"quotes": {}},
        {"feed_ok": False},
        {"no_foreign_orders": False},
        {"reserve_for_protection": False},
    ],
)
def test_fresh_read_required(change: dict) -> None:
    x = session()
    r = x.reserve()
    if "scope" in change:
        change = {"account": change["scope"]}
    with pytest.raises(Conflict):
        begin_send(
            x.c,
            x.w,
            r,
            x.boundary().model_copy(update=change),
            T,
            batch=x.b,
            settings=x.s,
        )
    assert order(x.c, x.w.account, r.wires[0].intent)["state"] == "reserved"


def test_no_double_budget_and_expired_request() -> None:
    x = session()
    before = x.boundary()
    r = x.reserve()
    with pytest.raises(Conflict, match="stale_revision"):
        reserve(x.c, x.w, x.b, x.s, before, T, expected=r.decisions)
    with pytest.raises(Conflict):
        begin_send(x.c, x.w, r, x.boundary(T + 990), T + 990, batch=x.b, settings=x.s)
    unsent(x.c, x.w, r.wires[0].intent, T + 991, "expired")
    assert not pending(x.c, x.w.account)
    x = session()
    b = x.b.model_copy(update={"mode": "shadow"})
    with pytest.raises(Conflict):
        reserve(x.c, x.w, b, x.s, x.boundary(), T, expected=admit(b, x.s))


def test_partial_duplicate_cancel_and_late_recovery() -> None:
    x = session()
    w = x.send()
    f = x.receipt(w, units=".00018")
    assert fill(x.c, x.w, f, T + 2) == "partial"
    assert fill(x.c, x.w, f, T + 2) == "duplicate"
    assert x.verify(x.proof(T + 3)).stop.units == D(".00018")
    assert (
        acknowledge(
            x.c, x.w, w.intent, T + 4, venue_id=f.venue_id, status="cancel_requested"
        )
        == "cancel_requested"
    )
    second = x.receipt(w, T + 3, units=".00002")
    assert fill(x.c, x.w, second, T + 5) == "unknown"
    assert pending(x.c, x.w.account)
    row = order(x.c, x.w.account, w.intent)
    assert w.units - D(row["filled"]) == D(".00010")
    assert signed(legs(x.c, x.w.account), "BTC") == D(".00020")
    # The late venue event predates the cancel request by a millisecond.
    assert x.verify(x.proof(T + 7, identifier="stop-2")).deadline == T + 10003
    assert terminal(x.c, x.w, x.terminal(w, f, second, at=T + 8), T + 8)
    assert not pending(x.c, x.w.account)
    assert not guard.verified(x.c, x.w.account, "BTC")
    current = x.verify(x.proof(T + 9, identifier="stop-2"))
    assert current.deadline is None and current.stop.units == D(".0002")
    assert (
        fill(x.c, x.w, second.model_copy(update={"fee": D(".02")}), T + 10)
        == "incident"
    )
    assert authorize(x.c, x.w, T + 11)["state"] == "reduce_only"


@pytest.mark.parametrize("sent", [False, True])
def test_recovery_never_reissues_a_possible_send(sent: bool) -> None:
    x = session()
    r = x.reserve()
    w = r.wires[0]
    if sent:
        begin_send(x.c, x.w, r, x.boundary(), T, batch=x.b, settings=x.s)
    x.c.commit()
    x.c.execute("BEGIN IMMEDIATE")
    successor = fence(x.c, x.w, T + 9000, stopped=True)
    row = order(x.c, x.w.account, w.intent)
    assert row["state"] == ("unknown" if sent else "abandoned")
    assert pending(x.c, x.w.account) == sent
    with pytest.raises(Conflict):
        begin_send(x.c, x.w, r, x.boundary(T + 9000), T + 9000, batch=x.b, settings=x.s)
    if sent:
        assert guard.current(x.c, x.w.account, "BTC").deadline == T + 10000
        assert "unprotected:BTC" in guard.alarms(
            x.c, x.w.account, T + 10000, heartbeat=T + 9000, feed_current=True
        )
        with pytest.raises(Conflict):
            unsent(x.c, successor, w.intent, T + 10001, "timeout")
        f = x.receipt(w)
        assert fill(x.c, successor, f, T + 11000) == "unknown"
        assert authorize(x.c, successor, T + 11000)["incident"] == "execution_telemetry"


def test_lost_response_and_batch_item_failures() -> None:
    x = session(signals=(("A", "BTC", "long"), ("B", "ETH", "long")))
    x.send(outcomes=("ok", "lost"))
    assert [order(x.c, x.w.account, w.intent)["state"] for w in x.venue.sent] == [
        "acknowledged",
        "unknown",
    ]
    assert len(x.venue.sent) == 2
    assert all(
        guard.current(x.c, x.w.account, w.asset).deadline == T + 10000
        for w in x.venue.sent
    )


def test_terminal_requires_every_fill_and_no_new_unknown_claims() -> None:
    x = session()
    w = x.send()
    f = x.receipt(w)
    assert fill(x.c, x.w, f, T + 1) == "filled_pending"
    t = x.terminal(w, f)
    assert not terminal(x.c, x.w, t.model_copy(update={"trades": ()}), T + 3)
    assert pending(x.c, x.w.account)
    assert terminal(x.c, x.w, t, T + 4)
    assert not pending(x.c, x.w.account)
    assert x.verify(x.proof(T + 6)).stop.trigger == 94525
    assert authorize(x.c, x.w, T + 6)["state"] == "reduce_only"


@pytest.mark.parametrize(
    "change",
    [
        {"reduce_only": False},
        {"market": False},
        {"source": "last"},
        {"trigger": D("94526")},
        {"units": D(".00029")},
        {"side": "buy"},
    ],
)
def test_stop_readback_is_exact(change: dict) -> None:
    x = session()
    w = x.send()
    fill(x.c, x.w, x.receipt(w), T + 2)
    proof = x.proof(T + 3)
    result = x.verify(
        proof.model_copy(update={"stops": (proof.stops[0].model_copy(update=change),)})
    )
    assert result.incident == "stop_mismatch"
    assert authorize(x.c, x.w, T + 4)["state"] == "reduce_only"


def test_overlap_requires_new_proof_before_retirement() -> None:
    x = session()
    w = x.send()
    f = x.receipt(w, units=".0002")
    fill(x.c, x.w, f, T + 2)
    old = x.verify(x.proof(T + 3)).stop
    fill(x.c, x.w, x.receipt(w, T + 4, units=".0001"), T + 4)
    new = x.proof(T + 5, identifier="stop-2")
    overlap = new.model_copy(
        update={
            "replacement": "overlap",
            "overlap_proven": True,
            "stops": (old, new.stops[0]),
        }
    )
    assert x.verify(overlap).retire == ("stop-1",)
    assert not guard.verified(x.c, x.w.account, "BTC")
    assert not x.verify(x.proof(T + 6, identifier="stop-2")).retire
    assert guard.verified(x.c, x.w.account, "BTC")
    x.c.close()
    assert set(
        guard.alarms(x.c, x.w.account, T + 60000, heartbeat=T, feed_current=False)
    ) == {"heartbeat_lost", "database_unavailable", "feed_unavailable"}
