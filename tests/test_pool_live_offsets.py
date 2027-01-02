"""Opposed strategies on one venue, tested and physical leverage kept distinct."""

from __future__ import annotations
from decimal import Decimal as D
import pytest

from forven.exchange.pool_live import signals, controls, authority
from forven.portfolio import (
    pool_rollout as rollout,
    pool_protection as protection,
    pool_ledger as ledger,
)
from forven.portfolio.models import identity
from tests.pool_pilot import Pilot


class Pair(Pilot):
    alpha_risk = D(".0101")

    def mandate(self) -> authority.Mandate:
        orig = super().mandate()
        cs = []
        for j in range(2):
            c = orig.cohort[0]
            sid = "alpha" if not j else "beta"
            i = c.template.model_copy(
                update={
                    "strategy_id": sid,
                    "side": "short" if j else "long",
                    "stop": D(105000 if j else 95000),
                    "target": D(80000 if j else 120000),
                    "leverage": D(2 if j else 1),
                }
            )
            pr = c.terms.contract.model_copy(
                update={
                    "strategy_id": sid,
                    "risk_per_trade": D(".0101") if j else self.alpha_risk,
                }
            )
            t = c.terms.model_copy(
                update={"contract": pr, "compatible_leverages": (D(1), D(2))}
            )
            sp = c.tracking.model_copy(
                update={"contract": identity(pr), "strategy": sid}
            )
            cs.append(
                c.model_copy(
                    update={
                        "terms": t,
                        "template": i,
                        "tracking": sp,
                        "access": c.access.model_copy(update={"binding": sp.key}),
                    }
                )
            )
        p = orig.proposal.model_copy(
            update={
                "bindings": {c.tracking.strategy: c.tracking.key for c in cs},
                "contracts": {
                    c.tracking.strategy: rollout.contract_key(c.template, c.terms)
                    for c in cs
                },
            }
        )
        return orig.model_copy(update={"proposal": p, "cohort": tuple(cs)})

    def review_for(self, j: int) -> signals.Review:
        old = self.review()
        return old.model_copy(
            update={
                "basis": old.basis.model_copy(
                    update={"strategy": self.m.cohort[j].tracking.strategy}
                )
            }
        )

    def open_pair(self) -> None:
        sp = self.m.cohort[1].tracking
        p = self.paper().paper
        p = p.model_copy(
            update={
                "binding": sp.key,
                "review": self.review_for(1),
                "samples": tuple(
                    x.model_copy(update={"reference": sp.key}) if x.reference else x
                    for x in p.samples
                ),
            }
        )
        assert signals.enroll(
            self.session, signals.Enrollment(paper=p, seal=self.seal("gate", p.key))
        ).qualified
        self.resume()
        for j in range(2):
            step = self.runner.once(self.order(j))
            assert step.outcome, (
                step.frame.holds,
                [(x.status, x.reasons) for x in step.frame.decisions],
            )
            self.tick()
            self.runner.once(urgent=True)
            self.tick()
            self.runner.once(urgent=True)
            self.tick(61000)

    def order(self, j: int, *, close: bool = False) -> signals.Source:
        scan = self.scan().scan
        reports = []
        for n, c in enumerate(self.m.cohort):
            reports.append(
                scan.reports[0].model_copy(
                    update={
                        "strategy": c.tracking.strategy,
                        "binding": c.tracking.key,
                        "entry": c.template.side if not close and n == j else None,
                        "exit": n == j and close,
                        "review": self.review_for(n),
                    }
                )
            )
        scan = scan.model_copy(update={"reports": tuple(reports)})
        return signals.Source(
            scan=scan, seal=self.seal("signal", scan.key, end=self.now + 2000)
        )


