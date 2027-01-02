"""Price/signing/maintenance fault boundaries. No SDK/network clients are constructed."""

import sqlite3
from decimal import Decimal as D
from typing import Any
from unittest.mock import Mock

import pytest

from forven.exchange import hyperliquid as hl
from forven.exchange.pool_adapter import payload
from forven.portfolio import pool_maintenance as ops
from forven.portfolio import pool_protection as guard
from forven.portfolio import pool_rollout
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.ownership import authorize, fence, pending
from forven.portfolio.pool_ledger import legs, signed
from forven.portfolio.pool_orders import begin_send, order
from forven.portfolio.pool_settle import fill, terminal
from tests.pool_order_fixtures import Session, session
from tests.pool_release import ACTOR, approved, control


@pytest.mark.parametrize("mode", ["pool", "bad", ""])
def test_sdk_veto_includes_testnet_retry_and_emergency(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", mode)
    for testnet in (True, False):
        for exit_only in (True, False):
            with pytest.raises(
                RuntimeError, match="owner_required|allocator_unavailable"
            ):
                hl._assert_execution_allowed(testnet, exit_only=exit_only)
    effect = Mock()
    with pytest.raises(RuntimeError, match="owner_required|allocator_unavailable"):
        hl._submit("cancel", Mock(), effect)
    effect.assert_not_called()


def test_mode_change_inside_submission_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "compare")
    monkeypatch.setattr(hl, "_install_monotonic_nonce", lambda: None)
    effect = Mock()
    with pytest.raises(RuntimeError, match="owner_required"):
        hl._submit(
            "order",
            Mock(),
            effect,
            _entry_check=lambda: monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool"),
        )
    effect.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"is_buy": False},
        {"size": "0.00031"},
        {"size": "0.0002999"},
        {"stop": "95001"},
        {"leverage": "3"},
        {"limit": "100501"},
        {"deadline": T + 999999},
        {"asset": "ETH"},
        {"cloid": "new"},
        {"cross": False},
        {"reduce_only": True},
        {"tif": "Gtc"},
        {"route": "mainnet"},
    ],
)
def test_final_payload_compared_after_uncertainty_committed(
    change: dict[str, Any],
) -> None:
    x = session()
    r = x.reserve()
    b = x.boundary()
    wires = begin_send(x.c, x.w, r, b, T, batch=x.b, settings=x.s)
    x.c.commit()
    endpoint = x.venue.endpoint
    sent = payload(wires[0]).model_copy(update=change)
    with pytest.raises(Conflict, match="payload_changed"):
        endpoint.accept(
            x.c, x.w, x.venue.lease, "host-a", r, b, T, (sent,), batch=x.b, settings=x.s
        )
    assert not endpoint.posts and pending(x.c, x.w.account)


def test_two_hosts_restore_and_replay_cannot_sign_twice() -> None:
    x = session()
    c, w = x.c, x.w
    r = x.reserve()
    b = x.boundary()
    wires = begin_send(c, w, r, b, T, batch=x.b, settings=x.s)
    c.commit()
    copied = sqlite3.connect(":memory:")
    c.backup(copied)
    venue, lease = x.venue.endpoint, x.venue.lease
    outgoing = tuple(map(payload, wires))
    copied.execute("BEGIN IMMEDIATE")
    with pytest.raises(Conflict, match="lease"):
        venue.bind(copied, w, "host-b", T)
    copied.commit()
    with pytest.raises(Conflict, match="fenced"):
        venue.accept(
            copied, w, lease, "host-b", r, b, T, outgoing, batch=x.b, settings=x.s
        )
    venue.accept(c, w, lease, "host-a", r, b, T, outgoing, batch=x.b, settings=x.s)
    with pytest.raises(Conflict, match="duplicate"):
        venue.accept(
            copied, w, lease, "host-a", r, b, T, outgoing, batch=x.b, settings=x.s
        )
    c.execute("BEGIN IMMEDIATE")
    successor = fence(c, w, T + 1, stopped=True)
    venue.bind(c, successor, "host-b", T + 1, replace=lease)
    with pytest.raises(Conflict, match="fenced"):
        venue.accept(
            copied, w, lease, "host-a", r, b, T + 1, outgoing, batch=x.b, settings=x.s
        )
    assert len(venue.posts) == 1 and pending(c, w.account)


