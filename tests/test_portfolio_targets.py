"""Release B is a synthetic event fold, deliberately outside the broker."""

from __future__ import annotations

from decimal import Decimal as D
from itertools import permutations
from typing import Any

import pytest

from forven.portfolio.examples import SCOPE, T, batch
from forven.portfolio.execution import Fill
from forven.portfolio.targets import (
    Book,
    Change,
    Leg,
    Observation,
    Report,
    Request,
    Seed,
    Stop,
    Terminal,
    approved,
    attribute,
    shares,
)


def portfolio(*positions: int, carry: int = 0) -> Book:
    legs = tuple(
        Leg(
            trade_id=f"T{i}", strategy_id=f"S{i}", signed_units=q, value_usd=abs(q) * 10
        )
        for i, q in enumerate(positions)
    )
    return Book(
        Seed(
            scope=SCOPE,
            asset="DOGE",
            step=1,
            tick=".001",
            minimum_usd=10,
            generation=1,
            legs=legs,
            carry=carry,
        )
    )


def close(index: int, units: int, attempt: int = 1) -> Change:
    return Change(
        kind="exit",
        trade_id=f"T{index}",
        strategy_id=f"S{index}",
        signed_units=units,
        request_id=f"exit-{index}-{attempt}",
    )


def order(book: Book, *changes: Change, **options: Any) -> Request:
    return Request(
        **{
            "event_id": f"order-{book.generation}",
            "generation": book.generation,
            "venue_units": book.current,
            "limit": 10,
            "as_of_ms": T,
            "changes": changes,
            **options,
        }
    )


def report(
    oid: str, units: int, *, key: str = "fill", price: str = "10", **changes: Any
) -> Report:
    return Report(
        order_id=oid,
        fill=Fill(
            **{
                "fill_id": key,
                "at_ms": T + 1,
                "received_ms": T + 2,
                "units": units,
                "price": price,
                "fee_usd": "0.003",
                "rebate_usd": ".001",
                **changes,
            }
        ),
        funding_usd="-.007",
    )


def stable(book: Book) -> None:
    restored = Book.restore(book.export())
    assert restored.totals() == book.totals()
    assert restored.export() == book.export()
    assert restored.stops == book.stops and restored.working == book.working


def test_one_leg_exits_an_offset_without_creating_an_internal_fill() -> None:
    book = portfolio(6, -6)
    request = order(book, close(0, -6))
    plan = book.plan(request)
    assert plan.current == 0 and plan.target == plan.order_units == -6
    assert not book.receipts
    book.apply(request)
    assert book.current == 0 and book.outstanding == -6
    replay = request.model_copy(update={"generation": book.generation})
    assert book.plan(replay).phase == "working" and book.plan(replay).target == -6
    book.apply(report(request.event_id, 6))
    assert (
        book.current == -6
        and not book.legs["T0"].signed_units
        and book.legs["T1"].signed_units == -6
    )
    assert len(book.receipts) == 1 and book.receipts[0].trade_id == "T0"
    assert not book.apply(report(request.event_id, 6, received_ms=T + 22))
    assert book.plan(request).reason == "generation_changed"
    assert book.plan(order(book, close(0, -6, 2))).reason == "exit_not_owned"
    stable(book)


def test_reversal_flattens_first_and_disconnect_holds_the_opening_remainder() -> None:
    book = portfolio(10, -4)
    request = order(book, close(0, -10))
    plan = book.plan(request)
    assert plan.phase == "flatten" and plan.order_units == -6 and plan.target == -4
    assert plan.reason == "recheck_remainder"
    book.apply(request)
    book.apply(report(request.event_id, 6))
    assert book.current == 0 and book.legs["T0"].signed_units == 4
    book.apply(
        Observation(event_id="lost", generation=book.generation, state="disconnect")
    )
    assert book.plan(order(book, close(0, -4, 2))).reason == "disconnected"
    with pytest.raises(ValueError, match="reconciliation_incomplete"):
        book.apply(
            Observation(
                event_id="wrong",
                generation=book.generation,
                state="operator_reconciled",
                venue_units=1,
            )
        )
    book.apply(
        Observation(
            event_id="flat",
            generation=book.generation,
            state="operator_reconciled",
            venue_units=0,
        )
    )
    assert book.plan(request).reason == "generation_changed"
    new = order(book, close(0, -4, 2))
    book.apply(new)
    book.apply(report(new.event_id, 4, key="second"))
    assert book.current == -4
    stable(book)


