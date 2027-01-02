"""Close virtual legs, including transitions from a net-zero position."""

from decimal import Decimal as D

import pytest

from forven.portfolio import pool_protection as guard
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.ownership import advance, authorize
from forven.portfolio.pool_commands import Command, preview
from forven.portfolio.pool_exits import (
    Permit,
    forced_reduction,
    match,
    match_facts,
    reserve_exit,
)
from forven.portfolio.pool_ledger import inspect, legs, signed
from forven.portfolio.pool_orders import Due
from forven.portfolio.pool_settle import complete_cycle, fill, terminal
from tests.pool_order_fixtures import Session, session


def opened(
    second: str = "short", *, quantity: str | None = None, price: str = "100000"
) -> Session:
    x = session(signals=(("A", "BTC", "long"), ("B", "BTC", second)), price=price)
    x.send()
    received = []
    for i, w in enumerate(x.venue.sent):
        receipt = x.receipt(
            w,
            T + 1 + i,
            price=price,
            units=quantity if quantity and w.side == "sell" else w.units,
        )
        fill(x.c, x.w, receipt, T + 2 + i)
        received.append(receipt)
    for w, f in zip(x.venue.sent, received, strict=True):
        assert terminal(x.c, x.w, x.terminal(w, f, at=T + 5), T + 5)
    assert not x.verify(x.proof(T + 6, mark=price)).incident
    from forven.portfolio.models import VenuePosition
    from forven.portfolio.pool_health import Mark, mark
    from forven.portfolio.pool_orders import exposure

    m = x.b.snapshot.markets[0]
    inventory = legs(x.c, x.w.account)
    report = inspect(x.c, x.w.account, {"BTC": m.mark})
    equity = x.b.snapshot.equity_usd + report["net"]
    updated = Mark(
        identifier="after",
        at_ms=T + 6,
        previous="first",
        sequence=2,
        equity=equity,
        flow=0,
        prices={"BTC": m.mark},
        history_complete=True,
        account=x.w.account,
        cause="mark",
        precision=".01",
    )
    assert mark(
        x.c, x.w, updated, T + 6, journal_net=report["net"], positions_match=True
    )
    x.b = x.b.model_copy(
        update={
            "snapshot": x.b.snapshot.model_copy(
                update={
                    "generation": authorize(x.c, x.w, T + 6)["generation"],
                    "as_of_ms": T + 6,
                    "equity_usd": equity,
                    "positions": (
                        VenuePosition(
                            asset="BTC", signed_units=signed(inventory, "BTC")
                        ),
                    ),
                    "exposures": tuple(
                        exposure(v, m, True) for v in inventory.values()
                    ),
                }
            )
        }
    )
    return x


def permit(x: Session, continuing: bool = True) -> Permit:
    return Permit(
        account=x.w.account,
        asset="BTC",
        authorization="exit-1",
        expires_ms=T + 500,
        reason="signal",
        continuing=continuing,
        increase=True,
    )


def due(x: Session, side: str = "short", units: str | None = None) -> tuple[Due, ...]:
    return tuple(
        Due(leg=k, units=units or v.units, due_ms=T + 10)
        for k, v in legs(x.c, x.w.account).items()
        if v.spec.side == side
    )


@pytest.mark.parametrize(
    "state,continuing,allowed",
    [
        ("running", True, True),
        ("paused", True, True),
        ("paused", False, False),
        ("reduce_only", True, False),
        ("flatten", True, False),
        ("halted", True, False),
    ],
)
def test_short_exit_increases_net_only_with_authority(
    state: str, continuing: bool, allowed: bool
) -> None:
    x = opened()
    assert signed(legs(x.c, x.w.account), "BTC") == 0
    x.c.execute("UPDATE pool_owners SET state=?", (state,))
    d = due(x)
    r = reserve_exit(
        x.c, x.w, x.b, x.s, x.boundary(T + 10), d, permit(x, continuing), T + 10
    )
    if not allowed:
        assert r is None and len(legs(x.c, x.w.account)) == 2
        assert x.c.execute("SELECT COUNT(*) FROM pool_exits").fetchone()[0] == 1
        return
    assert r and r.wires[0].side == "buy" and not r.wires[0].reduce_only
    b = x.boundary(T + 11)
    x.c.commit()
    x.venue.dispatch(x.c, x.w, r, b, T + 11)
    x.c.execute("BEGIN IMMEDIATE")
    w = r.wires[0]
    f = x.receipt(w, T + 12)
    assert fill(x.c, x.w, f, T + 12) == "filled_pending"
    assert terminal(x.c, x.w, x.terminal(w, f, at=T + 13), T + 13)
    assert x.verify(x.proof(T + 14)).stop.units == D(".00030")
    assert signed(legs(x.c, x.w.account), "BTC") == D(".0003")
    assert inspect(x.c, x.w.account, {"BTC": D(100000)})["matched"]
    out = complete_cycle(
        x.c,
        x.w,
        d[0].leg,
        T + 15,
        funding_complete=True,
        wallet_match=True,
        exit_verified=True,
    )
    assert out.stage == "verified" and out.credited == 1 and out.total_usd == D("-.02")


