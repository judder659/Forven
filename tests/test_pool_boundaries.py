"""Rehearse late facts and changes of authority at all three boundaries."""

from decimal import Decimal as D

import pytest

from forven.exchange.pool_adapter import payload
from forven.live_pool import admit
from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_protection as guard
from forven.portfolio import pool_rollout as rollout
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.ownership import authorize, fence
from forven.portfolio.pool_exits import reserve_exit
from forven.portfolio.pool_ledger import inspect, legs
from forven.portfolio.pool_orders import begin_send, remaining_schedules, unsent
from forven.portfolio.pool_settle import fill, terminal
from tests.pool_fixtures import make_batch
from tests.pool_order_fixtures import session
from tests.pool_release import control
from tests.test_pool_exits import due, opened, permit
from tests.test_pool_lifecycle import _exception, _offer


def test_partial_lots_require_independent_recovery_even_above_normal_floor() -> None:
    b, s = make_batch()
    assert admit(b, s)[0].status == "accepted"
    broken = s.model_copy(
        update={"routes": (s.routes[0].model_copy(update={"partial_recovery": False}),)}
    )
    (d,) = admit(b, broken)
    assert (
        d.status != "accepted"
        and "partial_recovery_unverified" in d.fit.normal.blockers
    )


def test_flat_full_fill_can_hide_two_iocs_reversing_inside_batch() -> None:
    b, s = make_batch(
        equity="4000",
        signals=(("A", "BTC", "short"), ("B", "BTC", "long")),
        stage="select",
    )
    unproven = s.model_copy(
        update={
            "routes": (s.routes[0].model_copy(update={"reversal_verified": False}),)
        }
    )
    a, b = admit(b, unproven)
    assert a.status == "accepted" and "reversal_unverified" in b.reasons


def test_partial_ladder_is_computed_from_filled_lots_and_consumed_in_order() -> None:
    x = session(equity="8000", terms={"partial_exits": (".5",)})
    w = x.send()
    f = x.receipt(w, units=".00051")
    assert fill(x.c, x.w, f, T + 1) == "partial"
    book = legs(x.c, x.w.account)
    m = {"BTC": x.b.snapshot.markets[0]}
    assert remaining_schedules(book, m)[w.intent] == (D(".00025"), D(".00026"))
    leg = book[w.intent]
    assert remaining_schedules(
        {w.intent: leg.model_copy(update={"closed": D(".00030")})}, m
    )[w.intent] == (D(".00021"),)


@pytest.mark.parametrize("during", ["reserve", "begin", "adapter"])
def test_exit_from_flat_withdrawn_authority_cannot_reopen(during: str) -> None:
    x = opened()
    c, w = x.c, x.w
    boundary = x.boundary(T + 10)
    changed = boundary.runtime.model_copy(update={"authority_current": False})
    if during == "reserve":
        result = reserve_exit(
            c,
            w,
            x.b,
            x.s,
            boundary.model_copy(update={"runtime": changed}),
            due(x),
            permit(x),
            T + 10,
        )
        assert (
            not result
            and c.execute("SELECT reason FROM pool_exits").fetchone()[0]
            == "release_authority_missing"
        )
        return
    result = reserve_exit(c, w, x.b, x.s, boundary, due(x), permit(x), T + 10)
    assert result
    ready = x.boundary(T + 11)
    broken = ready.model_copy(update={"runtime": changed})
    if during == "begin":
        with pytest.raises(Conflict, match="authority"):
            begin_send(c, w, result, broken, T + 11)
    else:
        begin_send(c, w, result, ready, T + 11)
        c.commit()
        with pytest.raises(Conflict, match="authority"):
            x.venue.endpoint.accept(
                c,
                w,
                x.venue.lease,
                x.venue.host,
                result,
                broken,
                T + 11,
                tuple(map(payload, result.wires)),
                batch=None,
                settings=None,
            )
    assert len(x.venue.endpoint.posts) == 1


def test_paused_disarmed_and_wrong_checkpoints_hold_reopening() -> None:
    x = opened()
    control(x.c, x.w, x.b, "disarm", T + 8)
    assert not rollout.active(x.c, x.w.account)
    assert not reserve_exit(
        x.c, x.w, x.b, x.s, x.boundary(T + 10), due(x), permit(x), T + 10
    )
    assert len(legs(x.c, x.w.account)) == 2 and len(x.venue.sent) == 2