def test_partial_fills_exact_money_and_stable_largest_remainders() -> None:
    quantities = [("T0", D(3)), ("T1", D(3)), ("T2", D(4))]
    for items in permutations(quantities):
        assert shares(dict(items), D(5), D(1)) == {"T0": D(2), "T1": D(1), "T2": D(2)}
    book = portfolio(3, 3, 4)
    request = order(book, close(2, -4), close(1, -3), close(0, -3))
    book.apply(request)
    book.apply(report(request.event_id, 5, price="10.25"))
    assert book.current == 5 and book.outstanding == -5
    assert {k: leg.signed_units for k, leg in book.legs.items()} == {
        "T0": 1,
        "T1": 2,
        "T2": 2,
    }
    book.apply(report(request.event_id, 3, price="10.10", key="second"))
    assert book.current == 2 and book.outstanding == -2
    assert (
        book.totals()["fees_usd"] == "0.004"
        and book.totals()["funding_usd"] == "-0.014"
    )
    assert book.totals()["value_usd"] == "81.55"
    book.apply(
        Terminal(
            event_id="cancel", order_id=request.event_id, cumulative=8, venue_units=2
        )
    )
    assert not book.outstanding and sum(r.signed_units for r in book.receipts) == -8
    stable(book)
    with pytest.raises(ValueError, match="opposing"):
        attribute({"A": D(1), "B": D(-1)}, D(1), report("order", 1))


def test_close_under_minimum_moves_inventory_to_carry_once_then_settles() -> None:
    book = portfolio(1, 4, carry=1)
    request = order(book, close(0, -1), limit=4)
    assert book.plan(request).phase == "carry"
    book.apply(request)
    assert book.carry == 2 and not book.receipts and book.current == 6
    assert not book.apply(request)
    carry = Change(
        trade_id="carry",
        strategy_id="carry",
        kind="carry",
        signed_units=-2,
        request_id="settle",
    )
    assert book.plan(order(book, carry, limit=4)).reason == "below_minimum"
    settlement = order(book, carry, limit=5)
    assert book.plan(settlement).phase == "settle_carry"
    book.apply(settlement)
    book.apply(report(settlement.event_id, 2, price="5.1"))
    assert book.current == 4 and not book.carry and len(book.receipts) == 1
    assert book.receipts[0].trade_id == "carry" and book.legs["T0"].fees_usd == 0
    stable(book)


def test_stop_fires_during_replacement_and_proven_recovery() -> None:
    book = portfolio(4, 2)
    for name, old in (("old", None), ("new", "old")):
        book.apply(
            Stop(
                generation=book.generation,
                event_id=name,
                trade_id="T0",
                order_id=name,
                replaces=old,
            )
        )
    assert len(book.stops) == 2
    book.apply(report("old", 4))
    assert book.current == 2 and book.incident == "stop_fired"
    assert book.plan(order(book, close(1, -2))).phase == "hold"
    for name in ("old", "new"):
        book.apply(
            Observation(
                event_id="retire-" + name,
                generation=book.generation,
                state="stop_retired",
                stop_id=name,
            )
        )
    book.apply(
        Observation(
            event_id="verified",
            generation=book.generation,
            state="operator_reconciled",
            venue_units=2,
        )
    )
    assert book.plan(order(book, close(1, -2))).phase == "flatten"
    stable(book)


def test_ambiguous_orders_and_conflicting_fill_identity_hold_additions() -> None:
    book = portfolio(5)
    request = order(book, close(0, -5))
    book.apply(request)
    book.apply(report(request.event_id, 2))
    book.apply(
        Observation(event_id="lost", generation=book.generation, state="disconnect")
    )
    assert book.outstanding == -3
    book.apply(
        Terminal(
            event_id="wrong", order_id=request.event_id, cumulative=0, venue_units=3
        )
    )
    assert book.incident == "terminal_mismatch" and book.outstanding == -3
    assert not book.apply(report(request.event_id, 4))
    assert book.incident == "identity_conflict" and book.current == 3
    stable(book)


