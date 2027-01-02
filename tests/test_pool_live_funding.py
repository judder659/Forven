"""Settlement at the UTC boundary in the net and fully offset books."""

from __future__ import annotations
from decimal import Decimal as D
from pathlib import Path

import pytest

from forven.exchange.pool_live import controls, custody, relay, reconcile, settlement
from forven.portfolio import pool_ledger as ledger, pool_lifecycle as life
from forven.portfolio.models import identity
from forven.portfolio.sizing import fmt
from forven.portfolio.ledger import Conflict
from tests.pool_service import create_box, copy, posix_custody
from tests.test_pool_live_offsets import Pair


class MoreLong(Pair):
    alpha_risk = D(".0202")


def position(l: Pair, amount: D, hour: int, units: str | None = None) -> None:
    l.v.funding.append(
        {
            "time": hour + 30,
            "hash": "isolated",
            "delta": {
                "type": "funding",
                "fundingRate": "0.0001",
                "coin": "BTC",
                "usdc": fmt(amount),
                "szi": units or fmt(l.v.net),
            },
        }
    )
    l.v.equity += amount


def boundary(
    monkeypatch: pytest.MonkeyPatch, kind: type[Pair] = Pair
) -> tuple[Pair, int]:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    l = kind()
    l.open_pair()
    hour = (l.now // settlement.HOUR + 1) * settlement.HOUR
    l.tick(hour - l.now + 1000)
    return l, hour


def funding(l: Pair) -> dict[str, D]:
    return {
        x.spec.strategy: x.funding
        for x in ledger.legs(l.c, l.session.p.account, closed=True).values()
    }


def test_transfer_attributed_across_offsets_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    l, hour = boundary(monkeypatch, MoreLong)
    scope = l.session.p.account
    position(l, D("-.0015"), hour)
    l.runner.once()
    assert funding(l) == {"alpha": D("-.003"), "beta": D(".0015")}
    assert ledger.inspect(l.c, scope, {"BTC": l.v.mark})["matched"]
    l.tick()
    l.runner.once()
    assert funding(l) == {"alpha": D("-.003"), "beta": D(".0015")}
    assert not controls.state(l.c, scope)["incident"]
    assert l.c.execute(
        "SELECT count(*) FROM pool_postings WHERE kind='funding'"
    ).fetchone() == (1,)
    l.v.funding[0]["delta"]["usdc"] = "-0.003"
    l.tick()
    with pytest.raises(Conflict, match="venue_fact_changed"):
        l.runner.once()


@pytest.mark.parametrize(
    "cash,units", [("0.0015", None), ("-0.0015", "-1"), ("-0.01", "0")]
)
def test_bad_funding_does_not_invent_legs(
    monkeypatch: pytest.MonkeyPatch, cash: str, units: str | None
) -> None:
    l, hour = boundary(monkeypatch, MoreLong)
    position(l, D(cash), hour, units)
    with pytest.raises(Conflict, match="funding_position_mismatch"):
        l.runner.once()
    assert not any(funding(l).values())


def point(l: Pair, hour: int) -> settlement.Point:
    return settlement.Point(
        packet=l.session.key,
        network="testnet",
        asset="BTC",
        hour_ms=hour,
        settled_ms=hour + 30,
        oracle=102000,
        rate="0.0001",
        oracle_source=identity("verified-block"),
        rate_source=identity("paid-rate"),
        certification=l.approved.packet.certification.routes["BTC"]["funding"],
    )


@posix_custody
def test_equal_offsets_use_certified_oracle_instead_of_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    l, hour = boundary(monkeypatch)
    s = l.session
    b = create_box(tmp_path / "observer")
    dst = create_box(tmp_path / "signer")
    monitor = relay.Observer(
        b, l.trust, l.approved, l.principals["observer"], tmp_path / "unused", l.v.clock
    )
    name = "funding-" + str(hour)
    q = point(l, hour)
    custody.publish(b.inbox / (name + ".json"), q)
    monitor.funding()
    monitor.funding()
    copy(b, name, dst)
    s.read_settlement = lambda at: dst.read("funding-" + str(at), settlement.Proof)
    before = l.v.equity
    l.runner.once()
    l.tick()
    l.runner.once()
    assert l.v.equity == before and not l.v.net and l.v.mark != q.oracle
    assert funding(l) == {"alpha": D("-.00153"), "beta": D(".00153")}
    from forven.exchange.pool_live import display

    payment = next(a for a in display.recent(s) if a.kind == "funding")
    assert payment.funding == 0
    assert {k.strategy: k.funding for k in payment.allocations} == funding(l)
    assert ledger.inspect(l.c, s.p.account, {"BTC": l.v.mark})["matched"]
    assert not controls.state(l.c, s.p.account)["incident"]
    assert l.c.execute(
        "SELECT count(*) FROM pool_postings WHERE kind='funding'"
    ).fetchone() == (1,)
    custody.publish(b.inbox / (name + ".json"), q.model_copy(update={"oracle": D("2")}))
    with pytest.raises(Conflict, match="funding_source_changed"):
        monitor.funding()
    l.tick(61000)
    l.runner.once(l.order(1, close=True))
    s.entry_funding()
    l.tick()
    l.runner.once(urgent=True)
    l.tick()
    l.runner.once(urgent=True)
    beta = next(
        k
        for k, x in ledger.legs(l.c, s.p.account, closed=True).items()
        if x.spec.strategy == "beta"
    )
    assert reconcile.funding_complete(s, beta, "BTC")


def test_missing_oracle_withholds_credit_late_cash_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    l, hour = boundary(monkeypatch)
    s = l.session
    p = point(l, hour)
    receipt = settlement.Proof(
        point=p, seal=l.seal("settlement", p.key, end=l.m.protect_until_ms)
    )
    l.runner.once(l.order(1, close=True))
    with pytest.raises(Conflict, match="funding_pending"):
        s.entry_funding()
    assert l.v.net > 0  # The previously authorized short exit reopened its long.
    l.tick()
    l.runner.once(urgent=True)
    l.tick()
    l.runner.once(urgent=True)
    state = life.get(l.c, s.p.account, "beta")
    assert state.credited == 0 and "telemetry_missing" in state.holds
    assert not any(funding(l).values())
    s.read_settlement = lambda at: receipt
    l.tick(61000)
    l.runner.once()
    l.tick()
    l.runner.once()
    assert funding(l)["beta"] == D("0.00153")
    assert life.get(l.c, s.p.account, "beta").credited == 0
    assert controls.state(l.c, s.p.account)["incident"] == "late_funding_review"
    assert l.c.execute("SELECT count(*) FROM pool_corrections").fetchone() == (1,)


def test_delayed_or_invalid_proof_holds_without_synthesizing_cash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    l, hour = boundary(monkeypatch)
    s = l.session
    p = point(l, hour)
    spoof = settlement.Proof(point=p, seal=l.seal("pulse", p.key))
    s.read_settlement = lambda at: spoof
    l.runner.once()
    assert not any(funding(l).values())
    assert controls.state(l.c, s.p.account)["incident"] == "funding_proof_invalid"
    assert l.c.execute("SELECT proof FROM hl_offset_funding").fetchone() == (None,)
