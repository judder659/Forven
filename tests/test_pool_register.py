"""Reproduce trigger arithmetic separately from real fill stress. Probe one cent and one tick."""

from __future__ import annotations

import sqlite3
from decimal import Decimal as D
from itertools import permutations

import pytest

from forven.live_pool import admit, priority
from forven.portfolio import pool_engine as engine
from forven.portfolio import pool_protection as guard
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Pool
from forven.portfolio.ownership import authorize
from forven.portfolio.pool_exits import forced_reduction
from forven.portfolio.pool_ledger import legs, signed
from forven.portfolio.pool_risk import emergency_price
from tests.pool_fixtures import make_batch
from tests.test_pool_exits import opened


def test_trigger_only_reference_is_never_a_market_fill_permission() -> None:
    b, s = make_batch(signals=tuple((f"S{i}", f"C{i}", "long") for i in range(60)))
    orders = admit(b, s)
    size = orders[0].fit.selected
    trigger, fill = emergency_price(
        size.stop, 1, s.limits, s.routes[0], b.policy.gap_fraction
    )
    trigger_loss = (size.limit - trigger + size.cost_per_unit) * size.units
    assert trigger_loss == D("1.8225") and trigger > fill
    assert (25 // trigger_loss, 10 // trigger_loss, 10 // size.forward) == (13, 5, 5)
    assert trigger_loss * 14 == D("25.515") and trigger_loss * 6 == D("10.935")
    assert size.forward * 6 == D("10.08")
    # In execution, the extra adverse fill must remain binding.
    assert sum(x.status == "accepted" for x in orders) == 5
    pilot = s.model_copy(
        update={"limits": s.limits.model_copy(update={"total": D(".01")})}
    )
    assert sum(x.status == "accepted" for x in admit(b, pilot)) == 2
    same = tuple((f"S{i}", "BTC", "long") for i in range(60))
    assert sum(x.status == "accepted" for x in admit(*make_batch(signals=same))) == 3
    first = orders[0].intent
    oversized = b.model_copy(
        update={
            "intents": tuple(
                i.model_copy(update={"strategy_cap_usd": D(1)})
                if i.intent_id == first
                else i
                for i in b.intents
            )
        }
    )
    next_orders = admit(oversized, s)
    assert next_orders[0].status == "blocked" and next_orders[1].status == "accepted"
    assert sum(x.status == "accepted" for x in next_orders) == 5


@pytest.mark.parametrize(
    "limit,needed",
    [
        ("initial", "1.65"),
        ("coin", "1.68"),
        ("emergency", "4.65825"),
        ("total", "4.65825"),
        ("day_loss", "4.65825"),
        ("drawdown", "4.65825"),
    ],
)
def test_independent_cent_boundaries(limit: str, needed: str) -> None:
    b, s = make_batch()
    for delta in (D("-.01"), D(0), D(".01")):
        threshold = (D(needed) + delta) / b.snapshot.equity_usd
        (selected,) = admit(
            b,
            s.model_copy(
                update={"limits": s.limits.model_copy(update={limit: threshold})}
            ),
        )
        assert (selected.status == "accepted") == bool(delta >= 0)
        assert selected.fit.normal.units == D(".00030")


@pytest.mark.parametrize("price,feasible", [("8.16", True), ("8.1599", False)])
def test_short_two_mandatory_children_one_tick_boundary(
    price: str, feasible: bool
) -> None:
    b, s = make_batch(
        price="10",
        equity="1000",
        mode="fixed",
        fixed="25",
        decimals=2,
        signals=(("A", "BTC", "short"),),
        changes={"target": D(price)},
        terms={"partial_exits": (D(".5"),)},
    )
    (d,) = admit(b, s)
    assert d.fit.normal.exits == (D("1.25"), D("1.25"))
    assert d.fit.normal.exit_notional == D("1.25") * D(price)
    assert (d.status == "accepted") == feasible
    assert ("minimum_exit" in d.reasons) != feasible


def test_two_closes_precede_mixed_timeframes_and_next_bar_ties() -> None:
    x = opened("long")
    m = x.b.snapshot.markets[0]
    reached = x.b.model_copy(
        update={
            "snapshot": x.b.snapshot.model_copy(
                update={"markets": (m.model_copy(update={"mark": D("120000")}),)}
            )
        }
    )
    due = engine.obligations(x.c, x.w.account, reached, T + 10)
    assert len(due) == 2 and all(d.reason == "target" for d in due)
    signals = (("X", "BTC", "long"), ("Y", "BTC", "long"), ("Z", "BTC", "long"))
    b, s = make_batch(signals=signals)
    ids = ("15m", "1h", "4h")
    for at in (T - 500, T - 400):
        items = tuple(
            i.model_copy(update={"bar_ms": at, "timeframe": timeframe})
            for i, timeframe in zip(b.intents, ids, strict=True)
        )
        expected = tuple(i.intent_id for i in sorted(items, key=priority))
        terms = {
            new.intent_id: s.requests[old.intent_id]
            for new, old in zip(items, b.intents, strict=True)
        }
        for order in permutations(items):
            sorted_batch = b.model_copy(
                update={"intents": tuple(sorted(order, key=lambda i: i.intent_id))}
            )
            assert (
                tuple(
                    d.intent
                    for d in admit(
                        sorted_batch, s.model_copy(update={"requests": terms})
                    )
                )
                == expected
            )


def test_strategy_group_and_compatible_venue_leverage_are_separate() -> None:
    b, s = make_batch(
        leverage=3,
        market_leverage=2,
        equity="4000",
        terms={"compatible_leverages": (2,)},
    )
    (d,) = admit(b, s)
    assert d.status == "accepted" and d.fit.selected.notional == 120
    tight = Pool(
        dimension="cluster",
        value=b.intents[0].cluster,
        limit_usd=d.fit.selected.forward - D(".01"),
    )
    (denied,) = admit(
        b.model_copy(
            update={"policy": b.policy.model_copy(update={"pools": (tight,)})}
        ),
        s,
    )
    assert tight.key in denied.reasons and denied.fit.normal.units == d.fit.normal.units
    (mismatch,) = admit(*make_batch(leverage=3, market_leverage=2))
    assert mismatch.reasons == ("leverage_incompatible",)


def test_two_protective_orders_trigger_during_loss_of_readback() -> None:
    x = opened("long")
    origin = T + 10
    due = guard.due(x.c, x.w.account, "BTC", origin)
    x.c.commit()
    with sqlite3.connect(":memory:") as restored:
        x.c.backup(restored)
        restored.execute("BEGIN IMMEDIATE")
        assert guard.due(restored, x.w.account, "BTC", origin + 9000) == due
        for i, k in enumerate(("old", "new")):
            now = origin + 9200 + 10 * i
            args = (
                restored,
                x.w,
                "BTC",
                D("-.0002"),
                D("94000"),
                D(".01"),
                k,
                "stop",
                now,
                now,
            )
            assert forced_reduction(*args)
            assert not forced_reduction(*args)
            assert (
                guard.current(restored, x.w.account, "BTC").deadline == origin + 10000
            )
        assert signed(legs(restored, x.w.account), "BTC") == D(".0002")
        assert authorize(restored, x.w, due + 1)["state"] == "reduce_only"
        with pytest.raises(Conflict, match="entries_paused"):
            authorize(restored, x.w, due + 1, effect="open")
        assert not guard.verified(restored, x.w.account, "BTC", now=due + 1)
        assert not restored.execute("SELECT 1 FROM pool_cycles").fetchone()
