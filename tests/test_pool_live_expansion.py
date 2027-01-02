"""A signed market addition must preserve all previous economics and lifecycles."""

from __future__ import annotations

from decimal import Decimal

import pytest
from forven.exchange.pool_live import authority as auth
from forven.exchange.pool_live import controls
from forven.exchange.pool_live.custody import write
from forven.portfolio import pool_lifecycle as life, pool_rollout as roll
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity, encode
from tests.pool_pilot import Pilot
from tests.pool_private import BUILD


def additional(l: Pilot, *, market: bool = True) -> auth.Mandate:
    old = l.m
    prev = old.proposal
    base = old.cohort[0]
    sid = "next"
    asset = "ETH" if market else "BTC"
    route = old.routes[0].model_copy(update={"asset": asset})
    template = base.template.model_copy(update={"strategy_id": sid, "asset": asset})
    contract = base.terms.contract.model_copy(update={"strategy_id": sid})
    terms = base.terms.model_copy(update={"contract": contract})
    spec = base.tracking.model_copy(
        update={"strategy": sid, "asset": asset, "contract": identity(contract)}
    )
    access = base.access.model_copy(update={"binding": spec.key})
    candidate = base.model_copy(
        update={
            "template": template,
            "terms": terms,
            "tracking": spec,
            "access": access,
        }
    )
    p = prev.model_copy(
        update={
            "epoch": prev.epoch + 1,
            "change": "market" if market else "cohort",
            "previous": prev.key,
            "start_ms": l.now,
            "expires_ms": prev.expires_ms + 10000,
            "contracts": {**prev.contracts, sid: roll.contract_key(template, terms)},
            "routes": {**prev.routes, asset: identity(route)},
            "leverage": {**prev.leverage, asset: Decimal(1)},
            "bindings": {**prev.bindings, sid: spec.key},
        }
    )
    return old.model_copy(
        update={
            "proposal": p,
            "routes": (*old.routes, route) if market else old.routes,
            "cohort": (*old.cohort, candidate),
            "provision": identity("renew"),
        }
    )


@pytest.mark.parametrize("market", [True, False])
def test_only_additive_scope(monkeypatch: pytest.MonkeyPatch, market: bool) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = Pilot()
    old = l.m
    m = additional(l, market=market)
    p = m.proposal
    m.check(l.trust, BUILD)
    assert m.carries(old.proposal, old.design)
    assert m.design != old.design
    assert not m.carries(old.proposal, "wrong")
    for edit in (
        {"epoch": p.epoch + 1},
        {"previous": "unrelated"},
        {"change": "cohort" if market else "market"},
        {"leverage": {**p.leverage, "BTC": Decimal(2)}},
        {"contracts": {**p.contracts, "example": "other"}},
        {"max_loss_usd": p.max_loss_usd + 1},
        {"build": "other"},
        {"bindings": {"next": p.bindings["next"]}},
        {"venue": "hyperliquid_unified"},
    ):
        assert not m.model_copy(update={"proposal": p.model_copy(update=edit)}).carries(
            old.proposal, old.design
        )
    prior = old.cohort[0]
    changed = prior.model_copy(update={"drawdown_usd": prior.drawdown_usd + 1})
    assert not m.model_copy(update={"cohort": (changed, m.cohort[1])}).carries(
        old.proposal, old.design
    )
    if market:
        with pytest.raises(Conflict, match="invalid_venue_mandate"):
            m.model_copy(
                update={
                    "proposal": p.model_copy(
                        update={"change": "pilot", "previous": None}
                    )
                }
            ).check(l.trust, BUILD)
        cert = l.approved.packet.certification.model_copy(update={"scope": m.design})
        with pytest.raises(Conflict, match="venue_certification_missing"):
            cert.check(m, l.approved.packet.evidence, l.now)


@pytest.mark.parametrize("market", [True, False])
def test_new_market_scope_requires_own_enrollment_and_ten_verified_cycles(
    monkeypatch: pytest.MonkeyPatch, market: bool
) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = Pilot()
    l.resume()
    c, old = l.c, l.m.proposal
    controls.execute(l.session, l.command("pause"), None)
    q = additional(l, market=market)
    sid = q.cohort[-1].tracking
    prev = life.get(c, old.account, "example")
    assert prev
    with pytest.raises(Conflict, match="cohort_audit_failed"):
        roll._scope_check(c, q.proposal, old, l.now)
    with write(c):
        life._save(
            c,
            old.account,
            prev.model_copy(
                update={
                    "strategy": sid.strategy,
                    "asset": sid.asset,
                    "binding": sid.key,
                    "contract": sid.contract,
                    "revision": 0,
                }
            ),
            l.now,
            "test_enrollment",
        )
    for i in range(10):
        with pytest.raises(Conflict, match="expansion_review_required"):
            roll._scope_check(c, q.proposal, old, l.now)
        x = life.Cycle(
            cycle_id=f"cycle-{i}",
            binding=prev.binding,
            closed_ms=l.now - 10 + i,
            units=1,
            adverse_usd=1,
            net_usd=0,
            cost_usd=0,
            budget_usd=1,
            arrival_known=True,
            bounded=True,
            protected=True,
            intended_exit=True,
            reconciled=True,
            telemetry=True,
        )
        c.execute(
            "INSERT INTO pool_cycles VALUES(?,?,?,?,?)",
            (old.account, prev.strategy, x.cycle_id, x.closed_ms, encode(x)),
        )
    roll._scope_check(c, q.proposal, old, l.now)
    assert life.get(c, old.account, "example") == prev
    assert roll.active(c, old.account) == old
    c.execute(
        "UPDATE pool_cycles SET payload=? WHERE rowid=(SELECT max(rowid) FROM pool_cycles)",
        (encode(x.model_copy(update={"protected": False})),),
    )
    with pytest.raises(Conflict, match="pilot_quality_hold"):
        roll._scope_check(c, q.proposal, old, l.now)