def test_unknown_trade_is_conserved_once_without_strategy_credit() -> None:
    x = session()
    wire = x.send()
    f = x.receipt(wire, intent="not-ours", fee="-.02")
    assert fill(x.c, x.w, f, T + 2) == "incident"
    assert fill(x.c, x.w, f, T + 3) == "duplicate"
    out = inspect(x.c, x.w.account, {"BTC": D(100100)})
    assert not out["matched"] and out["suspense"] == D(".05")
    assert not legs(x.c, x.w.account)
    assert guard.current(x.c, x.w.account, "BTC").deadline == T + 10000
    assert authorize(x.c, x.w, T + 3)["state"] == "reduce_only"


def test_parent_cancellation_invalidates_even_recent_readback() -> None:
    x = session()
    wire = x.send()
    f = x.receipt(wire, units=".00020")
    fill(x.c, x.w, f, T + 1)
    old = x.proof(T + 2)
    assert x.verify(old).stop
    assert terminal(x.c, x.w, x.terminal(wire, f), T + 3)
    proof = guard.verify(
        x.c, x.w, old, T + 4, x.s.limits, x.s.routes[0], x.b.policy.gap_fraction
    )
    assert proof.incident == "protection_predates_change" and not guard.verified(
        x.c, x.w.account, "BTC"
    )


def test_partial_batch_rejection_rolls_back_even_if_caller_catches_it() -> None:
    x = session(signals=(("A", "BTC", "long"), ("B", "BTC", "long")))
    x.c.execute(
        "CREATE TRIGGER fault AFTER INSERT ON pool_orders WHEN (SELECT COUNT(*) FROM pool_orders)>1 BEGIN SELECT RAISE(ABORT,'fault'); END"
    )
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        x.reserve()
    assert x.c.execute("SELECT COUNT(*) FROM pool_orders").fetchone()[0] == 0
    assert x.c.execute("SELECT COUNT(*) FROM pool_signals").fetchone()[0] == 0
    assert all(life.get(x.c, x.w.account, k).stage == "select" for k in ("A", "B"))
    assert authorize(x.c, x.w, T)["generation"] == x.b.snapshot.generation


@pytest.mark.parametrize("restart", [False, True])
def test_unsent_exception_returns_to_paper_without_carrying_consent(
    restart: bool,
) -> None:
    x = session(equity="250", risk=".0052")
    a = x.access["S1"]
    (d,) = admit(x.b, x.s)
    cmd = _offer(x.c, x.w, a, d)
    life.grant(x.c, x.w, "op", cmd, a, d, T + 100, T, 1000)
    x.s = _exception(x.s)
    x.b = x.b.model_copy(
        update={
            "snapshot": x.b.snapshot.model_copy(
                update={"generation": authorize(x.c, x.w, T)["generation"]}
            )
        }
    )
    r = x.reserve()
    assert len(r.wires) == 1
    if restart:
        fence(x.c, x.w, T + 1, stopped=True)
    else:
        unsent(x.c, x.w, r.wires[0].intent, T + 1, "quote_changed")
    state = life.get(x.c, x.w.account, "S1")
    assert not state.grant and state.stage == "select" and not state.credited


def test_accepted_candidates_share_same_observed_depth() -> None:
    b, s = make_batch(
        equity="5000",
        risk=".001",
        signals=(("S1", "BTC", "long"), ("S2", "BTC", "long")),
    )
    a, both = admit(b, s)
    assert both.status == a.status == "accepted"
    (m,) = b.snapshot.markets
    planned = a.fit.selected.units
    q = m.quote.model_copy(update={"ask_units": planned})
    book = b.snapshot.model_copy(
        update={"markets": (m.model_copy(update={"quote": q}),)}
    )
    first, second = admit(b.model_copy(update={"snapshot": book}), s)
    assert first.status == "accepted" and second.fit.normal.units == planned
    assert second.status == "skipped" and second.reasons == ("depth_consumed",)
    assert (a.strategy, both.strategy) == (first.strategy, second.strategy)


