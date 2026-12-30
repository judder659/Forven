"""Explicit normal-only review never revives a refused bar."""

from __future__ import annotations
from decimal import Decimal as D
import pytest
from forven.exchange.pool_live import authority, controls, signals
from forven.portfolio import pool_lifecycle as life, pool_rollout as rollout
from forven.portfolio.models import identity
from forven.portfolio.ledger import Conflict
from tests.pool_pilot import Pilot


class Small(Pilot):
    def mandate(self) -> authority.Mandate:
        m = super().mandate()
        c = m.cohort[0]
        t = c.terms.model_copy(
            update={
                "contract": c.terms.contract.model_copy(
                    update={"risk_per_trade": D(".0022")}
                )
            }
        )
        spec = c.tracking.model_copy(update={"contract": identity(t.contract)})
        c = c.model_copy(
            update={
                "terms": t,
                "tracking": spec,
                "access": c.access.model_copy(update={"binding": spec.key}),
            }
        )
        p = m.proposal.model_copy(
            update={
                "bindings": {spec.strategy: spec.key},
                "contracts": {spec.strategy: rollout.contract_key(c.template, t)},
            }
        )
        return m.model_copy(update={"proposal": p, "cohort": (c,)})

    def paper(self) -> signals.Enrollment:
        r = super().paper()
        p = r.paper.model_copy(update={"fit": "normal_only"})
        return signals.Enrollment(paper=p, seal=self.seal("gate", p.key))


@pytest.mark.parametrize(
    "change", ["ok", "worse", "revoked", "late", "expired", "new_controls"]
)
def test_one_review_bounded_future_signal_only(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = Small()
    l.resume()
    s = l.session
    c = l.m.cohort[0]
    r = l.runner
    source = l.scan()
    step = r.once(source)
    d = step.frame.decisions[0]
    assert d.reasons == ("normal_only",) and not step.outcome and not l.v.posts
    state = life.get(l.c, s.p.account, d.strategy)
    l.tick(601000 if change == "late" else 61000)
    assert l.now > d.expires_ms
    if change == "new_controls":
        l.pulse_change.update(generation=identity("changed"))
        with pytest.raises(Conflict, match="scanner_controls_changed"):
            controls.review_time(s, d)
        return
    observed = controls.review_time(s, d)
    end = l.now + 120000
    if change == "late":
        with pytest.raises(Conflict, match="exception_unavailable"):
            life.exception_facts(
                state, c.access, d, end, l.now, 3600000, recorded_ms=observed
            )
        return
    review = life.exception_facts(
        state, c.access, d, end, l.now, 3600000, recorded_ms=observed
    )
    assert review["limits"].stress == d.fit.normal.stress
    cmd = l.command(
        "exception", subject=c.tracking.key, risk=review["risk"], expires_ms=end
    )
    fresh = r.once()
    controls.execute(s, cmd, fresh.cut, decision=d)
    assert not l.v.posts and life.get(l.c, s.p.account, d.strategy).grant
    l.tick()
    if change == "revoked":
        controls.execute(s, l.command("revoke", subject=c.tracking.key), None)
    if change == "worse":
        l.v.move(D("100100"))
    l.tick(121000 if change == "expired" else 61000)
    step = r.once(l.scan())
    current = life.get(l.c, s.p.account, d.strategy)
    if change == "ok":
        assert l.v.net == d.fit.normal.units and len(l.v.posts) == 1
        assert current.grant.used_intent and current.grant.used_intent != d.intent
    else:
        assert not l.v.posts and not current.grant and current.stage == "select"