def test_real_allocator_permissions_and_entry_minimum_cannot_be_manufactured() -> None:
    b = batch()
    by_id = {i.strategy_id: i.intent_id for i in b.intents}
    book = portfolio()
    eligible = approved(b, by_id["A23"], "new")
    with pytest.raises(ValueError, match="individual_authorization_required"):
        approved(b, by_id["A31"], "not-allowed")
    request = order(book, eligible, limit=".098")
    assert book.plan(request).order_units == -125
    assert (
        book.plan(request.model_copy(update={"venue_units": D("1")})).reason
        == "position_mismatch"
    )
    assert (
        book.plan(request.model_copy(update={"venue_units": D(".1")})).phase
        == "increase"
    )
    too_small = eligible.model_copy(update={"signed_units": D("-60")})
    another = too_small.model_copy(update={"request_id": "other", "trade_id": "other"})
    assert (
        book.plan(order(book, too_small, another, limit=".098")).reason
        == "individual_minimum"
    )
    assert (
        book.plan(order(book, eligible, limit=".097")).reason == "authorization_changed"
    )
    assert (
        book.plan(order(book, eligible, limit=".098", as_of_ms=T + 5000)).reason
        == "authorization_changed"
    )
    book.apply(request)
    book.apply(report(request.event_id, 100, price=".099"))
    assert book.current == -100 and book.outstanding == -25
    stable(book)
    with pytest.raises(ValueError, match="simulation_only"):
        Book(
            book.seed.model_copy(
                update={"scope": SCOPE.model_copy(update={"network": "mainnet"})}
            )
        )


@pytest.mark.parametrize(
    "change",
    [
        {"signed_units": D("-126")},
        {"strategy_id": "another"},
        {"request_id": "forged"},
        {"limit": D(".097")},
        {"expires_ms": T + 99999},
        {"intent_id": "B04"},
        {"origin": None},
    ],
)
def test_recompute_approval_from_immutable_source_at_execution_and_restore(
    change: dict,
) -> None:
    b = batch()
    eligible = approved(
        b, next(i.intent_id for i in b.intents if i.strategy_id == "A23"), "new"
    )
    book = portfolio()
    altered = eligible.model_copy(update=change)
    assert (
        book.plan(order(book, altered, limit=".098")).reason == "authorization_changed"
    )
    assert (
        book.plan(order(book, eligible, limit=".098", as_of_ms=T - 1)).reason
        == "authorization_changed"
    )
    other = portfolio(-6, 6)
    assert (
        other.plan(order(other, eligible, limit=".098")).reason
        == "authorization_changed"
    )
    with pytest.raises(ValueError, match="archive_changed"):
        Book.restore(book.export().replace('"asset":"DOGE"', '"asset":"BTC"'))


def test_previously_unseen_late_fill_cannot_reopen_or_disappear_on_net_match() -> None:
    book = portfolio(3)
    request = order(book, close(0, -3))
    book.apply(request)
    book.apply(report(request.event_id, 3))
    book.apply(report(request.event_id, 1, key="later"))
    assert (
        book.incident == "unknown_order"
        and book.current == 0
        and len(book.receipts) == 1
    )
    with pytest.raises(ValueError, match="reconciliation_incomplete"):
        book.apply(
            Observation(
                event_id="net-matches",
                generation=book.generation,
                state="operator_reconciled",
                venue_units=0,
            )
        )
    stable(book)


def test_repeated_delivery_of_the_same_contradiction_does_not_change_the_fold() -> None:
    book = portfolio(3)
    request = order(book, close(0, -3))
    book.apply(request)
    book.apply(report(request.event_id, 2))
    conflict = report(request.event_id, 1)
    assert not book.apply(conflict)
    first = book.export()
    assert not book.apply(conflict)
    assert book.export() == first
    stable(book)