@pytest.mark.parametrize("leaving", [0, 1])
def test_opposite_closes_reopen_exact_survivor(
    monkeypatch: pytest.MonkeyPatch, leaving: int
) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = Pair()
    l.open_pair()
    account = l.session.p.account
    before = ledger.legs(l.c, account)
    assert (
        len(before) == 2
        and not l.v.net
        and not protection.current(l.c, account, "BTC").stop
    )
    survivor = next(
        x
        for x in before.values()
        if x.spec.strategy == l.m.cohort[1 - leaving].tracking.strategy
    )
    assert {x.spec.strategy_leverage for x in before.values()} == {
        1,
        2,
    } and l.v.level == 1
    l.v.move(D("101000"))
    x = l.runner.once(l.order(leaving, close=True))
    assert x.outcome and l.v.net == survivor.signed
    l.tick()
    l.runner.once(urgent=True)
    l.tick()
    l.runner.once(urgent=True)
    assert protection.verified(l.c, account, "BTC")
    assert list(ledger.legs(l.c, account).values()) == [survivor]
    assert ledger.inspect(l.c, account, {"BTC": l.v.mark})["matched"]
    assert l.v.level == 1 and not controls.state(l.c, account)["incident"]
    l.tick(61000)
    l.runner.once(l.order(1 - leaving, close=True))
    assert not l.v.net
    l.tick()
    l.runner.once(urgent=True)
    l.tick()
    l.runner.once(urgent=True)
    assert (
        not ledger.legs(l.c, account)
        and ledger.inspect(l.c, account, {"BTC": l.v.mark})["matched"]
    )
    assert l.v.equity == D("1999.996")


class Unequal(Pair):
    alpha_risk = D(".0202")


@pytest.mark.parametrize("stop_here", [True, False])
def test_reversal_is_staged_and_reauthorized(
    monkeypatch: pytest.MonkeyPatch, stop_here: bool
) -> None:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = Unequal()
    l.open_pair()
    s = l.session
    assert l.v.net == D(".00015")
    # A .00030 close cannot be sent through an existing .00015 physical long.
    assert l.runner.once(l.order(0, close=True)).outcome
    first = l.v.posts[-1]["action"]["orders"][0]
    assert first["s"] == "0.00015" and first["r"] and not first["b"] and l.v.net == 0
    l.tick()
    assert l.runner.once(urgent=True).outcome
    assert l.v.posts[-1]["action"]["type"] == "cancel"
    assert l.c.execute("SELECT units FROM pool_exits").fetchone()[0] == "0.00015"
    if stop_here:
        controls.execute(s, l.command("reduce_only"), None)
    l.tick()
    x = l.runner.once(urgent=True)
    if stop_here:
        assert not x.outcome and len(l.v.posts) == 6 and not l.v.net
        assert len(ledger.legs(l.c, s.p.account)) == 2
        assert l.c.execute("SELECT units FROM pool_exits").fetchone()[0] == "0.00015"
        return
    assert x.outcome and not x.cut.recovery
    second = l.v.posts[-1]["action"]["orders"][0]
    assert second["s"] == "0.00015" and not second["r"] and not second["b"]
    assert l.v.net == D("-.00015")
    l.tick()
    assert l.runner.once(urgent=True).outcome
    l.tick()
    l.runner.once(urgent=True)
    assert [leg.spec.strategy for leg in ledger.legs(l.c, s.p.account).values()] == [
        "beta"
    ]
    assert protection.verified(l.c, s.p.account, "BTC") and l.v.level == 1
    assert ledger.inspect(l.c, s.p.account, {"BTC": l.v.mark})["matched"]
    assert not l.c.execute("SELECT 1 FROM pool_exits").fetchall()


def test_signed_emergency_offset_is_a_non_creditable_adjustment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.portfolio.ledger import Conflict

    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = Pair()
    l.open_pair()
    s = l.session
    n = len(l.v.posts)
    controls.execute(s, l.command("reduce_only"), None)
    step = l.runner.once()
    facts = controls.match_review(s, step.cut, "BTC")
    risk = identity("emergency_match", s.p.account, "BTC", facts)
    cmd = l.command("match", subject="BTC", risk=risk)
    l.tick()
    l.v.move(D("100001"))
    step = l.runner.once()
    with pytest.raises(Conflict, match="match_review_changed"):
        controls.execute(s, cmd, step.cut, boundary=step.frame.boundary)
    assert len(ledger.legs(l.c, s.p.account)) == 2
    facts = controls.match_review(s, step.cut, "BTC")
    risk = identity("emergency_match", s.p.account, "BTC", facts)
    cmd = l.command("match", subject="BTC", risk=risk)
    controls.execute(s, cmd, step.cut, boundary=step.frame.boundary)
    assert not ledger.legs(l.c, s.p.account) and not l.v.net and len(l.v.posts) == n
    assert (
        l.c.execute(
            "select count(*) from pool_postings where kind='adjustment'"
        ).fetchone()[0]
        == 1
    )
    l.tick()
    l.runner.once(urgent=True)
    assert ledger.inspect(l.c, s.p.account, {"BTC": l.v.mark})["matched"]
    from forven.portfolio import pool_lifecycle as life

    assert all(life.get(l.c, s.p.account, k).credited == 0 for k in s.p.bindings)
