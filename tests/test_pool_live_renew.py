"""Epoch rotation on the same strategy releases requires a separately reviewed cutover."""

from __future__ import annotations
from decimal import Decimal
import pytest
from forven.exchange.pool_live import authority as a, controls, custody, journal
from forven.exchange.pool_live.coordinator import Coordinator
from forven.exchange.pool_live.gateway import Gateway
from forven.portfolio import pool_lifecycle as life, pool_rollout as rollout
from forven.portfolio.models import identity
from forven.portfolio.ledger import Conflict
from tests.pool_pilot import Pilot


def renew(l: Pilot, change: str) -> a.Approved:
    m = l.m
    prior = m.proposal
    now = l.now
    p = prior.model_copy(
        update={
            "epoch": prior.epoch + 1,
            "previous": prior.key,
            "change": "renew",
            "expires_ms": prior.expires_ms + 3600000,
            "start_ms": now,
            "max_loss_usd": Decimal("21") if change == "limits" else prior.max_loss_usd,
        }
    )
    new = m.model_copy(update={"proposal": p, "provision": identity("replacement")})
    l.m = new
    candidate = l.approve(new)
    raw = candidate.packet
    packet = raw.model_copy(
        update={
            "certification": raw.certification.model_copy(update={"checked_ms": now}),
            "evidence": raw.evidence.model_copy(update={"reviewed_ms": now}),
        }
    )
    review = l.seal("review", packet.key)
    return a.Approved(
        packet=packet,
        review=review,
        operator=l.seal("mandate", identity(packet.key, review)),
    )


@pytest.mark.parametrize("change", ["renew", "limits", "entry", "running", "no_revoke"])
def test_renewal_cannot_skip_handoff_or_increase_risk(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = Pilot()
    l.resume()
    old = l.session
    if change == "entry":
        l.runner.once(l.scan())
        l.tick()
    if change != "running":
        controls.execute(old, l.command("pause"), None)
    state = life.get(l.c, old.p.account, "example")
    prior = journal.head(l.anchor)
    if change != "no_revoke":
        custody.revoke(l.guard, l.trust)
    l.v.now += custody.LEASE_MS + custody.SKEW + 10
    l.approved = renew(l, change)
    l.session = l.boot()
    if change != "renew":
        with pytest.raises(Conflict, match="renewal_requires|guardian_fenced"):
            l.start()
        assert controls.state(l.c, old.p.account)["epoch"] == old.p.epoch
        return
    l.start()
    s = l.session
    assert journal.head(l.anchor) == prior
    assert controls.state(l.c, s.p.account)["prior_state"] == "paused"
    assert life.get(l.c, s.p.account, "example") == state
    runner = Coordinator(s, l.v.collector, Gateway(s, l.v.collector, l.account))
    first = runner.once()
    with pytest.raises(Conflict, match="release_changed"):
        controls.execute(s, l.command("resume"), first.cut)
    controls.checkpoint(s, first.cut)
    l.tick(61000)
    last = runner.once()
    controls.execute(s, l.command("arm"), last.cut)
    assert rollout.active(l.c, s.p.account) == s.p
    assert controls.state(l.c, s.p.account)["prior_state"] == "paused"
    l.tick()
    controls.execute(s, l.command("resume"), runner.once().cut)
    assert (
        not l.v.posts and controls.state(l.c, s.p.account)["prior_state"] == "running"
    )
    with pytest.raises(Conflict):
        old.authority(l.now, growth=True)