def test_halt_after_durable_attempt_before_signing() -> None:
    x = session()
    r = x.reserve()
    b = x.boundary()
    wires = begin_send(x.c, x.w, r, b, T, batch=x.b, settings=x.s)
    control(x.c, x.w, x.b, "halt", T + 1)
    x.c.commit()
    with pytest.raises(Conflict, match="stale_revision"):
        x.venue.endpoint.accept(
            x.c,
            x.w,
            x.venue.lease,
            "host-a",
            r,
            b,
            T + 1,
            tuple(map(payload, wires)),
            batch=x.b,
            settings=x.s,
        )
    assert not x.venue.endpoint.posts


def inventory(x: Session, at: int, **changes: Any) -> ops.Inventory:
    return ops.Inventory(
        **{
            "account": x.w.account,
            "asset": "BTC",
            "as_of_ms": at,
            "net": signed(legs(x.c, x.w.account), "BTC"),
            "mark": 100000,
            "cross": True,
            "leverage": 1,
            "complete": True,
            "independent": True,
            "open_orders": (),
            "stops": (),
            "route": x.s.routes[0],
            **changes,
        }
    )


def submit(x: Session, ticket: ops.Ticket) -> None:
    x.c.commit()
    venue = x.venue
    venue.endpoint.service(
        x.c, x.w, venue.lease, venue.host, ticket, ticket.action, ticket.at_ms
    )
    x.c.execute("BEGIN IMMEDIATE")


def verify(x: Session, ticket: ops.Ticket, now: int, **changes: Any) -> bool:
    return ops.settle(
        x.c,
        x.w,
        ticket,
        inventory(x, now, **changes),
        now,
        limits=x.s.limits,
        gap=x.b.policy.gap_fraction,
        overlap_verified=True,
    )


def test_change_leverage_only_flat_then_require_readback() -> None:
    x = session()
    c, w = x.c, x.w
    p = pool_rollout.active(c, w.account)
    before = inventory(x, T, leverage=3)
    cmd = approved(c, w, "leverage", "BTC", (before, D(1), p.key), T)
    with pytest.raises(Conflict, match="locked"):
        ops.leverage(c, w, before, D(2), cmd, ACTOR, T)
    with pytest.raises(Conflict, match="locked"):
        ops.leverage(
            c,
            w,
            before.model_copy(update={"open_orders": ("unknown",)}),
            D(1),
            cmd,
            ACTOR,
            T,
        )
    ticket = ops.leverage(c, w, before, D(1), cmd, ACTOR, T)
    c.commit()
    venue = x.venue
    with pytest.raises(Conflict, match="payload_changed"):
        venue.endpoint.service(
            c,
            w,
            venue.lease,
            venue.host,
            ticket,
            ticket.action.model_copy(update={"leverage": D(2)}),
            T,
        )
    submit(x, ticket)
    assert pending(c, w.account)
    assert not verify(x, ticket, T + 1, leverage=3)
    assert pending(c, w.account)
    assert verify(x, ticket, T + 2)
    assert not pending(c, w.account)
    assert authorize(c, w, T + 2)["state"] == "reduce_only"


def test_exact_stop_and_overlap_then_retire_only_prior() -> None:
    x = session()
    w = x.send()
    f = x.receipt(w)
    assert fill(x.c, x.w, f, T + 1) == "filled_pending"
    assert terminal(x.c, x.w, x.terminal(w, f), T + 3)

    def protect(at: int, **opts: Any) -> ops.Ticket:
        return ops.protect(
            x.c,
            x.w,
            inventory(x, at, stops=opts.pop("stops", ())),
            x.s.limits,
            x.b.policy.gap_fraction,
            at,
            **opts,
        )

    first = protect(T + 4, method="initial")
    submit(x, first)
    old = first.action.stop
    assert old.trigger == 94525 and old.reduce_only and old.units == w.units
    assert verify(x, first, T + 5, stops=(old,))
    with pytest.raises(Conflict, match="unsupported"):
        protect(T + 6, stops=(old,), method="overlap")
    with pytest.raises(Conflict, match="unverified"):
        ops.cancel(x.c, x.w, inventory(x, T + 6, stops=(old,)), old.order_id, T + 6)
    replacement = protect(T + 7, stops=(old,), method="overlap", overlap_verified=True)
    submit(x, replacement)
    new = replacement.action.stop
    assert verify(x, replacement, T + 8, stops=(old, new))
    assert not guard.verified(x.c, x.w.account, "BTC")
    with pytest.raises(Conflict, match="unverified"):
        ops.cancel(x.c, x.w, inventory(x, T + 9, stops=(old, new)), new.order_id, T + 9)
    retire = ops.cancel(
        x.c, x.w, inventory(x, T + 9, stops=(old, new)), old.order_id, T + 9
    )
    submit(x, retire)
    assert verify(x, retire, T + 10, stops=(new,))
    assert guard.verified(x.c, x.w.account, "BTC")