def test_consent_expires_between_commit_and_outbound() -> None:
    x = session(equity="250", risk=".0052")
    a = x.access["S1"]
    (d,) = admit(x.b, x.s)
    life.grant(x.c, x.w, "op", _offer(x.c, x.w, a, d), a, d, T + 100, T, 1000)
    x.s = _exception(x.s)
    x.b = x.b.model_copy(
        update={
            "snapshot": x.b.snapshot.model_copy(
                update={"generation": authorize(x.c, x.w, T)["generation"]}
            )
        }
    )
    r = x.reserve()
    (wire,) = r.wires
    assert wire.expires_ms == T + 100
    b = x.boundary()
    begin_send(x.c, x.w, r, b, T, batch=x.b, settings=x.s)
    x.c.commit()
    with pytest.raises(Conflict, match="consent_changed|wire_changed"):
        x.venue.endpoint.accept(
            x.c,
            x.w,
            x.venue.lease,
            x.venue.host,
            r,
            b,
            T + 100,
            (payload(wire),),
            batch=x.b,
            settings=x.s,
        )
    assert not x.venue.endpoint.posts


def test_decisions_cannot_disappear_after_reserving_order() -> None:
    x = session()
    r = x.reserve()
    b = x.boundary()
    wires = begin_send(x.c, x.w, r, b, T, batch=x.b, settings=x.s)
    x.c.commit()
    with pytest.raises(Conflict, match="decisions_changed"):
        x.venue.endpoint.accept(
            x.c,
            x.w,
            x.venue.lease,
            x.venue.host,
            r.model_copy(update={"decisions": ()}),
            b,
            T,
            tuple(map(payload, wires)),
            batch=x.b,
            settings=x.s,
        )
    assert not x.venue.endpoint.posts


@pytest.mark.parametrize("net_of_charge", [True, False])
def test_venue_room_counts_already_booked_margin_once(net_of_charge: bool) -> None:
    from forven.portfolio.pool_orders import check_collateral

    x = opened("long")
    boundary = x.boundary(T + 7)
    f = boundary.collateral
    assert f.charged > 0
    total = f.charged + D("7.50")
    precise = f.model_copy(
        update={
            "net_of_charge": net_of_charge,
            "available": total - f.charged if net_of_charge else total,
        }
    )
    b = boundary.model_copy(update={"collateral": precise})
    settings = x.s.model_copy(update={"venue_room_usd": total})
    check_collateral(x.b, settings, b)
    assert (
        precise.capacity(
            x.w.account,
            T + 6,
            x.b.snapshot.equity_usd,
            b.positions,
            {"BTC": D(100000)},
            b.cross_leverage,
        )
        == total
    )
    with pytest.raises(Conflict, match="collateral_changed"):
        check_collateral(x.b, x.s, b)
    with pytest.raises(Conflict, match="collateral_mismatch"):
        check_collateral(
            x.b,
            settings,
            b.model_copy(
                update={
                    "collateral": precise.model_copy(
                        update={"charged": precise.charged + D(1)}
                    )
                }
            ),
        )


def test_verified_venue_room_competes_after_structural_fit() -> None:
    b, s = make_batch()
    (admitted,) = admit(b, s)
    m = admitted.after.get("margin") + admitted.after.get("pool_stress")
    (above,) = admit(b, s.model_copy(update={"venue_room_usd": m}))
    (below,) = admit(b, s.model_copy(update={"venue_room_usd": m - D(".01")}))
    assert above.status == "accepted" and below.fit == above.fit
    assert below.status == "skipped" and "margin" in below.reasons


@pytest.mark.parametrize(
    "field", ["complete", "liquidation_verified", "positions_id", "at_ms"]
)
def test_missing_or_changed_collateral_before_final_dispatch(field: str) -> None:
    x = session()
    r = x.reserve()
    b = x.boundary()
    wires = begin_send(x.c, x.w, r, b, T, batch=x.b, settings=x.s)
    x.c.commit()
    modified = b.collateral.model_copy(
        update={field: {"at_ms": T - 1, "positions_id": "other"}.get(field, False)}
    )
    with pytest.raises(Conflict, match="collateral_unverified"):
        x.venue.endpoint.accept(
            x.c,
            x.w,
            x.venue.lease,
            x.venue.host,
            r,
            b.model_copy(update={"collateral": modified}),
            T,
            tuple(map(payload, wires)),
            batch=x.b,
            settings=x.s,
        )
    assert not x.venue.endpoint.posts