def test_small_exits_must_be_compatible_due_and_split_exactly() -> None:
    x = opened("long", price="95000")
    small = due(x, "long", ".0001")
    assert not reserve_exit(
        x.c, x.w, x.b, x.s, x.boundary(T + 10), small[:1], permit(x), T + 10
    )
    assert x.c.execute("SELECT reason FROM pool_exits").fetchone()[0] == "minimum_exit"
    assert guard.verified(x.c, x.w.account, "BTC")
    r = reserve_exit(x.c, x.w, x.b, x.s, x.boundary(T + 11), small, permit(x), T + 11)
    assert r.wires[0].units == D(".0002") and r.wires[0].reduce_only
    b = x.boundary(T + 12)
    x.c.commit()
    x.venue.dispatch(x.c, x.w, r, b, T + 12)
    x.c.execute("BEGIN IMMEDIATE")
    f = x.receipt(r.wires[0], T + 13, price=95000, units=".00015", fee=".05")
    assert fill(x.c, x.w, f, T + 13) == "partial"
    a, b = legs(x.c, x.w.account).values()
    assert a.closed == D(".00010") and b.closed == D(".00005")
    assert a.fees == D(".04") and b.fees == D(".03")
    assert x.c.execute("SELECT units FROM pool_exits").fetchone()[0] == "0.00005"


def test_whole_residual_gets_no_automatic_minimum_exemption() -> None:
    x = opened(quantity=".0001", price="95000")
    assert not reserve_exit(
        x.c, x.w, x.b, x.s, x.boundary(T + 10), due(x), permit(x), T + 10
    )
    assert len(legs(x.c, x.w.account)) == 2
    assert x.c.execute("SELECT reason FROM pool_exits").fetchone()[0] == "minimum_exit"


def test_emergency_matching_stable_no_fill_and_no_credit() -> None:
    x = opened()
    x.c.execute("UPDATE pool_owners SET state='reduce_only'")
    w = x.w
    facts = match_facts(x.c, w.account, "BTC", D(100000))
    p = preview(x.c, w.account, "op", "match", "BTC", facts, T + 7, T + 100)
    cmd = Command(request_id="adjust", preview=p, confirmation=p.digest)
    result = match(x.c, w, x.boundary(T + 8), "BTC", D(100000), "op", cmd, T + 8)
    assert result.action == "match" and not legs(x.c, w.account)
    assert len(x.venue.sent) == 2 and not guard.verified(x.c, w.account, "BTC")
    x.verify(x.proof(T + 10))
    assert inspect(x.c, w.account, {})["gross"] == 0
    for key in (facts["long"], facts["short"]):
        state = complete_cycle(
            x.c,
            w,
            key,
            T + 11,
            funding_complete=True,
            wallet_match=True,
            exit_verified=False,
        )
        assert not state.credited and "emergency_adjustment" in state.holds


def test_unequal_or_stale_pair_never_manufactures_a_fill() -> None:
    x = opened(quantity=".00021")
    with pytest.raises(Conflict, match="no_exact_offset"):
        match_facts(x.c, x.w.account, "BTC", D(100000))
    x = opened()
    x.c.execute("UPDATE pool_owners SET state='reduce_only'")
    facts = match_facts(x.c, x.w.account, "BTC", D(100000))
    p = preview(x.c, x.w.account, "op", "match", "BTC", facts, T + 7, T + 100)
    advance(x.c, x.w, T + 8)
    with pytest.raises(Conflict):
        match(
            x.c,
            x.w,
            x.boundary(T + 9),
            "BTC",
            D(100000),
            "op",
            Command(request_id="m", preview=p, confirmation=p.digest),
            T + 9,
        )
    assert len(legs(x.c, x.w.account)) == 2


@pytest.mark.parametrize("cause", ["stop", "liquidation", "adl", "external"])
def test_emergency_keeps_actual_position_and_never_restores_target(cause: str) -> None:
    x = opened("long")
    args = (
        x.c,
        x.w,
        "BTC",
        D("-.0004"),
        D(92000),
        D(".01"),
        "forced-1",
        cause,
        T + 8,
        T + 9,
    )
    assert forced_reduction(*args)
    assert not forced_reduction(*args)
    assert authorize(x.c, x.w, T + 10)["state"] == "reduce_only"
    assert signed(legs(x.c, x.w.account), "BTC") == D(
        ".0006" if cause == "external" else ".0002"
    )
    assert not guard.verified(x.c, x.w.account, "BTC") and len(x.venue.sent) == 2
    assert bool(inspect(x.c, x.w.account, {"BTC": D(92000)})["matched"]) == (
        cause != "external"
    )