def test_cancel_only_owned_order_and_keep_hold_until_terminal() -> None:
    x = session()
    w = x.send()
    oid = order(x.c, x.w.account, w.intent)["venue_id"]
    state = inventory(x, T + 1, open_orders=(oid,))
    with pytest.raises(Conflict, match="cancelable"):
        ops.cancel(x.c, x.w, state, "other", T + 1, intent=w.intent)
    ticket = ops.cancel(x.c, x.w, state, oid, T + 1, intent=w.intent)
    submit(x, ticket)
    assert pending(x.c, x.w.account)
    assert terminal(x.c, x.w, x.terminal(w, at=T + 2), T + 2)
    assert pending(x.c, x.w.account)
    assert verify(x, ticket, T + 3)
    assert not pending(x.c, x.w.account)
    x.verify(x.proof(T + 4))
    assert guard.verified(x.c, x.w.account, "BTC")


@pytest.mark.parametrize("risk,tier", [(".002", ".5"), (".0014", ".75")])
def test_larger_trial_requires_exact_authority_and_two_tenths_percent_collar(
    risk: str, tier: str
) -> None:
    params = {"risk": risk, "equity": "2000", "changes": {"stop": D("98000")}}
    x = session(**params)
    old = x.access["S1"]
    x.access["S1"] = old.model_copy(update={"authorized_tiers": (D(".25"),)})
    with pytest.raises(Conflict, match="tier_not_authorized"):
        x.reserve()
    assert not pending(x.c, x.w.account)
    x.access["S1"] = old
    w = x.send()
    assert w.limit == D("100200") and w.stop == D(98000)
    assert x.reservation.decisions[0].fit.selected.tier == D(tier)
    assert x.venue.endpoint.posts[0] == (payload(w),)
    # A changed strategy cap, even while still mathematically feasible, needs a new declaration.
    y = session(**params)
    i = y.b.intents[0].model_copy(update={"strategy_cap_usd": D("99")})
    y.b = y.b.model_copy(update={"intents": (i,)})
    with pytest.raises(Conflict, match="outside_release"):
        y.reserve()


@pytest.mark.parametrize("accepted", [True, False])
def test_expired_maintenance_needs_the_independent_recorder_and_new_inventory(
    accepted: bool,
) -> None:
    x = session()
    state = inventory(x, T, leverage=3)
    release = pool_rollout.active(x.c, x.w.account)
    req = approved(x.c, x.w, "leverage", "BTC", (state, D(1), release.key), T)
    ticket = ops.leverage(x.c, x.w, state, D(1), req, ACTOR, T)
    venue = x.venue.endpoint
    if accepted:
        submit(x, ticket)
    x.c.commit()

    def absent(now: int, level: int = 3) -> None:
        venue.confirm_absent(
            x.c,
            x.w,
            x.venue.lease,
            x.venue.host,
            ticket,
            inventory(x, now, leverage=level),
            now,
        )

    with pytest.raises(Conflict, match="absence_unproven"):
        absent(T + 1)
    with pytest.raises(Conflict, match="absence_unproven"):
        absent(T + 1000, 2)
    assert pending(x.c, x.w.account)
    if accepted:
        with pytest.raises(Conflict, match="absence_unproven"):
            absent(T + 1000)
        assert pending(x.c, x.w.account)
    else:
        absent(T + 1000)
        assert not pending(x.c, x.w.account)
        x.c.execute("BEGIN IMMEDIATE")
        assert authorize(x.c, x.w, T + 1000)["state"] == "reduce_only"
        assert not venue.maintenance
